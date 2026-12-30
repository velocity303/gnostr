"""GNOSTR-RELAYCFG-R3 — the §D pull is a newest-across-relays RECONCILE.

Spec: docs/specs/relay-config-ordering-truth-v1.md §4 (ingest rule). Before
R3 an own kind-10002 was ingested on ARRIVAL: the first relay to answer the
login pull replaced local state wholesale (D1 — a lagging relay resurrected
deleted relays), and any own-10002 drifting past on a live feed sub was
additively merged into local state (D2 — a random stale event is not a sync
signal). After R3, relay_autosync.reconcile (via client._autosync_reconcile)
is the ONLY automatic own-10002 ingest path, and it runs ONCE per pull,
against the MAX-created_at candidate.

Acceptance mapped:
* V1 resurrection guard on the pull path (lagging relay cannot roll back)
* V4 newest-across-relays (late newer event wins; older never touches state)
* window fan-in (all answering relays EOSE) + 5 s wall-clock cap
* no answer at all is a no-op (absence of an event is not drift)
* D2: own-10002 on a live sub with no open window is dropped
* the manual Import-from-profile button keeps replace semantics

Tier-1 mock-gi (tests/AGENTS.md): reuses the ast-binding harness from
test_relay_autosync (FakeClient binds the REAL client.py methods).
"""

import time

import pytest

from test_relay_autosync import (
    A,
    B,
    C,
    PK,
    PRIV,
    T0,
    AutoSyncClient,
    FakeRelay,
    _NS,
    _ev10002,
    _local,
    _remote,
)

NOW = int(time.time())


@pytest.fixture(autouse=True)
def _restore_glib_stub():
    """The harness GLib stub is a shared module-level object — restore the
    stock stubs after each test so sibling test files see untouched timers."""
    g = _NS["GLib"]
    prior = (g.timeout_add, g.timeout_add_seconds, g.source_remove)
    yield
    g.timeout_add, g.timeout_add_seconds, g.source_remove = prior


class _MsTimers:
    """Capture GLib.timeout_add (the R3 window cap is a ms timer, unlike the
    autosync tick's seconds timer) so tests fire the deadline by hand."""

    def __init__(self):
        self.armed = []  # (id, ms)
        self._next = 500
        self.last = None

    def timeout_add(self, ms, fn, *a):
        i = self._next
        self._next += 1
        self.armed.append((i, ms))
        self.last = (i, ms, fn)
        return i

    def source_remove(self, i):
        return True

    def fire(self):
        _, _, fn = self.last
        return fn()


def _two_relay_client():
    """Signed-in client with A + B configured as read+write relays and both
    sockets up — the shape a §D pull fans out to."""
    c = AutoSyncClient()
    c.set_keys(PK, PRIV)
    c.relay_entries = [_local(A), _local(B)]
    c._relay_ts = {A: T0, B: T0}
    c._relay_tombstones = {}
    r_a, r_b = FakeRelay(A), FakeRelay(B)
    c.active_relays = {A: r_a, B: r_b}
    return c, r_a, r_b


def _urls(c):
    return {e["url"] for e in c.relay_entries}


_id_seq = iter(range(1, 10_000))


def _ev(entries, created_at):
    """_ev10002 reuses one fixed id; two candidates in one window must be
    distinct events or the seen-events dedup swallows the second."""
    ev = _ev10002(entries, created_at)
    ev["id"] = f"{next(_id_seq):064x}"
    return ev


# ---------------------------------------------------------------------------
# V1 — resurrection guard on the §D pull path (D1 fix)
# ---------------------------------------------------------------------------


def test_v1_lagging_relay_cannot_resurrect_deleted_relay():
    c, r_a, _ = _two_relay_client()
    # Local truth: C was deleted AFTER the event the lagging relay holds
    # (C is gone from the entry set; the tombstone is what guards it).
    c._relay_tombstones[C] = NOW
    c.pull_relay_list("login")
    assert r_a.requests, "the pull REQs the connected read relay"
    # The lagging relay answers with its OLD list that still lists C.
    c._handle_event(_ev([_remote(A), _remote(C)], NOW - 3600))
    c._handle_eose(r_a.requests[0][0], A)
    assert C not in _urls(c), "a stale pull must not resurrect a deleted relay"
    assert A in _urls(c)


def test_v1_stale_pull_cannot_rollback_newer_local_state():
    c, r_a, _ = _two_relay_client()
    # Local truth: B was added/edited after the answering relay's event.
    c._relay_ts[B] = NOW
    c.relay_entries = [_local(A), _local(B, roles=["read"])]
    c.pull_relay_list("login")
    c._handle_event(_ev([_remote(A)], NOW - 3600))
    c._handle_eose(r_a.requests[0][0], A)
    assert _urls(c) == {A, B}
    assert next(e for e in c.relay_entries if e["url"] == B)["roles"] == [
        "read"
    ], "local roles newer than the remote event must survive"


# ---------------------------------------------------------------------------
# V4 — newest-across-relays, never first-arrival
# ---------------------------------------------------------------------------


