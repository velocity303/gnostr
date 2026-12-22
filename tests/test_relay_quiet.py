"""relay-roles-v2 §5: error-quieting — every refusal maps to exactly ONE
visible outcome (badge / one toast / silent), never a storm.

Two tiers, both gi-free:
  1. the RelayQuiet state machine directly (clock-injected for the 10-min
     window), and
  2. the client seams it is wired into (_handle_ok / _fail_publish /
     publish fan-out / _handle_sub_closed / _routed_relays), ast-extracted
     onto a FakeClient (house pattern).

Each §5 table row gets a test: refusal text -> exactly one visible outcome
(toast count, badge state, kind-exclusion).
"""

import ast
import collections
import pathlib
import time
from unittest.mock import MagicMock

import pytest

import gnostr
from gnostr import relay_quiet
from gnostr.relay_quiet import (
    BADGE_BLOCKED,
    BADGE_PAYMENT,
    BADGE_POW,
    BADGE_SIGNIN,
    BLOCKED_SUSPEND_THRESHOLD,
    RATE_LIMIT_TOAST_WINDOW_S,
    RelayQuiet,
)

CLIENT_SRC = pathlib.Path(__file__).parent.parent / "src" / "gnostr" / "client.py"


# ---------------------------------------------------------------------------
# Tier 1: the state machine (clock-injected)
# ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _q():
    clock = FakeClock()
    return RelayQuiet(clock=clock), clock


def test_blocked_sets_badge_and_repeated_suspends_once():
    q, _ = _q()
    a1 = q.record_publish_refusal("wss://r", "blocked: policy")
    assert a1["badge"] == BADGE_BLOCKED
    assert not a1["write_suspended"]
    assert not q.write_suspended("wss://r")
    a2 = q.record_publish_refusal("wss://r", "blocked: policy")
    assert not a2["write_suspended"]
    a3 = q.record_publish_refusal("wss://r", "blocked: policy")
    assert a3["write_suspended"] and a3["suggest_remove_write"]
    assert q.write_suspended("wss://r")
    # suggestion fires exactly once per session
    a4 = q.record_publish_refusal("wss://r", "blocked: policy")
    assert a4["write_suspended"] and not a4["suggest_remove_write"]
    assert q.suggested_write_removal("wss://r")


def test_payment_and_auth_refusals_set_their_badges():
    q, _ = _q()
    assert (
        q.record_publish_refusal("wss://p", "payment required: 1000 sats")["badge"]
        == BADGE_PAYMENT
    )
    assert (
        q.record_publish_refusal("wss://a", "auth-required: please identify")["badge"]
        == BADGE_SIGNIN
    )
    assert q.badges("wss://p") == [BADGE_PAYMENT]
    assert q.badges("wss://a") == [BADGE_SIGNIN]


def test_rate_limit_toast_window_one_per_relay_per_10min():
    q, clock = _q()
    assert q.should_surface_publish_failure("wss://r", "rate-limited: slow down")
    assert not q.should_surface_publish_failure("wss://r", "rate-limited: slow down")
    # a different relay keeps its own window
    assert q.should_surface_publish_failure("wss://other", "rate-limited: slow down")
    clock.t += RATE_LIMIT_TOAST_WINDOW_S + 1
    assert q.should_surface_publish_failure("wss://r", "rate-limited: slow down")


def test_rate_window_rearms_after_a_success():
    q, _ = _q()
    assert q.should_surface_publish_failure("wss://r", "rate-limited: x")
    q.record_publish_success("wss://r")
    assert q.should_surface_publish_failure("wss://r", "rate-limited: x")


def test_duplicate_is_silent_no_badge_no_exclusion():
    q, _ = _q()
    a = q.record_publish_refusal("wss://r", "duplicate: already have")
    assert a == {
        "bucket": "duplicate",
        "badge": None,
        "write_suspended": False,
        "suggest_remove_write": False,
        "excluded_kind": None,
    }
    assert q.badges("wss://r") == []
    assert not q.write_suspended("wss://r")


