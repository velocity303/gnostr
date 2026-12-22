"""FEED-BACKOFF tier-1 seam test.

The bug this kills: on (re)connect gnostr bursts every live-sub REQ at the
relay at once and ignores relay backoff hints. Quota relays (buzz admission:
50 WS ops per 5 s per pubkey) answer 'rate-limited: quota exceeded; retry in
Ns' CLOSED/OK frames, gnostr reconnects and bursts again — a self-sustaining
storm (user log 2026-12-21).

Two mechanisms under test (both per relay object, client.py NostrRelay):
1. BACKOFF: a 'rate-limited:' OK/CLOSED arms a per-relay deadline (retry in
   Ns, clamped [1, 30], default 5); REQs/EVENTs inside the window PARK
   (coalesced, last wins) and replay at expiry.
2. FAN-OUT: the reconnect live-sub replay releases at most REQ_FANOUT_RATE
   REQs/s per relay through a bounded smoother queue (drop-oldest past cap).

Vectors drive the REAL methods (ast-extracted from client.py, bound to a
lightweight fake relay — the house pattern from test_req_budget.py). The
clock and GLib are fakes: no sleeping, no real timers.

Vectors (task spec):
- V1 'retry in 7s' -> REQ parks, replays after fake-clock advance; a second
  REQ for the same sub_id while parked coalesces (last filters win).
- V2 'retry in 0s' -> 1 s floor (no zero-spin); 'retry in 999s' -> 30 s cap;
  no hint -> 5 s default; non-rate-limit message -> no state touched.
- V3 fan-out: 20 replay REQs -> first 8 immediate, remainder spread at
  <= 8/s; queue cap drops oldest with a single log line.
- V4 expiry clears state; relay A backoff never parks relay B.
- V5 EVENTs park by id, replay on expiry; socket down at expiry hands them
  back to publish_queue (never dropped).
"""

import ast
import json
import os
import types

import pytest

import gnostr
from gnostr import relay_quiet  # noqa: F401  (also binds gnostr.relay_quiet)

_HERE = os.path.dirname(os.path.abspath(__file__))
_CLIENT_PATH = os.path.normpath(os.path.join(_HERE, "..", "src", "gnostr", "client.py"))

_METHODS = (
    "_note_rate_limit",
    "_rate_backoff_active",
    "_park_req_during_backoff",
    "_park_event_during_backoff",
    "_rate_replay_expired",
    "_replay_enqueue",
    "_fanout_drain",
    "_enqueue",
)
_CONSTS = {"REQ_FANOUT_RATE", "REQ_FANOUT_QUEUE_CAP", "REQ_DEDUP_WINDOW"}


def _load_engine():
    """AST-extract the FEED-BACKOFF methods + the constants/names they
    reference from client.py into one shared namespace (auto-bind to a fixed
    point, cf. test_req_budget._load_engine). Methods are collected across
    ALL ClassDefs — client.py defines several classes."""
    src = open(_CLIENT_PATH, encoding="utf-8").read()
    tree = ast.parse(src)
    ns = {"json": json, "gnostr": gnostr}
    by_name = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            by_name.setdefault(node.name, node)
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef):
                    by_name.setdefault(sub.name, sub)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id in _CONSTS:
                    exec(
                        compile(
                            ast.Module(body=[node], type_ignores=[]),
                            _CLIENT_PATH,
                            "exec",
                        ),
                        ns,
                    )
    pending = list(_METHODS)
    while pending:
        name = pending.pop()
        if name in ns or name not in by_name:
            continue
        fn = by_name[name]
        exec(compile(ast.Module(body=[fn], type_ignores=[]), _CLIENT_PATH, "exec"), ns)
        pending += [
            n.id
            for n in ast.walk(fn)
            if isinstance(n, ast.Name) and n.id in by_name and n.id not in ns
        ]
    return ns


class FakeClock:
    """Injectable monotonic clock (the extracted methods read time.monotonic
    from their exec namespace — we hand them this as 'time')."""

    def __init__(self, t=1000.0):
        self.t = t

    def monotonic(self):
        return self.t

    def advance(self, dt):
        self.t += dt


class FakeGLib:
    """Records armed timeouts; tests fire them explicitly."""

    def __init__(self):
        self.pending = {}  # id -> (ms, callback)
        self.removed = []
        self._next = 1

    def timeout_add(self, ms, cb):
        sid = self._next
        self._next += 1
        self.pending[sid] = (ms, cb)
        return sid

    def source_remove(self, sid):
        self.removed.append(sid)
        self.pending.pop(sid, None)

    def fire(self, sid):
        _ms, cb = self.pending.pop(sid)
        return cb()

    def fire_last(self):
        sid = max(self.pending)
        return self.fire(sid)


