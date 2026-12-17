"""NIP-22 comments (kind 1111) surfaced on regular kind-1 posts.

Engagement audit item 4: 1111 was routed ONLY into the longform-article
pipeline (client._handle_event longform hook), so comments left on ordinary
posts were invisible — a 24h probe found 1,212 such events across our
relays. The fix has four surfaces, each pinned here:

- fetch_thread REQs {kinds:[1111], #e:[root], limit:200} alongside replies.
- _handle_event counts a 1111 into metrics[root]["replies"] like a kind-1
  reply (distinct events — no double-count; relay re-delivery is deduped).
- _handle_event fires event-received for 1111 (live render in the open
  thread; the feed stays clean via FeedSource.accepts kind==1).
- database.get_replies returns kind IN (1, 1111) — DB-level proof that a
  stored 1111 appears in the thread's replies.

NostrClient subclasses the conftest-mocked GObject, so client/thread_view
methods are ast-extracted from source and bound onto fake selves (house
pattern, see test_follow_sync / test_subid_nip01).
"""

import ast
import json
import os
import threading
import types
from unittest.mock import MagicMock

_CLIENT_PATH = os.path.normpath(
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "src", "gnostr", "client.py"
    )
)
_THREAD_VIEW_PATH = os.path.normpath(
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "..",
        "src",
        "gnostr",
        "ui",
        "thread_view.py",
    )
)
_ROOT = "a" * 64


def _extract_method(path, class_name, method_name, extra_ns=None):
    """Compile one method out of a source file without importing the module
    (the real classes subclass the conftest-mocked GObject)."""
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name)
    ns = {
        "json": json,
        "GLib": types.SimpleNamespace(idle_add=lambda fn, *a: fn(*a)),
    }
    if extra_ns:
        ns.update(extra_ns)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), path, "exec"), ns)
    return ns[method_name]


# --- 1. fetch_thread REQ shape (tier-1 pin) ---------------------------------


class _SubRecorder:
    def __init__(self):
        self.subscribed = []

    def subscribe(self, sub_id, filters, snapshot=False):
        self.subscribed.append((sub_id, filters))


def _fetch_thread():
    return _extract_method(
        _CLIENT_PATH,
        "NostrClient",
        "fetch_thread",
        {"nip01_sub_id": lambda s: s[:63]},
    )


def test_fetch_thread_reqs_1111_comments():
    fetch_thread = _fetch_thread()
    self = _SubRecorder()
    fetch_thread(self, _ROOT)
    assert len(self.subscribed) == 1
    _, filters = self.subscribed[0]
    # root + kind-1 replies + reactions/reposts + NIP-22 comments
    assert filters[0] == {"ids": [_ROOT]}
    assert filters[1] == {"kinds": [1], "#e": [_ROOT], "limit": 200}
    assert filters[2] == {"kinds": [6, 7], "#e": [_ROOT], "limit": 500}
    assert filters[3] == {"kinds": [1111], "#e": [_ROOT], "limit": 200}


# --- 2/3. metrics counting + event-received for 1111 ------------------------


# gnostr-startup-2: module-level constants (EVENT_BATCH_SIZE, ...) that
# extracted methods reference; exec'd from source so values never drift
# (same extraction as test_follow_sync).
_MODULE_CONSTS = {}
for _node in ast.parse(open(_CLIENT_PATH, encoding="utf-8").read()).body:
    if isinstance(_node, ast.Assign) and any(
        isinstance(t, ast.Name) and t.id.startswith("EVENT_BATCH")
        for t in _node.targets
    ):
        exec(
            compile(ast.Module(body=[_node], type_ignores=[]), _CLIENT_PATH, "exec"),
            _MODULE_CONSTS,
        )

_HANDLE_NS = {"gnostr": __import__("gnostr"), "time": __import__("time"), **_MODULE_CONSTS}


