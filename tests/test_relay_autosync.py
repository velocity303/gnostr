"""RELAY-AUTOSYNC — periodic two-way drift sync between local relay config
and the published kind-10002.

Tier-1 mock-gi (tests/AGENTS.md): the pure merge rule is tested directly on
gnostr.relay_autosync; the client wiring (timer lifecycle, event routing,
conflict signal) reuses the test_relay_settings_ui ast-binding harness.

Acceptance mapped:
* diff/merge rule unit tests: local-only / remote-only / conflict / flag-change
* drift introduced via a second 10002 event is picked up WITHOUT pressing Sync
* no timer leaks on account switch (set_keys unbind disarms)
"""

import json
import threading
import types

import pytest

import gnostr  # real package; carries relay_autosync + relay_entries
from test_relay_settings_ui import FakeClient, _NS

from gnostr import relay_autosync as ra

PK = "ab" * 32
PRIV = "11" * 32
A = "wss://a.example"
B = "wss://b.example"
C = "wss://c.example"
G = "wss://global.example"
T0 = 1_700_000_000


# ---------------------------------------------------------------------------
# pure merge rule
# ---------------------------------------------------------------------------


def _local(url, roles=("read", "write"), enabled=True, **kw):
    e = {"url": url, "roles": list(roles), "enabled": enabled}
    e.update(kw)
    return e


def _remote(url, roles=("read", "write")):
    return {"url": url, "roles": list(roles), "enabled": True}


def test_wire_roles_projection():
    assert ra.wire_roles(["read", "write"]) == frozenset({"read", "write"})
    assert ra.wire_roles(["dm"]) == frozenset({"write"})
    assert ra.wire_roles(["search"]) == frozenset()
    assert ra.wire_roles(None) == frozenset()


def test_identical_state_is_noop():
    plan = ra.reconcile([_local(A)], [_remote(A)], T0, {A: T0 - 10}, {})
    assert plan == {
        "add": [],
        "update": [],
        "remove": [],
        "prune_tombstones": [],
        "conflicts": [],
        "publish": False,
    }


def test_local_only_newer_publishes():
    # user added A locally after the last publish: keep + publish
    plan = ra.reconcile([_local(A)], [], T0 - 5, {A: T0}, {})
    assert plan["add"] == [] and plan["remove"] == []
    assert plan["publish"] is True


def test_remote_only_adds():
    # another client added B and published; our stamp map never saw it
    plan = ra.reconcile([], [_remote(B)], T0, {}, {})
    assert [e["url"] for e in plan["add"]] == [B]
    assert plan["add"][0]["roles"] == ["read", "write"]
    assert plan["publish"] is True  # local list grew; wire already agrees,
    # but the additive publish is idempotent and keeps replaceable-kind fresh


def test_local_only_remote_newer_default_flags_removed():
    # remote deleted A after our last local change: follow the deletion
    plan = ra.reconcile([_local(A)], [], T0, {A: T0 - 100}, {})
    assert plan["remove"] == [A]
    assert plan["conflicts"] == []


def test_local_only_remote_newer_custom_flags_conflict():
    # remote deleted C but we hold custom flags (read-only): never guess
    plan = ra.reconcile([_local(C, roles=["read"])], [], T0, {C: T0 - 100}, {})
    assert plan["remove"] == []
    assert plan["conflicts"] and plan["conflicts"][0]["url"] == C
    assert plan["publish"] is False  # conflicts alone never re-publish


def test_flag_strip_conflict_keeps_local():
    # remote (newer) says read-only; local has read+write: stripping write is
    # destructive -> conflict, keep local, do not publish
    plan = ra.reconcile(
        [_local(A, roles=["read", "write"])],
        [_remote(A, roles=["read"])],
        T0,
        {A: T0 - 50},
        {},
    )
    assert plan["update"] == []
    assert plan["conflicts"] and plan["conflicts"][0]["url"] == A
    assert plan["publish"] is False


def test_flag_grant_remote_newer_updates():
    # remote (newer) adds write on top of local read: pure grant, adopt
    plan = ra.reconcile(
        [_local(A, roles=["read"])],
        [_remote(A, roles=["read", "write"])],
        T0,
        {A: T0 - 50},
        {},
    )
    assert plan["update"] and plan["update"][0]["url"] == A
    assert plan["update"][0]["roles"] == ["read", "write"]
    assert plan["conflicts"] == []
    assert plan["publish"] is True