class FakeWS:
    def __init__(self):
        self.sent = []

    def send(self, data):
        self.sent.append(json.loads(data))


def _relay(engine, clock, glib, url="wss://relay.test", connected=True):
    """Fake relay object carrying every attribute the extracted methods
    touch, with the engine methods bound (house pattern: fn.__get__)."""
    relay = types.SimpleNamespace(
        url=url,
        ws=FakeWS() if connected else None,
        is_connected=connected,
        live_subs={},
        snapshot_ids=set(),
        publish_queue=[],
        # _enqueue surface
        queued_sub_ids=set(),
        _recent_reqs={},
        request_queue=[],
        _idle_closed=False,
        # FEED-BACKOFF state (mirrors NostrRelay.__init__)
        _rate_backoff_until=0.0,
        _rate_pending_reqs={},
        _rate_pending_events={},
        _rate_replay_source=None,
        _fanout_queue=[],
        _fanout_window=0.0,
        _fanout_sent=0,
        _fanout_source=None,
        _fanout_dropped=False,
    )
    relay.process_queue = lambda: None
    relay.wake = lambda: None
    for name in _METHODS:
        setattr(relay, name, engine[name].__get__(relay))
    # The engine's 'time'/'GLib' are per-test fakes: rebind the methods'
    # globals so every extracted body sees the same clock/timer.
    engine["time"] = clock
    engine["GLib"] = glib
    return relay


@pytest.fixture()
def engine():
    return _load_engine()


# ---------------------------------------------------------------------------
# V1 — backoff park, coalesce, replay at expiry
# ---------------------------------------------------------------------------


def test_v1_rate_limit_arms_deadline_and_req_parks_then_replays(engine):
    clock, glib = FakeClock(), FakeGLib()
    r = _relay(engine, clock, glib)
    assert r._note_rate_limit("rate-limited: quota exceeded; retry in 7s") == 7
    assert r._rate_backoff_active() is True
    assert len(glib.pending) == 1  # one replay timer armed
    # A REQ inside the window parks (request_queue stays empty).
    r._enqueue("sub_a", [{"kinds": [1]}])
    assert r.request_queue == []
    assert r._rate_pending_reqs == {"sub_a": [{"kinds": [1]}]}
    # A second REQ for the same sub_id coalesces (last filters win).
    r._enqueue("sub_a", [{"kinds": [1], "limit": 5}])
    assert list(r._rate_pending_reqs) == ["sub_a"]
    assert r._rate_pending_reqs["sub_a"] == [{"kinds": [1], "limit": 5}]
    # Still parked before the deadline...
    clock.advance(6.9)
    assert r._rate_backoff_active() is True
    # ...and sent when the deadline timer fires past it.
    clock.advance(0.2)
    assert r._rate_replay_expired() is False
    assert r.request_queue == [("sub_a", [{"kinds": [1], "limit": 5}])]
    assert r._rate_pending_reqs == {}
    assert r._rate_backoff_until == 0.0
    assert r._rate_backoff_active() is False
    # The live sub rejoins replay state so a later flap still replays it.
    assert "sub_a" in r.live_subs


def test_v1_snapshot_park_does_not_join_live_subs(engine):
    clock, glib = FakeClock(), FakeGLib()
    r = _relay(engine, clock, glib)
    r._note_rate_limit("rate-limited: quota exceeded; retry in 2s")
    r.snapshot_ids.add("snap1")
    r._enqueue("snap1", [{"ids": ["x"]}])
    clock.advance(2.1)
    r._rate_replay_expired()
    assert r.request_queue == [("snap1", [{"ids": ["x"]}])]
    assert "snap1" not in r.live_subs  # snapshots auto-closed at EOSE


def test_v1_rearm_replaces_deadline(engine):
    clock, glib = FakeClock(), FakeGLib()
    r = _relay(engine, clock, glib)
    r._note_rate_limit("rate-limited: quota exceeded; retry in 7s")
    first_timer = max(glib.pending)
    clock.advance(3.0)
    # A second refusal re-arms: old timer removed, new (longer) one armed.
    r._note_rate_limit("rate-limited: quota exceeded; retry in 10s")
    assert first_timer in glib.removed
    assert len(glib.pending) == 1
    clock.advance(7.5)  # past the FIRST deadline, inside the new one
    assert r._rate_backoff_active() is True


