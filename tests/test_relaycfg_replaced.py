"""GNOSTR-RELAYCFG-R1 — the 'replaced' rejection bucket + dead-bytes policy.

Spec: docs/specs/relay-config-ordering-truth-v1.md §4 (replaced-policy) and
§7 R1. Vector V2 (§6): an outbox row for kind 10002, a relay answers
`OK <id> false: "replaced: have newer event"` -> classify_rejection returns
'replaced', the row is DROPPED (never re-fired, never auto re-signed —
Bunker-hostile), exactly one drift reconcile is scheduled (same REQ path as
the autosync tick), and a second identical OK is a no-op (row gone).

Harness: reuses the ast-bound LegibleFakeClient from test_legible_failures
(same tier-1 pattern), with relays that record request_once so the drift
reconcile is observable.
"""

import pytest

import gnostr  # noqa: F401  (the ast-bound client methods close over it)
from gnostr import failure_copy as fc

from test_legible_failures import (  # noqa: E402
    RELAY_A,
    RELAY_B,
    FakeRelay,
    LegibleFakeClient,
    _CLIENT_CONSTS,
    _event,
    _results,
)


class DriftFakeRelay(FakeRelay):
    """FakeRelay + request_once recording (the drift-check seam)."""

    def __init__(self, url, **kw):
        super().__init__(url, **kw)
        self.drift_reqs = []

    def request_once(self, sub_id, filt):
        self.drift_reqs.append((sub_id, filt))


@pytest.fixture
def client():
    c = LegibleFakeClient()
    c.active_relays = {u: DriftFakeRelay(u) for u in c.relay_urls}
    c._autosync_pending = False
    return c


def _drift_req_count(c):
    return sum(len(r.drift_reqs) for r in c.active_relays.values())


# ---------------------------------------------------------------------------
# Copy engine: the 'replaced' bucket is a policy class of its own
# ---------------------------------------------------------------------------


def test_classify_replaced_strings():
    # strfry RelayWriter.cpp (confirmed at source): the exact blade17 string.
    assert fc.classify_rejection("replaced: have newer event") == "replaced"
    # khatru policies/events.go: stale-bytes rejection policy.
    assert fc.classify_rejection("event too old") == "replaced"
    # regressions: neighbouring buckets must not absorb (or be absorbed by)
    # the new one.
    assert fc.classify_rejection("duplicate: have this event") == "duplicate"
    assert fc.classify_rejection("rate-limited: slow down there chief") == "rate_limit"
    assert fc.classify_rejection("blocked: policy") == "blocked"
    # strfry's deletion receipt stays generic (not part of R1's scope).
    assert fc.classify_rejection("deleted: user requested deletion") == "generic"


def test_replaced_copy_is_plain():
    headline, body, _ = fc.failure_copy("Post", "replaced: have newer event")
    assert headline == fc.HEADLINE_ALREADY
    assert fc.is_plain_sentence(body)
    assert body == fc.BODY_REPLACED


def test_replaced_excluded_from_auto_retry_policy():
    # Spec §7 R1: AUTO_RETRY_POLICY_BUCKETS excludes 'replaced' — the dead-
    # bytes policy is drop+reconcile, not park-until-manual-retry.
    assert "replaced" not in _CLIENT_CONSTS["AUTO_RETRY_POLICY_BUCKETS"]
    assert _CLIENT_CONSTS["REPLACED_RECONCILE_KINDS"] == (10002, 10050)


# ---------------------------------------------------------------------------
# V2: replaced rejection on a replaceable kind -> drop row + one reconcile
# ---------------------------------------------------------------------------


def test_v2_replaced_drops_row_and_schedules_one_reconcile(client):
    ev = _event("c" * 64)
    ev["kind"] = 10002
    # The resurrection shape: a row exists (earlier failure queued it) and a
    # publish of those bytes is in flight when the relay answers replaced.
    client.db.save_outbox(ev, "Relay list", "no relay acknowledged within 30s")
    client._track_publish(ev, "Relay list", sent_urls=[RELAY_A, RELAY_B])

    client._handle_ok(ev["id"], False, "replaced: have newer event", RELAY_A)

    # Row dropped; attempts never bumped toward give-up.
    assert client.db.rows == {}
    assert client.db.deleted == [ev["id"]]
    # Exactly one drift reconcile: one own-10002 REQ per active relay, the
    # same filter the autosync tick sends.
    assert _drift_req_count(client) == len(client.active_relays)
    for relay in client.active_relays.values():
        assert relay.drift_reqs[0][1] == {
            "kinds": [10002],
            "authors": [client.my_pubkey],
            "limit": 1,
        }
    # Dead bytes never re-fired: no relay received the EVENT again (no retry
    # round), and nothing failed for the user (no failure card).
    assert all(not r.published for r in client.active_relays.values())
    assert ev["id"] not in client.pending_publishes
    assert _results(client) == []

    # Second identical OK = no-op (row gone, pending gone): no second
    # reconcile, no second delete, no result.
    client._handle_ok(ev["id"], False, "replaced: have newer event", RELAY_B)
    assert _drift_req_count(client) == len(client.active_relays)
    assert client.db.deleted == [ev["id"]]
    assert _results(client) == []


def test_replaced_burst_schedules_exactly_one_reconcile(client):
    # A replaced burst across two events (10002 + 10050) coalesces into one
    # drift check: the in-flight REQ absorbs the second trigger.
    ev1 = _event("1" * 64)
    ev1["kind"] = 10002
    ev2 = _event("2" * 64)
    ev2["kind"] = 10050
    for ev in (ev1, ev2):
        client.db.save_outbox(ev, "Relay list")
        client._track_publish(ev, "Relay list", sent_urls=[RELAY_A])

    client._handle_ok(ev1["id"], False, "replaced: have newer event", RELAY_A)
    client._handle_ok(ev2["id"], False, "replaced: have newer event", RELAY_A)

    assert client.db.rows == {}
    assert _drift_req_count(client) == len(client.active_relays)


def test_dead_bytes_never_enter_outbox(client):
    # Any failure shape that reaches the queueing seam with replaced-shaped
    # bytes for a replaceable kind must not persist them — and must clear a
    # row an earlier round left behind.
    ev = _event("4" * 64)
    ev["kind"] = 10002
    client.db.save_outbox(ev, "Relay list", "no relay acknowledged within 30s")
    queued = client._queue_failed_publish(
        ev["id"], {"event": ev, "label": "Relay list"}, "replaced: have newer event"
    )
    assert queued is False
    assert client.db.rows == {}
    assert client.db.saved == [
        ("4" * 64, "Relay list", "no relay acknowledged within 30s")
    ]


def test_replaced_bucket_on_regular_post_keeps_normal_path(client):
    # The dead-bytes policy is scoped to replaceable kinds: a kind-1 post
    # rejected with a replaced-shaped message keeps the ordinary retry ->
    # queue -> failure-card flow (bytes are not dead for a regular event).
    ev = _event("5" * 64)  # kind 1
    client._track_publish(ev, "Post", sent_urls=[RELAY_A])

    client._handle_ok(ev["id"], False, "event too old", RELAY_A)
    # Retry round re-fired the same bytes to the untried candidate (normal
    # DM-3 behaviour for regular events).
    assert client.active_relays[RELAY_B].published == [ev]
    assert _drift_req_count(client) == 0

    client._handle_ok(ev["id"], False, "event too old", RELAY_B)
    # All candidates answered -> queued + one aggregated failure result.
    assert ev["id"] in client.db.rows
    assert len(_results(client)) == 1