def test_local_flag_change_newer_wins_publish():
    # we demoted to read-only after the remote event: local wins, publish
    plan = ra.reconcile(
        [_local(A, roles=["read"])],
        [_remote(A, roles=["read", "write"])],
        T0 - 50,
        {A: T0},
        {},
    )
    assert plan["update"] == []
    assert plan["publish"] is True


def test_tombstone_beats_remote_copy():
    # we deleted A locally (tombstone) and the delete has not reached the
    # wire yet: stay deleted, publish the removal
    plan = ra.reconcile([], [_remote(A)], T0 - 10, {}, {A: T0})
    assert plan["add"] == []
    assert plan["publish"] is True


def test_remote_readd_beats_tombstone():
    # another client re-added A after our delete: adopt + prune tombstone
    plan = ra.reconcile([], [_remote(A)], T0, {}, {A: T0 - 10})
    assert [e["url"] for e in plan["add"]] == [A]
    assert plan["prune_tombstones"] == [A]


def test_global_and_sync_entries_preserved():
    # G is device-global, S is a sync-role entry: neither may be added,
    # removed or re-published on account of remote drift (no ping-pong).
    local = [
        _local(A),
        _local(G, **{"global": True}),
        _local("wss://s.example", roles=["sync", "read", "write"]),
    ]
    plan = ra.reconcile(local, [_remote(A)], T0, {}, {})
    assert plan == {
        "add": [],
        "update": [],
        "remove": [],
        "prune_tombstones": [],
        "conflicts": [],
        "publish": False,
    }
    # remote missing the global entry must not trigger a publish either
    plan2 = ra.reconcile([_local(G, **{"global": True})], [], T0, {}, {})
    assert plan2["publish"] is False
    assert plan2["remove"] == []


def test_parked_local_newer_publishes():
    # we parked A after the last publish: wire must drop it, entry stays
    plan = ra.reconcile([_local(A, enabled=False)], [_remote(A)], T0 - 10, {A: T0}, {})
    assert plan["update"] == []
    assert plan["remove"] == []
    assert plan["publish"] is True


def test_parked_local_older_than_remote_unparks():
    # another client re-enabled A after our park: remote wins, unpark
    plan = ra.reconcile([_local(A, enabled=False)], [_remote(A)], T0, {A: T0 - 10}, {})
    assert plan["update"] and plan["update"][0]["url"] == A
    assert plan["update"][0]["enabled"] is True


def test_legacy_unstamped_defaults_lose_to_remote():
    # pre-feature entry (no stamp, default flags): a newer remote that lacks
    # it is treated as a remote deletion -> removed (documented LWW rule)
    plan = ra.reconcile([_local(A)], [], T0, {}, {})
    assert plan["remove"] == [A]


def test_conflict_summary_single_and_multi():
    s1 = ra.conflict_summary([{"url": A, "reason": "x"}])
    assert A in s1 and "Import" in s1
    s2 = ra.conflict_summary([{"url": A, "reason": "x"}, {"url": B, "reason": "y"}])
    assert "2 relays" in s2


# ---------------------------------------------------------------------------
# client wiring (ast-bound FakeClient harness)
# ---------------------------------------------------------------------------


class TimerTracker:
    """Replace the harness GLib stub timers so tests can assert that at most
    one autosync source is ever live (the no-timer-leak acceptance). fire()
    models GLib retiring a one-shot source that returned False."""

    def __init__(self):
        self.live = set()
        self.armed = []  # (id, seconds)
        self._next = 100
        self.last_fn = None
        self.last_id = None

    def timeout_add_seconds(self, secs, fn, *a):
        i = self._next
        self._next += 1
        self.live.add(i)
        self.armed.append((i, secs))
        self.last_fn = fn
        self.last_id = i
        return i

    def source_remove(self, i):
        self.live.discard(i)
        return True

    def fire(self):
        self.live.discard(self.last_id)
        return self.last_fn()


def _tracker():
    t = TimerTracker()
    _NS["GLib"].timeout_add_seconds = t.timeout_add_seconds
    _NS["GLib"].source_remove = t.source_remove
    return t


@pytest.fixture(autouse=True)
def _restore_glib_stub():
    """The harness GLib stub is a shared module-level object — restore the
    stock stubs after each test so sibling test files see untouched timers."""
    g = _NS["GLib"]
    prior = (g.timeout_add_seconds, g.source_remove)
    yield
    g.timeout_add_seconds, g.source_remove = prior


