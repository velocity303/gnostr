"""Follower sync (DB <-> relays reconciliation).

Pull path: a kind-3 event authored by us -> _handle_event -> save_contacts
(full replace) -> 'contacts-updated'. Push path: sync_followers() re-publishes
the DB following list as a kind-3 contact list tracked for OK acks.

Under the test gi mocks, GObject.Object is a Mock, so `class
NostrClient(GObject.Object)` evaluates to a Mock and its methods are not
introspectable. These tests therefore load the real client.py source and bind
the methods under test to a lightweight fake self — exercising the actual
client.py code without instantiating GObject.
"""

import ast
import inspect
import os
import threading
import types
from unittest.mock import MagicMock, patch

import pytest

_CLIENT_PATH = os.path.normpath(
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "src", "gnostr", "client.py"
    )
)

_client_src = open(_CLIENT_PATH, encoding="utf-8").read()

# gnostr-startup-2: module-level constants (EVENT_BATCH_SIZE, ...) that
# extracted methods reference; exec'd from source so values never drift.
_MODULE_CONSTS = {}
for _node in ast.parse(_client_src).body:
    if isinstance(_node, ast.Assign) and any(
        isinstance(t, ast.Name) and t.id.startswith("EVENT_BATCH")
        for t in _node.targets
    ):
        exec(
            compile(ast.Module(body=[_node], type_ignores=[]), _CLIENT_PATH, "exec"),
            _MODULE_CONSTS,
        )