class _FakeClient:
    """Minimal self for _handle_event (relay_url stays None so the groups
    branch short-circuits before touching the `groups` module). Any real
    NostrClient method not defined here is auto-bound from client.py source
    on first access (house pattern, test_follow_sync)."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        try:
            fn = _extract_method(
                _CLIENT_PATH, "NostrClient", name, dict(_HANDLE_NS)
            )
        except StopIteration:
            raise AttributeError(name)
        bound = fn.__get__(self)
        object.__setattr__(self, name, bound)
        return bound

    def __init__(self):
        self.db = MagicMock()
        self.my_pubkey = "m" * 64
        self.metrics = {}
        self.seen_events = set()
        self.emitted = []
        self._event_buffer = []
        self._event_buffer_lock = threading.Lock()
        self._flush_scheduled = False

    def emit(self, *a):
        self.emitted.append(a)

    def _handle_event(self, ev):
        fn = _extract_method(
            _CLIENT_PATH, "NostrClient", "_handle_event", dict(_HANDLE_NS)
        )
        return fn(self, ev)


def _ev(eid, kind, tags):
    return {
        "id": eid,
        "pubkey": "p" * 64,
        "created_at": 100,
        "kind": kind,
        "content": "hello",
        "tags": tags,
        "sig": "s",
    }


def _signal_names(c):
    return [e[0] for e in c.emitted]


def test_1111_counts_into_replies_metric():
    c = _FakeClient()
    c._handle_event(_ev("c" * 64, 1111, [["e", _ROOT]]))
    assert c.metrics[_ROOT]["replies"] == 1
    assert "metrics-updated" in _signal_names(c)


def test_1111_and_kind1_reply_both_count_once():
    c = _FakeClient()
    c._handle_event(_ev("c" * 64, 1111, [["e", _ROOT]]))
    c._handle_event(_ev("r" * 64, 1, [["e", _ROOT]]))
    assert c.metrics[_ROOT]["replies"] == 2  # distinct events, no double-count
    # relay re-delivery of the same 1111 must not re-count (seen_events dedup)
    c._handle_event(_ev("c" * 64, 1111, [["e", _ROOT]]))
    assert c.metrics[_ROOT]["replies"] == 2


def test_1111_fires_event_received_for_live_render():
    c = _FakeClient()
    c._handle_event(_ev("c" * 64, 1111, [["e", _ROOT]]))
    assert "event-received" in _signal_names(c)
    # the buffer contract: the event was handed to the DB before the emit
    c.db.save_events.assert_called()
    saved = c.db.save_events.call_args[0][0]
    assert [e["id"] for e in saved] == ["c" * 64]


# --- 4. get_replies returns stored 1111 alongside kind-1 (DB-level) ---------


def _mk(ev_id, kind, tags, created_at):
    return {
        "id": ev_id,
        "pubkey": "p" * 64,
        "created_at": created_at,
        "kind": kind,
        "content": f"content {ev_id}",
        "tags": tags,
        "sig": "s",
    }


def test_get_replies_includes_1111(tmp_path, monkeypatch):
    from gi.repository import GLib  # the conftest mock

    monkeypatch.setattr(
        GLib, "get_user_data_dir", lambda: str(tmp_path / "data"), raising=False
    )
    from gnostr.database import Database

    db = Database()
    db.save_events(
        [
            _mk("root", 1, [], 100),
            _mk("reply", 1, [["e", _ROOT]], 101),
            _mk("comment", 1111, [["e", _ROOT]], 102),
            # NIP-22 nested comment: root first, direct parent LAST
            _mk("nested", 1111, [["e", _ROOT], ["e", "reply"]], 103),
            _mk("elsewhere", 1, [["e", "f" * 64]], 104),
            _mk("like", 7, [["e", _ROOT]], 105),
        ]
    )
    got = db.get_replies(_ROOT)
    ids = [e["id"] for e in got]
    # newest-first, comments included, non-replies excluded
    assert ids == ["nested", "comment", "reply"]


# --- 5. thread_view live re-REQ includes 1111 (tier-1 pin) -------------------


def test_thread_view_live_requery_includes_1111():
    on_event_received = _extract_method(
        _THREAD_VIEW_PATH, "ThreadView", "on_event_received"
    )
    requested = []

    class _FakeView:
        event_id = _ROOT
        _pending_parents = []

        class _Client:
            @staticmethod
            def request_once(sub_id, filt):
                requested.append((sub_id, filt))

        client = _Client()

        def _schedule_replies_refresh(self):
            pass

    view = _FakeView()
    reply_id = "r" * 64
    # signal signature: (client, eid, pubkey, content, tags_json)
    on_event_received(view, None, reply_id, "p" * 64, "hi", json.dumps([["e", _ROOT]]))
    assert requested == [
        (f"thread_replies_{reply_id[:8]}", {"kinds": [1, 1111], "#e": [reply_id], "limit": 50})
    ]
