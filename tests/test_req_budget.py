"""req-budget-v1 tier-1 seam test (docs/specs/req-budget-v1.md §7).

The bug this spec kills: on blade17 the client opened more concurrent
subscriptions than a relay's NIP-11 max_subscriptions, so primal answered the
over-limit REQs with 'too many concurrent REQs' NOTICEs (213x in device logs)
and the UI escalated them into a 'Couldn't reach your sync servers' popup
storm. The fix is a per-connection concurrent-sub budget enforced at the single
REQ-send choke point, with class-priority admission (feed > DM > group > search
> rank) so a mandatory sub is never starved by an optional one.

These vectors drive the REAL budget engine (client.py module functions,
extracted via ast and bound to a lightweight fake relay — the house pattern
from test_relay_usage_economy.py). No network, no GObject: the budget is pure
bookkeeping over relay.active_sub_ids.

Vectors (spec §7):
- V1 budget formula: declared-2, floored at 4, undeclared -> 16.
- V2 probe replay: 21 concurrent REQs never exceed the budget -> the over-limit
  sub is queued, never sent, so the relay never gets to NOTICE (zero NOTICEs).
- V3 admission ladder: mandatory classes evict optional ones (rank before
  search, newest first); a mandatory sub with nothing evictable parks 30 s then
  drops + surfaces.
- V4 replay shaping: a 22-sub reconnect admits 18 in class-priority order,
  holds the 4 overflow rank subs, and surfaces exactly ONE throttled event.
"""

import ast
import json
import os
import time
import types

import pytest

import gnostr
from gnostr import relay_quiet


@pytest.fixture(autouse=True)
def _restore_global_sentinel():
    """The seam test swaps in a fake relay_sentinel; restore the real module
    attribute after every test so a leaked fake cannot corrupt later suites that
    run after this one in the full-suite order."""
    had = hasattr(gnostr, "relay_sentinel")
    prior = getattr(gnostr, "relay_sentinel", None)
    yield
    if had:
        gnostr.relay_sentinel = prior
    else:
        try:
            del gnostr.relay_sentinel
        except AttributeError:
            pass
    relay_quiet.QUIET.reset()


_HERE = os.path.dirname(os.path.abspath(__file__))
_CLIENT_PATH = os.path.normpath(os.path.join(_HERE, "..", "src", "gnostr", "client.py"))

# Constants mirrored from client.py (asserted against source in test_constants).
SUB_BUDGET_MARGIN = 2
SUB_BUDGET_FLOOR = 4
SUB_BUDGET_UNDECLARED = 16
CLS_FEED = 0
CLS_DM = 1
CLS_GROUP = 2
CLS_SEARCH = 3
CLS_RANK = 4
CLS_TTL = {CLS_SEARCH: 60.0, CLS_RANK: 120.0}
SUB_BUDGET_PARK_S = 30.0

_FUNCS = (
    "sub_budget",
    "budget_admit",
    "budget_sweep",
    "_budget_record_admit",
    "_budget_forget",
    "_budget_close_base",
    "_budget_evict",
    "_budget_surface",
    "_budget_drain",
    "_budget_chunk_count",
)


def _load_engine():
    """AST-extract the budget engine from client.py into one shared namespace
    (functions auto-bind each other + the constants they reference)."""
    src = open(_CLIENT_PATH, encoding="utf-8").read()
    tree = ast.parse(src)
    ns = {
        "json": json,
        "time": time,
        "gnostr": gnostr,
        # Stub the send so the drain's sends are observable and stay consistent
        # with active_sub_ids, without dragging in sentinel.plan_chunks. extra_ns
        # names are never overridden by the auto-binder.
        "relay_send_req_chunks": _stub_send,
    }
    by_name = {
        n.name: n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name in _FUNCS
    }
    consts = {
        "SUB_BUDGET_MARGIN",
        "SUB_BUDGET_FLOOR",
        "SUB_BUDGET_UNDECLARED",
        "CLS_FEED",
        "CLS_DM",
        "CLS_GROUP",
        "CLS_SEARCH",
        "CLS_RANK",
        "CLS_MANDATORY_MAX",
        "CLS_TTL",
        "SUB_BUDGET_PARK_S",
    }
    # Bind constants first, then functions to a fixed point.
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id in consts:
                    exec(
                        compile(
                            ast.Module(body=[node], type_ignores=[]),
                            _CLIENT_PATH,
                            "exec",
                        ),
                        ns,
                    )
    pending = list(_FUNCS)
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


def _stub_send(relay, sub_id, filters, snapshot=False):
    relay.sent_reqs.append(sub_id)
    relay.active_sub_ids.add(sub_id)
    return True


class _FakeSentinel:
    """cached_capability(url).limits drives sub_budget; plan_chunks is unused
    because the seam test passes n_chunks explicitly."""

    def __init__(self, max_subs=None):
        self.max_subs = max_subs

    def cached_capability(self, url):
        limits = {} if self.max_subs is None else {"max_subscriptions": self.max_subs}
        return types.SimpleNamespace(limits=limits)

    def plan_chunks(self, sub_id, filters, cap):
        return [(sub_id, {})], {}


