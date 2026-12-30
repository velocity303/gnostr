"""ACCOUNT SWITCH RELAY SYNC (spec multi-account-switching-v1 §D) — tier-1
mock-gi.

Push (R2): flush_relay_list_publish forces the debounced kind-10002 publish
immediately when dirty — the switch/logout flow calls it BEFORE unbinding
(no signer after set_keys(None, None)). Pull (R3, rewritten by
relay-config-ordering-truth-v1 §4): the first relay CONNECTED edge after a
sign-in opens the own-10002 collect window and reconciles against the
newest-across-relays event; the manual Import button alone keeps the
replace path (global + sync-role entries preserved). Purge keeps device
state (registry, globals).
"""

import json
import types

from test_relay_settings_ui import FakeClient, _unbound_client

PK_A = "aa" * 32
PRIV = "11" * 32
OLD_R = "wss://old.example"
NEW_R = "wss://new.example"
SYNC_R = "wss://sync.example"
G = "wss://global.example"


class SwitchClient(FakeClient):
    """FakeClient with the REAL debounce machinery (the base fake stubs
    _schedule_relay_list_publish / publish_relay_list out)."""

    def __init__(self, entries=None):
        super().__init__(entries)
        self.published_lists = 0
        self._schedule_relay_list_publish = _unbound_client(
            "_schedule_relay_list_publish"
        ).__get__(self)
        self._publish_relay_list_now = _unbound_client(
            "_publish_relay_list_now"
        ).__get__(self)
        self.publish_relay_list = lambda: setattr(
            self, "published_lists", self.published_lists + 1
        )


class FakeRelay:
    def __init__(self, url):
        self.url = url
        self.requests = []
        self.closed = False

    def request_once(self, sub_id, filters):
        self.requests.append((sub_id, filters))

    def close(self):
        self.closed = True


def _status(url, state):
    return types.SimpleNamespace(url=url, status=state, details="")


# -- push: flush_relay_list_publish (R2) ----------------------------------------


def test_flush_publishes_only_when_dirty():
    c = SwitchClient()
    assert c.flush_relay_list_publish() is False  # nothing pending
    c._schedule_relay_list_publish()
    assert c.flush_relay_list_publish() is True
    assert c.published_lists == 1
    assert c.flush_relay_list_publish() is False  # clean again


def test_flush_cancels_pending_timer():
    c = SwitchClient()
    c._schedule_relay_list_publish()
    assert c._relay_list_timer == 1  # GLib stub timer id
    c.flush_relay_list_publish()
    assert c._relay_list_timer is None
    assert c.published_lists == 1


def test_debounce_clears_dirty_flag():
    c = SwitchClient()
    c._schedule_relay_list_publish()
    c._publish_relay_list_now()  # normal debounce expiry path
    assert c.published_lists == 1
    assert c.flush_relay_list_publish() is False


# -- pull: own-10002 replace-fetch on switch (R3) ---------------------------------


def test_set_keys_arms_pull_and_unbind_disarms():
    c = SwitchClient()
    c.set_keys(PK_A, PRIV)
    assert c._relay_pull_pending is True
    c.set_keys(None, None)
    assert c._relay_pull_pending is False


def test_first_connected_opens_reconcile_pull_once():
    # GNOSTR-RELAYCFG-R3: the §D pull is a collect-window reconcile, not a
    # blind first-arrival replace — no _import_replace flag may be armed.
    c = SwitchClient()
    c.set_keys(PK_A, PRIV)
    r = FakeRelay(NEW_R)
    c.active_relays = {NEW_R: r}
    c._handle_status(NEW_R, _status(NEW_R, "CONNECTED"))
    assert len(r.requests) == 1
    assert r.requests[0][1]["kinds"] == [10002]
    assert r.requests[0][1]["authors"] == [PK_A]
    assert getattr(c, "_import_replace", False) is False
    assert c._relay_pull is not None  # window open, candidates pending
    assert c._autosync_pending is True
    c._handle_status(NEW_R, _status(NEW_R, "CONNECTED"))
    assert len(r.requests) == 1  # one-shot per sign-in


def test_pull_replace_preserves_global_and_sync():
    c = SwitchClient(
        entries=[
            {"url": OLD_R, "roles": ["read", "write"], "enabled": True},
            {"url": SYNC_R, "roles": ["sync", "read", "write"], "enabled": True},
        ]
    )
    c.global_relay_entries = [
        {"url": G, "roles": ["read", "write"], "enabled": True, "global": True}
    ]
    c._import_replace = True
    c._merge_relays([{"url": NEW_R, "roles": ["read", "write"], "enabled": True}])
    urls = {e["url"] for e in c.relay_entries}
    assert urls == {SYNC_R, NEW_R}  # OLD_R replaced away, sync-role kept
    assert c.global_relay_entries[0]["url"] == G  # globals never in the bucket


def test_empty_fetch_is_noop():
    c = SwitchClient(
        entries=[{"url": OLD_R, "roles": ["read", "write"], "enabled": True}]
    )
    c._import_replace = True
    c._merge_relays([])  # failed/empty 10002 fetch
    assert {e["url"] for e in c.relay_entries} == {OLD_R}


# -- purge keeps device state -------------------------------------------------------


def test_purge_keeps_registry_and_global_relays():
    c = SwitchClient(
        entries=[{"url": OLD_R, "roles": ["read", "write"], "enabled": True}]
    )
    c.add_account(PK_A)
    c.global_relay_entries = [
        {"url": G, "roles": ["read", "write"], "enabled": True, "global": True}
    ]
    c.set_keys(PK_A, PRIV)  # writes the accounts:<pk> bucket
    c.my_pubkey = None  # logout ordering: purge runs after unbind
    c.db.purge_account.return_value = 0
    c.purge_account(PK_A)
    with open(c.config_file) as f:
        data = json.load(f)
    assert PK_A not in data.get("accounts", {})
    assert PK_A in data["accounts_registry"]  # device state survives
    assert data["global_relay_entries"][0]["url"] == G