class AutoSyncClient(FakeClient):
    """FakeClient + the RELAY-AUTOSYNC state the real __init__ seeds."""

    def __init__(self, entries=None, globals_=None):
        super().__init__(entries)
        self.global_relay_entries = globals_ or []
        self.my_pubkey = None
        self.my_privkey = None
        self.accounts_registry = {}
        self.current_account = None
        self._config_payload = {}
        self._relay_ts = {}
        self._relay_tombstones = {}
        self._relay_autosync_source = None
        self._autosync_pending = False
        self._autosync_conflict_sig = None
        self._relay_pull = None  # GNOSTR-RELAYCFG-R3 collect window
        # _handle_eose reads these unguarded in the real client; the window
        # fan-in test drives the real EOSE path.
        self._dm_status_by_sub = {}
        self._dm_status_batches = {}
        self._import_replace = False
        self._relay_pull_pending = False
        self.seen_events = set()
        self._event_buffer = []
        self._event_buffer_lock = threading.Lock()
        self._flush_scheduled = False
        self.connects = []

    def connect(self, signal, fn):
        self.connects.append(signal)


class FakeRelay:
    def __init__(self, url):
        self.url = url
        self.requests = []
        self.closed = False

    def request_once(self, sub_id, filters):
        self.requests.append((sub_id, filters))

    def close(self):
        self.closed = True


def _ev10002(entries, created_at):
    tags = []
    for e in entries:
        for role in e.get("roles", ["read", "write"]):
            if role in ("read", "write"):
                tags.append(["r", e["url"], role])
    return {
        "id": "ee" * 32,
        "kind": 10002,
        "pubkey": PK,
        "created_at": created_at,
        "tags": tags,
    }


# -- timer lifecycle ----------------------------------------------------------


def test_login_arms_timer_logout_disarms():
    t = _tracker()
    c = AutoSyncClient()
    c.set_keys(PK, PRIV)
    assert c._relay_autosync_source in t.live
    c.set_keys(None, None)
    assert c._relay_autosync_source is None
    assert t.live == set()  # nothing leaked


def test_account_switch_leaves_exactly_one_timer():
    t = _tracker()
    c = AutoSyncClient()
    c.set_keys(PK, PRIV)
    c.set_keys(None, None)  # switch_to_account always passes through unbind
    c.set_keys("cd" * 32, PRIV)
    assert len(t.live) == 1
    assert c._relay_autosync_source in t.live


def test_interval_config_default_and_clamp():
    c = AutoSyncClient()
    assert c._relay_sync_interval_s() == 15 * 60
    c._config_payload = {"relay_sync_interval_min": 5}
    assert c._relay_sync_interval_s() == 5 * 60
    c._config_payload = {"relay_sync_interval_min": 0}
    assert c._relay_sync_interval_s() == 0  # 0 disables
    c._config_payload = {"relay_sync_interval_min": "bogus"}
    assert c._relay_sync_interval_s() == 15 * 60
    c._config_payload = {"relay_sync_interval_min": 99999}
    assert c._relay_sync_interval_s() == 1440 * 60


def test_disabled_interval_arms_nothing():
    t = _tracker()
    c = AutoSyncClient()
    c._config_payload = {"relay_sync_interval_min": 0}
    c.set_keys(PK, PRIV)
    assert c._relay_autosync_source is None
    assert t.live == set()


def test_interval_knob_survives_save_config():
    c = AutoSyncClient()
    c.set_keys(PK, PRIV)
    c._config_payload["relay_sync_interval_min"] = 7
    c.save_config()  # payload is rebuilt each save — the knob must survive
    data = json.load(open(c.config_file))
    assert data["relay_sync_interval_min"] == 7
    assert c._relay_sync_interval_s() == 7 * 60


def test_tick_reqs_own_10002_and_rearms():
    t = _tracker()
    c = AutoSyncClient()
    c.set_keys(PK, PRIV)
    r = FakeRelay(A)
    c.active_relays = {A: r}
    t.fire()  # fire the armed tick
    assert c._autosync_pending is True
    assert r.requests and r.requests[0][1]["kinds"] == [10002]
    assert r.requests[0][1]["authors"] == [PK]
    assert len(t.live) == 1  # old source retired, exactly one re-armed


# -- drift picked up without the Sync button ----------------------------------