def test_not_allowed_surprises_exclude_the_kind_for_the_session():
    q, _ = _q()
    a = q.record_publish_refusal("wss://r", "not allowed: kind", kind=30023)
    assert a["excluded_kind"] == 30023
    assert q.kind_excluded("wss://r", 30023)
    assert not q.kind_excluded("wss://r", 1)
    assert not q.kind_excluded("wss://other", 30023)


def test_pow_sets_badge_and_leaves_default_write_fanout():
    q, _ = _q()
    a = q.record_publish_refusal("wss://r", "pow: difficulty 25 is less than 30")
    assert a["badge"] == BADGE_POW
    assert a["write_suspended"]
    assert q.badges("wss://r") == [BADGE_POW]


def test_read_auth_failure_one_toast_and_read_skip():
    q, _ = _q()
    assert q.record_read_auth_failure("wss://r", "auth-required: identify")
    assert not q.record_read_auth_failure("wss://r", "auth-required: identify")
    assert q.read_suspended("wss://r")
    assert q.badges("wss://r") == [BADGE_SIGNIN]
    q.clear_read_skip("wss://r")
    assert not q.read_suspended("wss://r")
    # a NEW failed round may toast again after a clear (fresh AUTH attempt)
    assert q.record_read_auth_failure("wss://r", "auth-required: identify")


def test_reenable_lifts_suspensions_and_badges():
    q, _ = _q()
    for _ in range(BLOCKED_SUSPEND_THRESHOLD):
        q.record_publish_refusal("wss://r", "blocked: policy")
    assert q.write_suspended("wss://r")
    q.reenable("wss://r")
    assert not q.write_suspended("wss://r")
    assert q.badges("wss://r") == []
    assert not q.suggested_write_removal("wss://r")


def test_badges_merge_cached_nip11_flags(monkeypatch):
    class Cap:
        limits = {"payment_required": True, "min_pow_difficulty": 5}
        observed = {}
        fees_admission_msats = None

    monkeypatch.setattr(
        gnostr.relay_sentinel, "cached_capability", lambda url: Cap(), raising=True
    )
    q, _ = _q()
    # no live observations — the cached NIP-11 flags alone badge the row
    assert q.badges("wss://r") == [BADGE_PAYMENT, BADGE_POW]


def test_badge_order_is_stable():
    q, _ = _q()
    q.record_publish_refusal("wss://r", "payment required")
    q.record_publish_refusal("wss://r", "blocked: no")
    assert q.badges("wss://r") == [BADGE_BLOCKED, BADGE_PAYMENT]


def test_url_trailing_slash_normalization():
    q, _ = _q()
    q.record_publish_refusal("wss://r/", "blocked: policy")
    assert q.badges("wss://r") == [BADGE_BLOCKED]


# ---------------------------------------------------------------------------
# Tier 2: client seams (ast-extracted onto a FakeClient — house pattern)
# ---------------------------------------------------------------------------


def _extract(name):
    tree = ast.parse(CLIENT_SRC.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "NostrClient":
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef) and sub.name == name:
                    ns = {
                        "__file__": str(CLIENT_SRC),
                        "gnostr": gnostr,
                        "time": time,
                        "GLib": _SyncGLib,
                    }
                    exec(compile(ast.Module([sub], []), str(CLIENT_SRC), "exec"), ns)
                    return ns[name]
    raise AssertionError(f"{name} not found in client.py")


RELAY_A = "wss://relay-a.example"
RELAY_B = "wss://relay-b.example"


class _SyncGLib:
    """conftest's mock GLib.idle_add is a no-op Mock; the §5 seams emit
    through it, so the harness runs the callbacks inline (house pattern)."""

    @staticmethod
    def idle_add(fn, *a, **k):
        fn(*a, **k)
        return True


class FakeRelay:
    def __init__(self, url, connected=True):
        self.url = url
        self.connected = connected
        self.published = []

    def is_connected(self):
        return self.connected

    def publish(self, event):
        self.published.append(event)
        return True