class _FakeWS:
    def __init__(self):
        self.sent = []

    def send(self, data):
        self.sent.append(json.loads(data))


def _relay(url="wss://relay.test", connected=True, max_subs=20):
    gnostr.relay_sentinel = _FakeSentinel(max_subs)
    surfaced = []

    def on_sub_limit(u):
        # Mirror the production throttle (client._on_sub_limit): one event per
        # relay per 600 s window, so a burst of drops collapses to one toast.
        if relay_quiet.should_surface_sub_limit(u):
            surfaced.append(u)

    return (
        types.SimpleNamespace(
            url=url,
            ws=_FakeWS() if connected else None,
            is_connected=connected,
            active_sub_ids=set(),
            live_subs=set(),
            snapshot_ids=set(),
            _sub_watch={},
            on_sub_closed=lambda *a: None,
            on_sub_limit=on_sub_limit,
            sent_reqs=[],
            _surfaced=surfaced,
        ),
        surfaced,
    )


def _send(eng, relay, base, cls, n=1):
    """Drive budget_admit then, if admitted, populate active_sub_ids with the
    chunk ids the real send path would have written (base + '_NN' suffixes)."""
    verdict = eng["budget_admit"](relay, base, cls, n)
    if verdict == "admitted":
        relay.active_sub_ids.add(base)
        for i in range(1, n):
            relay.active_sub_ids.add(f"{base}_{i:02d}")
        relay.sent_reqs.append(base)
    return verdict


# ---------------------------------------------------------------------------


def test_constants_match_source():
    """The mirrored constants must equal the ones in client.py (no drift)."""
    eng = _load_engine()
    assert eng["SUB_BUDGET_MARGIN"] == SUB_BUDGET_MARGIN
    assert eng["SUB_BUDGET_FLOOR"] == SUB_BUDGET_FLOOR
    assert eng["SUB_BUDGET_UNDECLARED"] == SUB_BUDGET_UNDECLARED
    assert eng["CLS_MANDATORY_MAX"] == 2
    assert eng["CLS_TTL"] == CLS_TTL
    assert eng["SUB_BUDGET_PARK_S"] == SUB_BUDGET_PARK_S


def test_v1_budget_formula():
    eng = _load_engine()
    relay_quiet.QUIET.reset()
    # declared 20 -> 18 (primal).
    gnostr.relay_sentinel = _FakeSentinel(20)
    assert eng["sub_budget"]("wss://r") == 18
    # declared 6 -> 4 (floor).
    gnostr.relay_sentinel = _FakeSentinel(6)
    assert eng["sub_budget"]("wss://r") == 4
    # declared 3 -> 4 (floor, never starve mandatory).
    gnostr.relay_sentinel = _FakeSentinel(3)
    assert eng["sub_budget"]("wss://r") == 4
    # undeclared -> 16.
    gnostr.relay_sentinel = _FakeSentinel(None)
    assert eng["sub_budget"]("wss://r") == SUB_BUDGET_UNDECLARED


def _held(relay):
    """Subs held back by the budget (queued optional OR parked mandatory) —
    i.e. admitted-but-not-sent. The spec's 'queued' covers both transports."""
    return len(getattr(relay, "_budget_queue", [])) + len(
        getattr(relay, "_budget_parked", {})
    )


def test_v2_probe_replay_zero_notices():
    """21 concurrent REQs on a connection whose budget is 20: exactly 20 are
    sent, the 21th is held back (never written), so the relay never sees an
    over-limit REQ and never emits a NOTICE. This is the blade17 storm, killed
    at the source: we self-limit below the wall instead of eating rejections."""
    eng = _load_engine()
    relay_quiet.QUIET.reset()
    # declared 22 -> budget 20 so the vector reads '20 sent, 1 held'.
    relay, surfaced = _relay(max_subs=22)
    assert eng["sub_budget"](relay.url) == 20
    admitted = 0
    for i in range(21):
        if _send(eng, relay, f"feed{i}", CLS_FEED) == "admitted":
            admitted += 1
    assert admitted == 20
    assert len(relay.active_sub_ids) == 20
    # The 21th is held back, not sent (mandatory overflow parks).
    assert _held(relay) == 1
    # Zero NOTICEs: we never wrote the 21th REQ, so nothing to reject.
    assert surfaced == []


def test_v2_primal_realistic_budget():
    """primal declared 20 -> budget 18: 21 feed REQs -> 18 sent, 3 held."""
    eng = _load_engine()
    relay_quiet.QUIET.reset()
    relay, surfaced = _relay(max_subs=20)
    admitted = sum(
        _send(eng, relay, f"f{i}", CLS_FEED) == "admitted" for i in range(21)
    )
    assert admitted == 18
    assert _held(relay) == 3
    assert surfaced == []