def _unbound(method_name):
    """Extract the real function object for NostrClient.<method_name> from
    client.py source without importing it under the mocked GObject."""
    import json as _json
    import time as _time

    import gnostr.nostr_utils as _nu

    tree = ast.parse(_client_src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "NostrClient"
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    mod = ast.Module(body=[fn], type_ignores=[])
    ns = {
        "json": _json,
        "time": _time,
        "threading": __import__("threading"),
        "gnostr": __import__("gnostr"),
        "GLib": types.SimpleNamespace(idle_add=lambda fn, *a: fn(*a)),
        # gnostr-startup-2: module-level constants extracted methods reference
        **_MODULE_CONSTS,
    }
    exec(compile(mod, _CLIENT_PATH, "exec"), ns)
    return ns[method_name]


class FakeClient:
    """Minimal self for NostrClient method tests. Any real NostrClient method
    not defined here is auto-bound from client.py source on first access."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        try:
            fn = _unbound(name)
        except StopIteration:
            raise AttributeError(name)
        bound = fn.__get__(self)
        object.__setattr__(self, name, bound)
        return bound

    def __init__(self):
        self.db = MagicMock()
        self.my_pubkey = "a" * 64
        self.my_privkey = "b" * 64
        self.published = []
        self.relay_log = []
        self.merged = []
        self.pending_publishes = {}
        self.relay_urls = set()
        self.seen_events = set()
        # gnostr-startup-2: buffer state for _buffer_event/_flush_event_buffer
        self._event_buffer = []
        self._event_buffer_lock = threading.Lock()
        self._flush_scheduled = False

    def publish(self, ev):
        self.published.append(ev)
        return True

    def _log_relay(self, line):
        self.relay_log.append(line)

    def emit(self, *a, **k):
        pass

    def _merge_relays(self, urls):
        self.merged.extend(urls)


@pytest.fixture
def client():
    return FakeClient()


def _kind3(pubkey, followed, created_at=100, content=""):
    return {
        "id": "e" * 64,
        "pubkey": pubkey,
        "kind": 3,
        "created_at": created_at,
        "tags": [["p", pk] for pk in followed],
        "content": content,
    }


def _run_handle(client, ev):
    # GLib is injected into the extracted function's globals by _unbound
    # (patching "gnostr.client.GLib" is unreliable: the `gnostr.client`
    # attribute is rebound to the NostrClient Mock at package import).
    handle = _unbound("_handle_event")
    handle(client, ev)


def test_pull_reconciles_db_from_relay_kind3(client):
    """Relay kind-3 p-tags are the authority: save_contacts replaces the DB."""
    ev = _kind3(client.my_pubkey, ["c" * 64, "d" * 64])
    _run_handle(client, ev)

    client.db.save_contacts.assert_called_once_with(
        client.my_pubkey, ["c" * 64, "d" * 64]
    )
    assert any("reconciled" in line for line in client.relay_log)


def test_pull_reconciles_foreign_kind3_to_that_owner(client):
    """Kind-3 from ANY author reconciles THAT author's following rows —
    the table is owner-keyed, so other users' lists populate their own
    rows (this is how the Follows list gets data for other profiles)."""
    other = "f" * 64
    ev = _kind3(other, ["c" * 64, "d" * 64])
    _run_handle(client, ev)

    client.db.save_contacts.assert_called_once_with(other, ["c" * 64, "d" * 64])
    # Activity-pane log line is own-pubkey-only (foreign lists are quieter).
    assert not any("reconciled" in line for line in client.relay_log)


def test_pull_own_kind3_still_logs_reconciliation(client):
    ev = _kind3(client.my_pubkey, ["c" * 64])
    _run_handle(client, ev)
    assert any("reconciled" in line for line in client.relay_log)


def test_own_kind3_relay_hints_are_not_merged(client):
    """NIP-02 relay hints in kind-3 content are DEPRECATED and must NOT
    enter our own relay set: ancient contact lists carry dead relays, and
    merging them on every start starved profile-fetch REQs (stale NIP-05
    everywhere). Own relay set = local config + kind-10002 only."""
    import json as _json

    hints = _json.dumps(
        {"wss://dead.example": {"read": True}, "wss://gone.example": {}}
    )
    ev = _kind3(client.my_pubkey, ["c" * 64], content=hints)
    _run_handle(client, ev)
    assert client.merged == []


def test_push_sync_republishes_db_list_as_kind3(client):
    """sync_followers() publishes the CURRENT DB following list as a kind-3
    with p-tags and tracks it for OK acks under the sync label."""
    import gnostr.client as client_mod

    client.db.get_following_list.return_value = ["c" * 64, "d" * 64, "e" * 64]

    def sign_stub(event, sk):
        signed = dict(event)
        signed["id"] = "s" * 64
        signed["sig"] = "0" * 64
        return signed

    sync = _unbound("sync_followers")
    # The sync path delegates to _publish_contact_list + _track_publish —
    # bind the real ones from client.py onto the fake self.
    client._publish_contact_list = _unbound("_publish_contact_list").__get__(client)
    client._track_publish = _unbound("_track_publish").__get__(client)
    real_sign = client_mod.gnostr.nostr_utils.sign_event
    client_mod.gnostr.nostr_utils.sign_event = sign_stub

    # _track_publish registers into pending_publishes with label + expiry
    def _track(event, label, **kw):
        client.pending_publishes[event["id"]] = {
            "label": label,
            "expires": 1e12,
        }

    client._track_publish = _track
    try:
        assert sync(client) is True
    finally:
        client_mod.gnostr.nostr_utils.sign_event = real_sign

    assert len(client.published) == 1
    ev = client.published[0]
    assert ev["kind"] == 3
    assert [t[1] for t in ev["tags"] if t[0] == "p"] == ["c" * 64, "d" * 64, "e" * 64]
    # tracked for OK ack under the sync label
    assert "s" * 64 in client.pending_publishes
    assert client.pending_publishes["s" * 64]["label"] == "Follow Sync"
    # DB refreshed + activity log line for the Relay Activity pane
    client.db.save_contacts.assert_called_once()
    assert any("follow-sync" in line for line in client.relay_log)


def test_push_sync_requires_keys(client):
    sync = _unbound("sync_followers")
    client.my_privkey = None
    assert sync(client) is False
    assert not client.published


def test_fetch_contacts_for_targets_given_author(client):
    """fetch_contacts_for(pubkey) subscribes for that author's kind-3 list."""
    client.subscribed = []
    client.subscribe = lambda sub_id, filters, snapshot=False: client.subscribed.append(
        (sub_id, filters)
    )
    fetch = _unbound("fetch_contacts_for")
    fetch(client, "c" * 64)
    assert len(client.subscribed) == 1
    assert client.subscribed[0][1] == {"kinds": [3], "authors": ["c" * 64], "limit": 1}


def test_fetch_contacts_delegates_to_own_pubkey(client):
    """fetch_contacts() is the own-pubkey convenience wrapper."""
    client.subscribed = []
    client.subscribe = lambda sub_id, filters, snapshot=False: client.subscribed.append(
        (sub_id, filters)
    )
    fetch = _unbound("fetch_contacts")
    fetch(client)
    assert len(client.subscribed) == 1
    assert client.subscribed[0][1]["authors"] == [client.my_pubkey]


def test_fetch_contacts_skips_without_keys(client):
    client.my_pubkey = None
    client.subscribed = []
    client.subscribe = lambda sub_id, filters, snapshot=False: client.subscribed.append(
        (sub_id, filters)
    )
    fetch = _unbound("fetch_contacts")
    fetch(client)
    assert not client.subscribed


# --- empty-contact-list guard (2026-12-30 follow-wipe incident) -------------


def test_sync_followers_refuses_empty_db_list(client):
    """An empty DB following list must NEVER be pushed: kind-3 is replaceable
    and an empty event wipes the relay-side contact list (blanked My Feed on
    every device of the account on 2026-12-30)."""
    client.db.get_following_list.return_value = []
    sync = _unbound("sync_followers")
    assert sync(client) is False
    assert not client.published
    assert any("refused" in line and "0 follows" in line for line in client.relay_log)


def test_publish_contacts_refuses_empty_db_list(client):
    client.db.get_following_list.return_value = []
    pub = _unbound("publish_contacts")
    assert pub(client) is False
    assert not client.published
    assert any("refused" in line for line in client.relay_log)


def test_publish_contact_list_central_guard_blocks_sync_labels(client):
    """Central guard in _publish_contact_list: non-explicit labels may not
    publish empty, even if a caller forgets its own check (covers interest-
    pack remove and any future call site)."""
    pcl = _unbound("_publish_contact_list")
    before = len(client.relay_log)
    assert pcl(client, [], "Interest pack remove") is False
    assert not client.published
    assert any("refused" in line for line in client.relay_log[before:])


def test_unfollow_to_empty_still_publishes(client):
    """Explicit user intent (unfollowing the LAST follow) is allowed to
    publish an empty list — the guard only blocks automatic paths."""
    dispatched = []
    client._dispatch_signed = lambda ev, label, after=None: dispatched.append(
        (ev, label)
    ) or True
    pcl = _unbound("_publish_contact_list")
    # legacy path (no sentinel/planner on the fake) -> _dispatch_signed
    assert pcl(client, [], "Unfollow") is not False
    assert dispatched and dispatched[0][1] == "Unfollow"
    assert dispatched[0][0]["kind"] == 3