class FakeClient:
    """__getattr__ auto-binds any NostrClient method from client.py."""

    def __init__(self, relays=(RELAY_A, RELAY_B)):
        self.db = MagicMock()
        self.my_pubkey = "a" * 64
        self.my_privkey = "b" * 64
        self.relay_urls = set(relays)
        self.active_relays = {u: FakeRelay(u) for u in relays}
        self.pending_publishes = {}
        self.relay_log = collections.deque(maxlen=200)
        self.emitted = []
        self._subscribe_failed_seen = set()
        self._failed_subs = {}

    def emit(self, *a):
        self.emitted.append(a)

    def __getattr__(self, name):
        try:
            fn = _extract(name)
        except AssertionError:
            raise AttributeError(name)
        bound = lambda *a, **k: fn(self, *a, **k)  # noqa: E731
        self.__dict__[name] = bound
        return bound


def _event(eid="e" * 64, kind=1):
    return {"id": eid, "pubkey": "a" * 64, "kind": kind, "content": "x", "tags": []}


def _results(client):
    return [e for e in client.emitted if e[0] == "publish-result"]


def _refusals(client):
    return [e for e in client.emitted if e[0] == "relay-refusal"]


@pytest.fixture
def client():
    return FakeClient()


@pytest.fixture
def solo():
    """One write relay: every publish settles after that single rejection."""
    return FakeClient(relays=(RELAY_A,))


def _publish_and_reject(client, eid, message, kind=1):
    """Publish and have EVERY connected relay reject — the aggregated
    settle (_fail_publish) fires exactly when all sent relays answered
    (house pattern: publish_to_relays + _track_publish, as in
    test_relay_retry_publish)."""
    ev = _event(eid, kind)
    urls = list(client.active_relays)
    client.publish_to_relays(ev, urls)
    client._track_publish(ev, "Post", sent_urls=set(urls), candidates=urls)
    for url in urls:
        client._handle_ok(ev["id"], False, message, url)
    return ev


def test_rate_limit_two_publishes_one_toast(solo):
    """§5 row 4 counting seam: <=1 toast per relay per 10 min."""
    _publish_and_reject(solo, "a" * 64, "rate-limited: slow down")
    _publish_and_reject(solo, "b" * 64, "rate-limited: slow down")
    _publish_and_reject(solo, "c" * 64, "rate-limited: slow down")
    assert len(_results(solo)) == 1
    # the posts still survive silently in the outbox path (queue ran; only
    # the visible settle was suppressed) — badge state stayed clean
    assert relay_quiet.QUIET.badges(RELAY_A) == []


def test_rate_limit_different_relays_get_their_own_toast():
    ca, cb = FakeClient(relays=(RELAY_A,)), FakeClient(relays=(RELAY_B,))
    _publish_and_reject(ca, "a" * 64, "rate-limited: x")
    _publish_and_reject(cb, "b" * 64, "rate-limited: x")
    assert len(_results(ca)) == 1
    assert len(_results(cb)) == 1


def test_duplicate_still_shows_the_calm_one_shot_card(solo):
    """legible-failures-v1 pins the 'Already posted' settle; §5 'silent'
    means no badge / no exclusion / no retry noise — asserted here."""
    _publish_and_reject(solo, "a" * 64, "duplicate: already have")
    assert len(_results(solo)) == 1
    assert relay_quiet.QUIET.badges(RELAY_A) == []
    assert not relay_quiet.QUIET.kind_excluded(RELAY_A, 1)


def test_not_allowed_excludes_kind_from_relay_for_session(client):
    _publish_and_reject(client, "a" * 64, "not allowed: kind", kind=30023)
    assert len(_results(client)) == 1
    # same kind again: fan-out skips BOTH relays (no re-ask, no toast)
    sent_before = sum(
        1 for e in client.active_relays[RELAY_A].published if e["kind"] == 30023
    )
    assert not client.publish(_event("b" * 64, 30023))
    assert len(_results(client)) == 1
    sent_after = sum(
        1 for e in client.active_relays[RELAY_A].published if e["kind"] == 30023
    )
    assert sent_after == sent_before  # only the original (rejected) send
    # a different kind still fans out
    assert client.publish(_event("c" * 64, 1))
    assert client.active_relays[RELAY_A].published[-1]["kind"] == 1