# ---------------------------------------------------------------------------
# V2 — clamp + default + non-rate-limit passthrough
# ---------------------------------------------------------------------------


def test_v2_floor_zero_becomes_one_second(engine):
    clock, glib = FakeClock(), FakeGLib()
    r = _relay(engine, clock, glib)
    assert r._note_rate_limit("rate-limited: quota exceeded; retry in 0s") == 1
    assert len(glib.pending) == 1
    assert glib.pending[max(glib.pending)][0] == 1000  # ms


def test_v2_cap_and_default(engine):
    clock, glib = FakeClock(), FakeGLib()
    r = _relay(engine, clock, glib)
    assert r._note_rate_limit("rate-limited: retry in 999s") == 30
    assert r._note_rate_limit("rate-limited: slow down") == 5  # no hint
    assert r._note_rate_limit("too many requests") == 5  # bucket row 4
    # Non-rate-limit messages never touch the deadline.
    before = r._rate_backoff_until
    assert r._note_rate_limit("blocked: spam") is None
    assert r._rate_backoff_until == before
    assert r._note_rate_limit("") is None
    assert r._note_rate_limit(None) is None


def test_v2_expired_deadline_reads_inactive_and_clears(engine):
    clock, glib = FakeClock(), FakeGLib()
    r = _relay(engine, clock, glib)
    r._note_rate_limit("rate-limited: quota exceeded; retry in 3s")
    clock.advance(3.1)
    assert r._rate_backoff_active() is False  # self-clearing read
    assert r._rate_backoff_until == 0.0
    # A REQ after expiry flows (no park).
    r._enqueue("sub_b", [{}])
    assert r.request_queue == [("sub_b", [{}])]


# ---------------------------------------------------------------------------
# V3 — reconnect fan-out smoother
# ---------------------------------------------------------------------------


def test_v3_twenty_subs_first_burst_is_eight_then_drains_at_rate(engine):
    from gnostr.client import REQ_FANOUT_RATE  # conftest mocks gi; import ok

    clock, glib = FakeClock(), FakeGLib()
    r = _relay(engine, clock, glib)
    for i in range(20):
        r._replay_enqueue(f"sub_{i:02d}", [{}])
    # First window: exactly the rate cap leaves immediately.
    assert len(r.request_queue) == REQ_FANOUT_RATE == 8
    assert len(r._fanout_queue) == 12
    assert len(glib.pending) == 1  # one drain timer
    # Inside the first second nothing more may leave.
    t0 = clock.t  # the smoother window opened at the burst
    for _ in range(4):
        clock.advance(0.125)
        r._fanout_drain()
    assert len(r.request_queue) == 8
    # Past the 1 s window the drain releases again, at most 8 per second.
    released_at = {}
    for step in range(1, 25):
        clock.advance(0.125)
        r._fanout_drain()
        released_at[round(clock.t - t0, 3)] = len(r.request_queue)
    # Window 2 [1.0, 2.0) releases exactly 8 more (one per 125 ms drain):
    # 16 total by t=1.875, never more than 8 inside any 1 s window.
    assert released_at[1.875] == 16
    assert len(r.request_queue) == 20
    # The last 3 ride window 3: all 20 out by t=2.375.
    assert min(k for k, v in released_at.items() if v == 20) <= 2.375
    assert r._fanout_queue == []


def test_v3_queue_cap_drops_oldest_logs_once(engine, capsys):
    from gnostr.client import REQ_FANOUT_QUEUE_CAP, REQ_FANOUT_RATE

    clock, glib = FakeClock(), FakeGLib()
    r = _relay(engine, clock, glib)
    for i in range(REQ_FANOUT_QUEUE_CAP + 10):
        r._replay_enqueue(f"sub_{i:04d}", [{}])
    assert len(r._fanout_queue) == REQ_FANOUT_QUEUE_CAP
    # The 8 immediate ones are sub_0000..0007; the queue took the remaining
    # 258, so the overflow dropped the 2 oldest queued (sub_0008, sub_0009).
    overflow = REQ_FANOUT_QUEUE_CAP + 10 - REQ_FANOUT_RATE - REQ_FANOUT_QUEUE_CAP
    assert r._fanout_queue[0][0] == f"sub_{REQ_FANOUT_RATE + overflow:04d}"
    out = capsys.readouterr().out
    assert out.count("dropping oldest") == 1  # single log line per overflow


