"""GNOSTR-RELAYCFG-R4: unified relay_order — rank globals anywhere in the list
(spec docs/specs/relay-config-ordering-truth-v1.md §2/§3).

Tier-1 (tests/AGENTS.md): reuses the test_relay_settings_ui ast-binding
harness — real NostrClient methods exec'd from client.py onto a FakeClient.

Acceptance (spec V5): account [A,B] + global [G], empty relay_order ->
effective [A,B,G]; move G up twice -> [G,A,B] with relay_order materialized
and the kind-10002 r-tag order following; reload reproduces. Membership
never leaves its container; empty relay_order reproduces pre-R4 behavior.
"""

import ast
import json

from test_relay_settings_ui import FakeClient, _DIALOGS, _method

import gnostr

PK = "ab" * 32
PK2 = "cd" * 32
PRIV = "11" * 32
A = "wss://a.example"
B = "wss://b.example"
G = "wss://global.example"


def _entry(url, **kw):
    e = {"url": url, "roles": ["read", "write"], "enabled": True}
    e.update(kw)
    return e


class OrderClient(FakeClient):
    """FakeClient + the state the real NostrClient.__init__ seeds (same
    pattern as test_relay_autosync.AutoSyncClient)."""

    def __init__(self, entries=None, globals_=None):
        super().__init__(entries)
        self.global_relay_entries = globals_ or []
        self.relay_order = []
        self.my_pubkey = None
        self.my_privkey = None
        self.accounts_registry = {}
        self.current_account = None
        self._config_payload = {}
        self._relay_ts = {}
        self._relay_tombstones = {}

    def start_relay_autosync(self):
        pass  # timer lifecycle is test_relay_autosync's contract

    def stop_dm_poll(self):
        pass


def _urls(client):
    return [e["url"] for e in client._effective_relay_entries()]


def _v5_client(bound=None):
    # Bind FIRST (a first bind adopts/defaults the bucket, real-client
    # order of operations), then install the V5 membership.
    c = OrderClient()
    if bound:
        c.set_keys(bound, PRIV)
    c.relay_entries = [_entry(A), _entry(B)]
    c.global_relay_entries = [_entry(G, **{"global": True})]
    c.relay_order = []
    return c


# -- V5: the exact spec vector -------------------------------------------------


def test_v5_move_global_above_account_relays():
    c = _v5_client()
    # empty relay_order == today's implicit order
    assert _urls(c) == [A, B, G]
    assert c.move_relay_entry(G, -1) is True
    assert _urls(c) == [A, G, B]
    assert c.move_relay_entry(G, -1) is True
    assert _urls(c) == [G, A, B]
    # order materialized on first move; membership never moved containers
    assert c.relay_order == [G, A, B]
    assert [e["url"] for e in c.relay_entries] == [A, B]
    assert [e["url"] for e in c.global_relay_entries] == [G]
    # r-tag order follows the ranking for free (relay10002_tags walks the
    # effective view) + the debounced republish was scheduled
    tags = gnostr.relay_entries.relay10002_tags(c._effective_relay_entries())
    seen = []
    for t in tags:
        if t[0] == "r" and t[1] not in seen:
            seen.append(t[1])
    assert seen == [G, A, B]
    assert c.scheduled, "move must schedule the debounced 10002 republish"
    assert ("relay-list-updated",) in c.emitted


def test_v5_reload_reproduces_order():
    c = _v5_client(bound=PK)
    c.move_relay_entry(G, -1)
    c.move_relay_entry(G, -1)
    data = json.load(open(c.config_file))
    assert data["accounts"][PK]["relay_order"] == [G, A, B]
    # fresh client, same config: reload reproduces [G, A, B]
    c2 = OrderClient()
    c2.config_file = c.config_file
    c2.load_config()
    c2.set_keys(PK, PRIV)
    assert _urls(c2) == [G, A, B]
    # one more move: A up once -> [A, G, B]
    assert c2.move_relay_entry(A, -1) is True
    assert _urls(c2) == [A, G, B]
    assert c2.relay_order == [A, G, B]


# -- ordering rule -------------------------------------------------------------


def test_empty_order_reproduces_implicit_order():
    # no relay_order anywhere: byte-for-byte pre-R4 behavior, and nothing
    # is written to config (no migration).
    c = _v5_client()
    assert _urls(c) == [A, B, G]
    c.save_config()
    data = json.load(open(c.config_file))
    assert "relay_order" not in data


def test_unlisted_urls_sort_after_listed_in_implicit_order():
    c = _v5_client()
    c.relay_order = [B]
    assert _urls(c) == [B, A, G]
    c.relay_order = [G]
    assert _urls(c) == [G, A, B]


def test_move_unknown_url_is_noop():
    c = _v5_client()
    assert c.move_relay_entry("wss://nope.example", -1) is False
    assert c.relay_order == []
    assert not c.scheduled


def test_move_clamped_is_noop():
    c = _v5_client()
    assert c.move_relay_entry(A, -1) is False  # already first
    assert c.move_relay_entry(G, 1) is False  # already last
    assert c.relay_order == []
    assert not c.scheduled


def test_stale_order_entries_are_harmless():
    # a removed relay's url may linger in relay_order (harmless sort key);
    # a re-added relay keeps its old rank.
    c = _v5_client()
    c.relay_order = [G, A, B, "wss://gone.example"]
    assert _urls(c) == [G, A, B]


# -- persistence: per-account bucket -------------------------------------------


def test_relay_order_is_account_state():
    c = _v5_client(bound=PK)
    c.move_relay_entry(G, -1)
    c.move_relay_entry(G, -1)
    # switch to a second account: fresh bucket, implicit order (no leak)
    c.set_keys(PK2, PRIV)
    assert c.relay_order == []
    c2 = OrderClient()
    c2.config_file = c.config_file
    c2.load_config()
    c2.set_keys(PK2, PRIV)
    assert c2.relay_order == []
    # back to the first account: order restored
    c2.set_keys(PK, PRIV)
    assert c2.relay_order == [G, A, B]
    assert _urls(c2) == [G, A, B]


def test_logout_restores_legacy_view_order():
    # unbound (pre-login) view: order lives top-level, like relay_entries.
    c = _v5_client()
    c.move_relay_entry(G, -1)
    c.move_relay_entry(G, -1)
    data = json.load(open(c.config_file))
    assert data["relay_order"] == [G, A, B]
    c2 = OrderClient()
    c2.config_file = c.config_file
    c2.load_config()
    assert c2.relay_order == [G, A, B]


# -- coercion (pure module) -----------------------------------------------------


def test_clean_relay_order_coercion():
    cr = gnostr.relay_entries.clean_relay_order
    assert cr(None) == []
    assert cr("nope") == []
    assert cr([A, " " + G + " ", A]) == [A, G]
    assert cr([A, 42, "", None, G]) == [A, G]
    assert cr(["wss://x.example/"]) == ["wss://x.example"]


# -- UI: ends are insensitive (spec §9: keep buttons, no drag-and-drop) --------


def test_ui_ends_are_insensitive():
    refresh = ast.unparse(_method("refresh"))
    assert "set_sensitive(idx > 0)" in refresh
    assert "set_sensitive(idx < len(items) - 1)" in refresh
    row = ast.unparse(_method("_build_relay_row"))
    assert "self.relay_rows[url]['up'] = up" in row
    assert "self.relay_rows[url]['down'] = down" in row
    # no drag-and-drop affordance was introduced (spec §9)
    src = open(_DIALOGS).read()
    assert "drag_begin" not in src
