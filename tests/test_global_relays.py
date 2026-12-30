"""GLOBAL RELAYS (spec multi-account-switching-v1 §C + RELAY-GLOBAL-FIX) —
tier-1 mock-gi.

`global` is a LOCAL entry flag (same nature as search/sync — never a wire
marker): stored device-level in global_relay_entries, merged into the
effective connection/routing set (account ∪ global, dedupe by url, global
wins), and — since RELAY-GLOBAL-FIX — the relay IS advertised in the
account's kind-10002 (the published list converges with the app's effective
set). Entry mutations resolve through the effective entry so global relays
stay editable/removable like any other row."""

import json

from test_relay_settings_ui import FakeClient, _unbound_client

import gnostr.relay_entries as re_

A1 = "wss://a1.example"
A2 = "wss://a2.example"
G = "wss://global.example"
SYNC_R = "wss://sync.example"


def _entry(url, roles=("read", "write"), enabled=True, global_=False):
    e = {"url": url, "roles": list(roles), "enabled": enabled}
    if global_:
        e["global"] = True
    return e


def _cfg(c):
    with open(c.config_file) as f:
        return json.load(f)


class PubClient(FakeClient):
    """FakeClient with the REAL publish_relay_list (base fake stubs it out)."""

    def __init__(self, entries=None):
        super().__init__(entries)
        self.published_events = []
        self.publish_relay_list = _unbound_client("publish_relay_list").__get__(self)

    def _dispatch_signed(self, event, label):
        self.published_events.append(event)


# -- pure relay_entries layer --------------------------------------------------


def test_normalize_entry_preserves_global_flag():
    e = re_.normalize_entry(_entry(G, global_=True))
    assert e["global"] is True
    assert re_.normalize_entry(_entry(A1)).get("global") is None


def test_relay10002_tags_includes_global():
    # RELAY-GLOBAL-FIX: the published list is the effective set — global
    # relays are advertised; only the `global` FLAG stays off the wire.
    tags = re_.relay10002_tags([_entry(A1), _entry(G, global_=True)])
    urls = {t[1] for t in tags}
    assert urls == {A1, G}
    for t in tags:
        assert len(t) <= 3  # ["r", url, marker?] — no global marker on wire


def test_replace_from_profile_preserves_global_and_sync():
    entries = [
        _entry(A1),
        _entry(G, global_=True),
        _entry(SYNC_R, roles=["sync", "read", "write"]),
    ]
    added, removed = re_.replace_from_profile(entries, [{"url": "wss://new.example"}])
    urls = {e["url"] for e in entries}
    assert urls == {G, SYNC_R, "wss://new.example"}
    assert removed == [A1]
    assert added == ["wss://new.example"]


def test_replace_from_profile_empty_is_noop():
    entries = [_entry(A1)]
    added, removed = re_.replace_from_profile(entries, [])
    assert (added, removed) == ([], [])
    assert [e["url"] for e in entries] == [A1]


def test_replace_from_profile_collision_keeps_local_entry():
    entries = [_entry(G, roles=["dm"], global_=True)]
    added, removed = re_.replace_from_profile(
        entries, [{"url": G, "roles": ["read", "write"]}]
    )
    assert (added, removed) == ([], [])
    assert entries[0]["roles"] == ["dm"]  # preserved entry keeps its roles
    assert entries[0]["global"] is True


# -- client: effective set + merge rule -----------------------------------------


def test_relay_urls_merges_account_and_global():
    c = FakeClient(entries=[_entry(A1), _entry(G, enabled=False)])
    c.global_relay_entries = [_entry(G)]
    # global entry wins over the parked account entry (dedupe by url)
    assert c.relay_urls == {A1, G}


def test_global_disabled_entry_wins_over_enabled_account_entry():
    c = FakeClient(entries=[_entry(G)])
    c.global_relay_entries = [_entry(G, enabled=False)]
    assert c.relay_urls == set()


def test_effective_entries_order_and_dedupe():
    c = FakeClient(entries=[_entry(A1), _entry(G, roles=["dm"])])
    c.global_relay_entries = [_entry(G, roles=["read", "write"])]
    eff = c._effective_relay_entries()
    assert [e["url"] for e in eff] == [A1, G]
    assert eff[1]["roles"] == ["read", "write"]  # global wins


def test_relay_urls_setter_never_copies_globals_into_bucket():
    c = FakeClient(entries=[_entry(A1)])
    c.global_relay_entries = [_entry(G)]
    c.relay_urls = {A1, G}
    assert {e["url"] for e in c.relay_entries} == {A1}


# -- set_relay_global moves entries ----------------------------------------------


def test_set_relay_global_moves_entry_both_ways():
    c = FakeClient(entries=[_entry(A1, roles=["read", "dm"], enabled=False)])
    c.global_relay_entries = []
    assert c.set_relay_global(A1, True) is True
    assert c.relay_entries == []
    moved = c.global_relay_entries[0]
    assert moved["roles"] == ["read", "dm"]  # roles + enabled preserved
    assert moved["enabled"] is False
    assert moved["global"] is True
    assert c.set_relay_global(A1, True) is False  # already global
    assert c.set_relay_global(A1, False) is True
    back = c.relay_entries[0]
    assert back["url"] == A1 and "global" not in back
    assert c.global_relay_entries == []
    assert ("relay-list-updated",) in c.emitted
    assert c.scheduled  # account 10002 changed either way -> debounced republish
    data = _cfg(c)
    assert data["global_relay_entries"] == []  # persisted device state