def test_v3_publishes_never_ride_the_fanout_queue(engine):
    # publish() during backoff parks (V5); the smoother queue stays empty —
    # publishes are never delayed by the fan-out queue itself.
    clock, glib = FakeClock(), FakeGLib()
    r = _relay(engine, clock, glib)
    assert r._fanout_queue == []
    r._replay_enqueue("sub_x", [{}])
    assert r._fanout_queue == []  # under the rate cap: straight to _enqueue
    assert r.request_queue == [("sub_x", [{}])]


# ---------------------------------------------------------------------------
# V4 — no cross-relay leak
# ---------------------------------------------------------------------------


def test_v4_relay_a_backoff_does_not_park_relay_b(engine):
    clock, glib = FakeClock(), FakeGLib()
    a = _relay(engine, clock, glib, url="wss://a.test")
    b = _relay(engine, clock, glib, url="wss://b.test")
    a._note_rate_limit("rate-limited: quota exceeded; retry in 7s")
    b._enqueue("sub_b", [{}])
    assert b.request_queue == [("sub_b", [{}])]  # B flows
    assert b._rate_pending_reqs == {}
    assert b._rate_backoff_active() is False
    # A's expiry touches only A.
    clock.advance(7.1)
    a._rate_replay_expired()
    assert b.request_queue == [("sub_b", [{}])]


# ---------------------------------------------------------------------------
# V5 — EVENT parking
# ---------------------------------------------------------------------------


def test_v5_events_park_coalesce_and_replay(engine):
    clock, glib = FakeClock(), FakeGLib()
    r = _relay(engine, clock, glib)
    r._note_rate_limit("rate-limited: quota exceeded; retry in 2s")
    ev1 = {"id": "a" * 64, "kind": 1, "content": "one"}
    ev2 = {"id": "a" * 64, "kind": 1, "content": "two"}  # same id: coalesce
    ev3 = {"id": "b" * 64, "kind": 7, "content": "+"}
    assert r._park_event_during_backoff(ev1) is True
    assert r._park_event_during_backoff(ev2) is True
    assert r._park_event_during_backoff(ev3) is True
    assert list(r._rate_pending_events) == ["a" * 64, "b" * 64]
    assert r._rate_pending_events["a" * 64]["content"] == "two"
    # An unsigned/id-less event cannot be tracked: not parked.
    assert r._park_event_during_backoff({"kind": 1}) is False
    clock.advance(2.1)
    r._rate_replay_expired()
    assert [f[1]["id"] for f in r.ws.sent] == ["a" * 64, "b" * 64]
    assert r._rate_pending_events == {}


def test_v5_events_down_at_expiry_requeue_for_next_open(engine):
    clock, glib = FakeClock(), FakeGLib()
    r = _relay(engine, clock, glib, connected=False)
    r._note_rate_limit("rate-limited: quota exceeded; retry in 2s")
    ev = {"id": "c" * 64, "kind": 1, "content": "x"}
    assert r._park_event_during_backoff(ev) is True
    armed_before = len(glib.pending)  # the backoff replay timer itself
    clock.advance(2.1)
    r._rate_replay_expired()  # socket still down
    # Never dropped: handed to publish_queue (the on_open flush sends them).
    assert r.publish_queue == [ev]
    assert r._rate_pending_events == {}
    # No timer spin: expiry did not re-arm anything new.
    assert len(glib.pending) <= armed_before


def test_v5_parked_req_while_down_queues_not_spins(engine):
    clock, glib = FakeClock(), FakeGLib()
    r = _relay(engine, clock, glib, connected=False)
    r._note_rate_limit("rate-limited: quota exceeded; retry in 2s")
    r._enqueue("sub_d", [{}])
    armed_before = len(glib.pending)
    clock.advance(2.1)
    r._rate_replay_expired()
    # _enqueue while down keeps the REQ queued (drains on on_open) and no
    # extra timer was armed against the closed socket.
    assert r.request_queue == [("sub_d", [{}])]
    assert len(glib.pending) <= armed_before


# ---------------------------------------------------------------------------
# Source pins: the seams are wired at the real call sites
# ---------------------------------------------------------------------------


def test_seams_wired_in_source():
    src = open(_CLIENT_PATH, encoding="utf-8").read()
    # OK rejection + CLOSED reason both feed the deadline.
    assert src.count("_note_rate_limit") >= 3  # def + OK site + CLOSED site
    # The on_open replay routes through the smoother.
    assert "_replay_enqueue" in src
    # publish + _flush_publish_queue honor the backoff park.
    assert src.count("_park_event_during_backoff") >= 3  # def + 2 call sites
    # The reconnect replay uses the guarded smoother seam (getattr guard).
    assert 'getattr(self, "_replay_enqueue", self._enqueue)' in src