def test_v4_late_newer_event_wins_and_older_never_touches_state():
    c, r_a, r_b = _two_relay_client()
    c.pull_relay_list("login")
    assert r_a.requests and r_b.requests, "the pull REQs every read relay"
    # A answers FIRST with an OLDER list (only A). First arrival must not
    # apply anything — the window is still waiting on B.
    c._handle_event(_ev([_remote(A)], NOW - 100))
    c._handle_eose(r_a.requests[0][0], A)
    assert c._relay_pull is not None, "window waits for the other relay's EOSE"
    assert _urls(c) == {A, B}, "no first-arrival apply"
    # B answers LATE with the NEWER list: it also added C. If the older
    # first-arrival had won, B would be gone and C would never appear.
    c._handle_event(_ev([_remote(A), _remote(B), _remote(C)], NOW))
    c._handle_eose(r_b.requests[0][0], B)
    assert c._relay_pull is None, "all answering relays EOSEd -> settled"
    assert _urls(c) == {A, B, C}
    assert c._relay_ts[C] == NOW, "the NEWEST event's created_at is what stamps"


def test_v4_older_event_never_applied_even_when_it_arrives_last():
    c, r_a, r_b = _two_relay_client()
    c.relay_entries = [_local(A), _local(B)]
    c.pull_relay_list("login")
    c._handle_event(_ev([_remote(A), _remote(B)], NOW))  # newest first
    c._handle_eose(r_a.requests[0][0], A)
    c._handle_event(_ev([_remote(A)], NOW - 500))  # stale, arrives late
    c._handle_eose(r_b.requests[0][0], B)
    # The stale list lacks B; if it had been applied B would be gone.
    assert _urls(c) == {A, B}


def test_window_settles_on_the_wall_clock_cap():
    timers = _MsTimers()
    _NS["GLib"].timeout_add = timers.timeout_add
    _NS["GLib"].source_remove = timers.source_remove
    c, r_a, r_b = _two_relay_client()
    c.pull_relay_list("login")
    assert timers.armed, "the window arms a bounded collect timer"
    assert timers.armed[-1][1] == 5000, "spec §4: 5 s window"
    c._handle_event(_ev10002([_remote(A), _remote(B)], NOW))
    timers.fire()  # B never echoes EOSE — the cap must settle anyway
    assert c._relay_pull is None
    assert c._autosync_pending is False
    assert _urls(c) == {A, B}


def test_no_answer_is_a_noop_not_a_wipe():
    c, r_a, r_b = _two_relay_client()
    before = [dict(e) for e in c.relay_entries]
    c.pull_relay_list("login")
    # Both relays EOSE with zero own-10002 events: absence is NOT drift.
    c._handle_eose(r_a.requests[0][0], A)
    c._handle_eose(r_b.requests[0][0], B)
    assert c._relay_pull is None
    assert [dict(e) for e in c.relay_entries] == before
    assert c.scheduled == [], "an empty answer set must not re-publish"


def test_repeat_triggers_coalesce_into_one_window():
    c, r_a, r_b = _two_relay_client()
    assert c.pull_relay_list("login") is True
    assert c.pull_relay_list("tick") is False, "a window is already in flight"
    assert len(r_a.requests) == 1
    assert len(r_b.requests) == 1


# ---------------------------------------------------------------------------
# D2 — an own-10002 on a live sub is not a sync signal
# ---------------------------------------------------------------------------


def test_own_10002_on_a_live_sub_is_dropped():
    c, _, _ = _two_relay_client()
    before = [dict(e) for e in c.relay_entries]
    # No window open: a random own-10002 (older than local state) arrives on
    # a feed subscription. Pre-R3 this additively merged (D2).
    c._handle_event(_ev10002([_remote("wss://stale.example")], NOW - 999))
    assert [dict(e) for e in c.relay_entries] == before
    assert c.scheduled == [], "dropped event must not schedule a re-publish"


def test_peer_10002_storage_is_untouched():
    # Outbox routing still needs OTHER people's relay lists — R3 only
    # changes OWN-event ingest.
    c, _, _ = _two_relay_client()
    ev = _ev10002([_remote(B)], NOW)
    ev["pubkey"] = "cd" * 32
    stored = []
    c._store_peer_relay_list = lambda *a, **k: stored.append(a)
    c._handle_event(ev)
    assert stored, "peer kind-10002 must still be stored for outbox routing"


# ---------------------------------------------------------------------------
# the manual Import-from-profile button keeps replace semantics
# ---------------------------------------------------------------------------


def test_import_button_still_replaces():
    c, r_a, r_b = _two_relay_client()
    c.fetch_user_relays(replace=True)
    assert c._import_replace is True
    assert c._relay_pull is None, "the manual pull is not the reconcile window"
    assert r_a.requests and r_b.requests
    # The answer replaces the account set (replace_from_profile semantics).
    c._handle_event(_ev10002([_remote("wss://imported.example")], NOW))
    assert _urls(c) == {"wss://imported.example"}


def test_automatic_fetch_delegates_to_the_window():
    c, r_a, r_b = _two_relay_client()
    c.fetch_user_relays()  # replace=False = automatic path
    assert c._import_replace is False
    assert c._relay_pull is not None


def test_account_switch_drops_an_open_window():
    c, r_a, r_b = _two_relay_client()
    c.pull_relay_list("login")
    assert c._relay_pull is not None
    c.stop_relay_autosync()
    assert c._relay_pull is None
    assert c._autosync_pending is False