def test_v3_admission_ladder():
    eng = _load_engine()
    relay_quiet.QUIET.reset()
    relay, surfaced = _relay(max_subs=20)  # budget 18
    assert _send(eng, relay, "feed", CLS_FEED) == "admitted"
    assert len(relay.active_sub_ids) == 1
    assert _send(eng, relay, "dm", CLS_DM) == "admitted"
    assert len(relay.active_sub_ids) == 2
    assert _send(eng, relay, "group", CLS_GROUP, 4) == "admitted"
    assert len(relay.active_sub_ids) == 6
    assert _send(eng, relay, "search", CLS_SEARCH, 10) == "admitted"
    assert len(relay.active_sub_ids) == 16
    assert _send(eng, relay, "rank", CLS_RANK, 2) == "admitted"
    assert len(relay.active_sub_ids) == 18
    # Full: an optional search queues (does not evict, does not send).
    assert _send(eng, relay, "search2", CLS_SEARCH) == "queued"
    assert len(relay.active_sub_ids) == 18
    assert len(getattr(relay, "_budget_queue", [])) == 1
    # A mandatory feed evicts the newest optional (rank, class 4) to get in.
    assert _send(eng, relay, "feed2", CLS_FEED) == "admitted"
    assert "rank" not in getattr(relay, "_sub_cls", {})  # rank evicted
    assert "search2" in [it["sub_id"] for it in relay._budget_queue]  # still queued
    assert len(relay.active_sub_ids) <= 18
    # Refill the slot eviction left free, then a mandatory sub must evict the
    # next optional class down (the admitted search) — the ladder is rank then
    # search, newest first.
    assert _send(eng, relay, "group2", CLS_GROUP) == "admitted"
    assert len(relay.active_sub_ids) == 18
    assert _send(eng, relay, "group3", CLS_GROUP) == "admitted"
    assert "search" not in getattr(relay, "_sub_cls", {})  # search evicted
    # No mandatory class was ever evicted.
    for m in ("feed", "dm", "group", "feed2", "group2", "group3"):
        assert m in getattr(relay, "_sub_cls", {})


def test_v3_mandatory_parks_when_nothing_evictable():
    """A fresh connection holding only mandatory subs (all class <= 2) is full;
    a new mandatory sub has nothing to evict, so it parks with a 30 s bounded
    wait and, on timeout, drops + surfaces (never sent into a known-full relay)."""
    eng = _load_engine()
    relay_quiet.QUIET.reset()
    relay, surfaced = _relay(max_subs=20)  # budget 18
    # Fill with mandatory only: feed(1)+dm(1)+group(16) = 18.
    _send(eng, relay, "feed", CLS_FEED)
    _send(eng, relay, "dm", CLS_DM)
    _send(eng, relay, "group", CLS_GROUP, 16)
    assert len(relay.active_sub_ids) == 18
    # A new mandatory sub cannot evict any mandatory class -> parked.
    assert _send(eng, relay, "feed2", CLS_FEED) == "queued"
    assert "feed2" in getattr(relay, "_budget_parked", {})
    assert len(relay.active_sub_ids) == 18  # not sent
    # Before the wait expires, a sweep keeps it parked and surfaces nothing.
    assert eng["budget_sweep"](relay, now=time.monotonic() + 10) is False
    assert surfaced == []
    # After the 30 s bounded wait it drops + surfaces exactly once.
    assert eng["budget_sweep"](relay, now=time.monotonic() + 31) is True
    assert "feed2" not in getattr(relay, "_budget_parked", {})
    assert surfaced == [relay.url]


def test_v4_replay_shaping():
    """A 22-sub reconnect (feed1 dm1 group4 search8 rank8) against budget 18:
    admission follows class priority, 18 are sent, the 4 overflow rank subs are
    held, and their eventual TTL expiry surfaces exactly ONE throttled event."""
    eng = _load_engine()
    relay_quiet.QUIET.reset()
    relay, surfaced = _relay(max_subs=20)  # budget 18
    # on_open replays live_subs in class-priority order (spec §4.2).
    plan = (
        [("feed", CLS_FEED, 1)]
        + [("dm", CLS_DM, 1)]
        + [(f"g{i}", CLS_GROUP, 1) for i in range(4)]
        + [(f"s{i}", CLS_SEARCH, 1) for i in range(8)]
        + [(f"r{i}", CLS_RANK, 1) for i in range(8)]
    )
    admitted = 0
    for base, cls, n in plan:
        if _send(eng, relay, base, cls, n) == "admitted":
            admitted += 1
    assert admitted == 18
    assert len(relay.sent_reqs) == 18
    # The 4 overflow subs are the rank class (lowest), held in the queue.
    queued = getattr(relay, "_budget_queue", [])
    assert len(queued) == 4
    assert all(it["cls"] == CLS_RANK for it in queued)
    # REQ order matches class priority: every feed/dm/group precedes search,
    # every search precedes rank.
    order = {sid: i for i, sid in enumerate(relay.sent_reqs)}
    max_mandatory = max(
        order[s] for s in ("feed", "dm") + tuple(f"g{i}" for i in range(4))
    )
    min_search = min(order[f"s{i}"] for i in range(8))
    assert max_mandatory < min_search
    # Advancing past the rank TTL expires the 4 held subs; the shared 600 s
    # per-relay throttle collapses the 4 drops into ONE surfacing event.
    assert eng["budget_sweep"](relay, now=time.monotonic() + 121) is True
    assert surfaced == [relay.url]