def test_drift_picked_up_without_sync_button():
    t = _tracker()
    c = AutoSyncClient()
    c.set_keys(PK, PRIV)
    # set_keys installs the default entry set for a fresh account; the user
    # then has A configured (stamped before the remote event).
    c.relay_entries = [_local(A)]
    c._relay_ts[A] = T0 - 1000
    r = FakeRelay(A)
    c.active_relays = {A: r}
    t.fire()  # periodic tick fires the REQ — no user interaction
    # relay answers with a newer list that added B (another client's change).
    # GNOSTR-RELAYCFG-R3: the event is only a CANDIDATE until the answering
    # relay echoes EOSE closes the collect window.
    c._handle_event(_ev10002([_remote(A), _remote(B)], T0))
    assert c._relay_pull is not None, "window stays open until EOSE"
    assert all(e["url"] != B for e in c.relay_entries), "no first-arrival apply"
    c._handle_eose(r.requests[0][0], A)
    urls = [e["url"] for e in c.relay_entries]
    assert B in urls, "remote-only relay must appear without pressing Sync"
    assert c._autosync_pending is False
    assert c.scheduled, "drift reconcile schedules the debounced re-publish"


def test_local_delete_not_resurrected_via_event_path():
    t = _tracker()
    c = AutoSyncClient()
    c.set_keys(PK, PRIV)
    c.relay_entries = [_local(A)]
    c.remove_relay_entry(A)  # stamps the tombstone
    assert c._relay_tombstones.get(A)
    r = FakeRelay(A)
    c.active_relays = {A: r}
    t.fire()
    c._handle_event(_ev10002([_remote(A)], int(__import__("time").time()) - 3600))
    c._handle_eose(r.requests[0][0], A)  # settle the collect window
    assert all(e["url"] != A for e in c.relay_entries)  # stays deleted


def test_import_replace_wins_over_autosync_flag():
    # an Import in flight must consume the event through the replace path,
    # not the additive reconcile (explicit user override).
    c = AutoSyncClient()
    c.my_pubkey = PK
    c._autosync_pending = True
    c._import_replace = True
    calls = []
    c._merge_relays = lambda parsed: calls.append(parsed)
    c._handle_event(_ev10002([_remote(B)], T0))
    assert calls, "replace path must have run"
    assert c._autosync_pending is True  # untouched by the replace path


# -- conflict notification -----------------------------------------------------


def test_conflict_emits_signal_once_per_distinct_set():
    _tracker()  # install tracked timers (asserted via emitted signals here)
    c = AutoSyncClient()
    c.set_keys(PK, PRIV)
    c.relay_entries = [_local(A, roles=["read", "write"])]
    c._relay_ts[A] = T0 - 50
    plan = c._autosync_reconcile([_remote(A, roles=["read"])], T0)
    assert plan["conflicts"]
    sigs = [e for e in c.emitted if e[0] == "relay-sync-conflicts"]
    assert len(sigs) == 1 and A in sigs[0][1]
    c._autosync_reconcile([_remote(A, roles=["read"])], T0)
    sigs2 = [e for e in c.emitted if e[0] == "relay-sync-conflicts"]
    assert len(sigs2) == 1  # same conflict set -> no toast spam


# -- stamps + persistence ------------------------------------------------------


def test_mutations_stamp_and_persist_per_account():
    c = AutoSyncClient()
    c.set_keys(PK, PRIV)
    c.relay_entries = [_local(A)]
    c.add_relay_entry(B)
    assert c._relay_ts.get(B)
    c.set_relay_roles(A, ["read"])
    assert c._relay_ts.get(A)
    c.remove_relay_entry(A)
    assert c._relay_tombstones.get(A) and A not in c._relay_ts
    c.save_config()
    data = json.load(open(c.config_file))
    bucket = data["accounts"][PK]
    assert bucket["relay_entry_ts"].get(B)
    assert bucket["relay_deleted_ts"].get(A)
    # second account starts clean (no stamp bleed across accounts)
    c.set_keys("cd" * 32, PRIV)
    assert c._relay_ts == {} and c._relay_tombstones == {}


def test_reconcile_add_opens_connection_and_stamps():
    c = AutoSyncClient()
    c.set_keys(PK, PRIV)
    plan = c._autosync_reconcile([_remote(B)], T0)
    assert plan["add"] and plan["publish"] is True
    assert [e["url"] for e in c.relay_entries] == [B]
    assert c._relay_ts[B] == T0  # stamped so the next tick is a no-op
    assert c.scheduled  # publish scheduled (idempotent refresh)