def test_repeated_blocked_suggests_once_and_drops_relay_from_fanout(solo):
    for i in range(BLOCKED_SUSPEND_THRESHOLD):
        _publish_and_reject(solo, f"{i}" * 64, "blocked: policy")
    suggests = [e for e in solo.emitted if e[0] == "relay-write-suggest"]
    assert len(suggests) == 1 and suggests[0][1] == RELAY_A
    # the relay is out of the write fan-out now
    before = len(solo.active_relays[RELAY_A].published)
    solo.publish(_event("f" * 64))
    assert len(solo.active_relays[RELAY_A].published) == before


def test_pow_rejection_excludes_relay_from_fanout(solo):
    _publish_and_reject(solo, "a" * 64, "pow: difficulty 25 is less than 30")
    before = len(solo.active_relays[RELAY_A].published)
    solo.publish(_event("b" * 64))
    assert len(solo.active_relays[RELAY_A].published) == before
    # re-enabling (granting Write) opts back in
    relay_quiet.reenable(RELAY_A)
    solo.publish(_event("c" * 64))
    assert len(solo.active_relays[RELAY_A].published) == before + 1


def test_read_auth_failure_one_toast_and_reads_skipped(client):
    client._handle_sub_closed(RELAY_A, "sub1", "auth-required: please identify")
    client._handle_sub_closed(RELAY_A, "sub2", "auth-required: please identify")
    failed = [e for e in client.emitted if e[0] == "subscribe-failed"]
    assert len(failed) == 1 and failed[0][1] == "sub1"
    # reads skip the relay for the session (no per-sub REQ storm)
    assert RELAY_A not in client._routed_relays("read")
    assert RELAY_B in client._routed_relays("read")
    # a non-auth closure on the same relay still notifies normally
    client._handle_sub_closed(RELAY_A, "sub3", "closed: policy")
    failed = [e for e in client.emitted if e[0] == "subscribe-failed"]
    assert len(failed) == 2


def test_timeout_settle_still_fires_once(solo):
    """§5 timeout row: existing backoff is the noise control — the settle
    (no relay acknowledged) fires exactly once, no per-retry noise."""
    ev = _event("a" * 64)
    solo._track_publish(ev, "Post", sent_urls={RELAY_A})
    solo._fail_publish(ev["id"], solo.pending_publishes[ev["id"]])
    assert len(_results(solo)) == 1


def test_refusal_signal_carries_bucket_and_badge(solo):
    _publish_and_reject(solo, "a" * 64, "payment required: 1000 sats")
    sig = _refusals(solo)
    assert sig == [("relay-refusal", RELAY_A, "payment", BADGE_PAYMENT)]


# ---------------------------------------------------------------------------
# FEED-BACKOFF: the rate_limit bucket also carries the backoff hint. The
# toast window above stays EXACTLY as pinned (one per relay per 10 min);
# rate_limit_backoff_s is a pure read used by client to arm the park deadline.
# ---------------------------------------------------------------------------


def test_rate_limit_backoff_parses_hint_clamps_and_defaults():
    assert (
        relay_quiet.rate_limit_backoff_s("rate-limited: quota exceeded; retry in 7s")
        == 7
    )
    assert (
        relay_quiet.rate_limit_backoff_s("rate-limited: quota exceeded; retry in 0s")
        == 1
    )
    assert relay_quiet.rate_limit_backoff_s("rate-limited: retry in 999s") == 30
    assert relay_quiet.rate_limit_backoff_s("rate-limited: slow down") == 5  # no hint
    assert relay_quiet.rate_limit_backoff_s("too many requests") == 5  # bucket row 4


def test_rate_limit_backoff_none_for_non_rate_limit_and_empty():
    assert relay_quiet.rate_limit_backoff_s("blocked: spam") is None
    assert relay_quiet.rate_limit_backoff_s("duplicate: already have") is None
    assert relay_quiet.rate_limit_backoff_s("") is None
    assert relay_quiet.rate_limit_backoff_s(None) is None