def test_set_relay_global_unknown_url():
    c = FakeClient(entries=[_entry(A1)])
    c.global_relay_entries = []
    assert c.set_relay_global("wss://nope.example", True) is False
    assert c.set_relay_global(A1, False) is False  # not global


# -- RELAY-GLOBAL-FIX: mutations resolve through the effective entry -----------


def test_set_relay_roles_works_on_global_entry():
    c = FakeClient(entries=[])
    c.global_relay_entries = [_entry(G, roles=["read"])]
    assert c.set_relay_roles(G, ["read", "write"]) is True
    assert c.global_relay_entries[0]["roles"] == ["read", "write"]


def test_set_relay_enabled_works_on_global_entry():
    c = FakeClient(entries=[])
    c.global_relay_entries = [_entry(G)]
    assert c.set_relay_enabled(G, False) is True
    assert c.global_relay_entries[0]["enabled"] is False


def test_remove_relay_entry_removes_global_entry():
    c = FakeClient(entries=[_entry(A1)])
    c.global_relay_entries = [_entry(G)]
    assert c.remove_relay_entry(G) is True
    assert c.global_relay_entries == []
    assert {e["url"] for e in c.relay_entries} == {A1}
    assert c.remove_relay_entry("wss://nope.example") is False


def test_move_relay_entry_reorders_global_list():
    # R4: the move happens on the MERGED view and materializes relay_order;
    # the container keeps membership only (order lives in the one list).
    c = FakeClient(entries=[])
    c.global_relay_entries = [_entry(G), _entry(A1)]
    assert c.move_relay_entry(A1, -1) is True
    assert [e["url"] for e in c._effective_relay_entries()] == [A1, G]
    assert c.relay_order == [A1, G]
    assert [e["url"] for e in c.global_relay_entries] == [G, A1]  # untouched


def test_add_relay_entry_rejects_global_url():
    c = FakeClient(entries=[])
    c.global_relay_entries = [_entry(G)]
    assert c.add_relay_entry(G) is False
    assert c.relay_entries == []


def test_import_merge_skips_global_urls():
    # Importing a 10002 that contains a global relay: the global entry is
    # kept as-is and no shadow copy lands in the account bucket (no
    # duplicate, nothing hidden).
    c = FakeClient(entries=[_entry(A1)])
    c.global_relay_entries = [_entry(G)]
    c.import_relays_from_profile([A1, G, "wss://new.example"])
    assert {e["url"] for e in c.relay_entries} == {A1, "wss://new.example"}
    assert [e["url"] for e in c.global_relay_entries] == [G]


def test_import_replace_skips_global_urls():
    c = FakeClient(entries=[_entry(A1)])
    c.global_relay_entries = [_entry(G)]
    added = c.import_relays_from_profile([G, "wss://new.example"], replace=True)
    assert added == ["wss://new.example"]
    assert {e["url"] for e in c.relay_entries} == {"wss://new.example"}
    assert [e["url"] for e in c.global_relay_entries] == [G]


# -- publish + routing see the merged set -----------------------------------------


def test_publish_relay_list_advertises_global():
    # RELAY-GLOBAL-FIX: global relays are part of the published 10002 so
    # other clients see the same effective configuration.
    c = PubClient(entries=[_entry(A1), _entry(G, global_=True)])
    c.my_pubkey = "aa" * 32
    c.my_privkey = "11" * 32
    c.publish_relay_list()
    assert len(c.published_events) == 1
    urls = {t[1] for t in c.published_events[0]["tags"]}
    assert urls == {A1, G}


def test_publish_relay_list_includes_separate_global_list():
    # The device-level list (global_relay_entries) merges into the published
    # tags too — not just in-bucket global flags.
    c = PubClient(entries=[_entry(A1)])
    c.global_relay_entries = [_entry(G)]
    c.my_pubkey = "aa" * 32
    c.my_privkey = "11" * 32
    c.publish_relay_list()
    urls = {t[1] for t in c.published_events[0]["tags"]}
    assert urls == {A1, G}


def test_routed_relays_write_includes_global():
    class R:
        def __init__(self, url):
            self.url = url

    c = FakeClient(entries=[_entry(A1)])
    c.global_relay_entries = [_entry(G)]
    c.active_relays = {A1: R(A1), G: R(G)}
    out = c._routed_relays("write")
    assert set(out) == {A1, G}  # publish fan-out sees the merged set


def test_connect_set_includes_global():
    c = FakeClient(entries=[_entry(A1)])
    c.global_relay_entries = [_entry(G)]
    urls = re_.enabled_urls(c._effective_relay_entries())
    assert set(urls) == {A1, G}  # connect_all iterates this set


def test_global_entries_persist_top_level():
    c = FakeClient(entries=[_entry(A1)])
    c.global_relay_entries = [_entry(G)]
    c.save_config()
    data = _cfg(c)
    assert data["global_relay_entries"][0]["url"] == G
    assert all(e["url"] != G for e in data["relay_entries"])
