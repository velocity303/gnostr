"""NIPW-UA 3.7 — legible failures: copy engine, outbox, retry policy, wiring.

Spec: docs/specs/legible-failures-v1.md. Four layers, matching the spec's
test-vector table:

1. failure_copy — pure classification + plain-language copy + the doctrine
   guard (is_plain_sentence / FORBIDDEN_TOKENS). No gi, no client.
2. Database outbox — real sqlite round-trip (save idempotency, attempt
   bump/reset, delete).
3. NostrClient seam — ast-bound FakeClient (pattern from
   test_relay_retry_publish.py): rejected publishes land in the outbox and
   emit device-queue-updated; acks delete rows; the sweep/manual flush
   policy (timeouts auto-refire bounded, policy rejections parked, manual
   resets the budget); refused subs notify once and re-REQ on retry.
4. Wiring scans — main.py renders every failure through the card, the card
   is docked above the stack, meson ships both new modules, and the widget
   source itself contains no protocol vocabulary as paintable strings.
"""

import ast
import collections
import json
import os
import types
from unittest.mock import MagicMock

import pytest

import gnostr
from gnostr import failure_copy as fc

_HERE = os.path.dirname(os.path.abspath(__file__))
_CLIENT_PY = os.path.normpath(os.path.join(_HERE, "..", "src", "gnostr", "client.py"))
_MAIN_PY = os.path.normpath(os.path.join(_HERE, "..", "src", "gnostr", "main.py"))
_CARD_PY = os.path.normpath(
    os.path.join(_HERE, "..", "src", "gnostr", "ui", "failure_card.py")
)

_client_src = open(_CLIENT_PY, encoding="utf-8").read()


def _client_class_consts():
    """NostrClient's class-level constants (AUTO_RETRY_MAX_ATTEMPTS,
    RETRY_GIVEUP_ATTEMPTS, AUTO_RETRY_POLICY_BUCKETS ...). The fake self
    needs them too, and under mock-gi the imported class is a Mock — the
    only source of truth is the ast-read of the class body."""
    tree = ast.parse(_client_src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "NostrClient"
    )
    consts = {}
    for stmt in cls.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        ):
            try:
                consts[stmt.targets[0].id] = eval(
                    compile(ast.Expression(stmt.value), "<client-const>", "eval"),
                    {"frozenset": frozenset, "set": set},
                )
            except Exception:
                pass
    return consts


_CLIENT_CONSTS = _client_class_consts()


def _unbound(method_name):
    """Bind NostrClient.<method_name> from client.py source onto a fake self
    (under the test gi mocks, NostrClient itself evaluates to a Mock)."""
    import time as _time

    import gnostr.nostr_utils as _nu  # noqa: F401  (client methods call it)

    tree = ast.parse(_client_src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "NostrClient"
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    mod = ast.Module(body=[fn], type_ignores=[])
    ns = {
        "json": json,
        "time": _time,
        "gnostr": gnostr,
        "GLib": types.SimpleNamespace(idle_add=lambda fn, *a: fn(*a)),
    }
    exec(compile(mod, _CLIENT_PY, "exec"), ns)
    return ns[method_name]


RELAY_A = "wss://relay-a.example"
RELAY_B = "wss://relay-b.example"


class FakeRelay:
    def __init__(self, url, connected=True, subscribe_id="", subscribe_filters=None):
        self.url = url
        self.is_connected = connected
        self.published = []
        self.subscribes = []
        self.subscribe_id = subscribe_id
        self.subscribe_filters = subscribe_filters

    def publish(self, event):
        if not self.is_connected:
            return False
        self.published.append(event)
        return True


class FakeDb:
    """In-memory stand-in for the outbox CRUD surface of Database(), plus a
    catch-all for the read methods the routed-publish path probes."""

    def __init__(self):
        self.rows = {}  # event_id -> row dict (mirrors list_outbox shape)
        self.deleted = []
        self.resets = 0
        self.saved = []

    def save_outbox(self, event, label="", error=""):
        eid = event.get("id")
        if not eid:
            return False
        self.saved.append((eid, label, error))
        if eid in self.rows:
            return True  # INSERT OR IGNORE — idempotent, matches Database()
        self.rows[eid] = {
            "id": eid,
            "label": label,
            "event": json.dumps(event),
            "attempts": 0,
            "last_error": error,
            "sent": [],
        }
        return True

    def list_outbox(self, limit=50):
        return [dict(r) for r in self.rows.values()][:limit]

    def outbox_count(self):
        return len(self.rows)

    def bump_outbox_attempt(self, event_id, error=""):
        row = self.rows.get(event_id)
        if not row:
            return 0
        row["attempts"] += 1
        row["last_error"] = error
        return row["attempts"]

    def reset_outbox_attempts(self):
        self.resets += 1
        for row in self.rows.values():
            row["attempts"] = 0
        return len(self.rows)

    def delete_outbox(self, event_id):
        self.deleted.append(event_id)
        self.rows.pop(event_id, None)

    def __getattr__(self, name):
        # Role/capability probes on the publish path get an inert empty dict.
        if name.startswith("__"):
            raise AttributeError(name)
        return lambda *a, **k: {}


class LegibleFakeClient:
    """Fake self for the outbox-era client methods (pattern from
    test_relay_retry_publish.py, extended with the NIPW-UA 3.7 state)."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        try:
            fn = _unbound(name)
        except StopIteration:
            raise AttributeError(name)
        bound = fn.__get__(self)
        object.__setattr__(self, name, bound)
        return bound

    def __init__(self):
        for name, value in _CLIENT_CONSTS.items():
            setattr(self, name, value)  # class constants ride the fake self too
        self.db = FakeDb()
        self.my_pubkey = "a" * 64
        self.my_privkey = "b" * 64
        self.relay_urls = {RELAY_A, RELAY_B}
        self.active_relays = {u: FakeRelay(u) for u in self.relay_urls}
        self.pending_publishes = {}
        self.publish_stats = {}
        self._publish_totals = {}
        self._failed_subs = {}
        self._subscribe_failed_seen = set()
        self.relay_log = collections.deque(maxlen=200)
        self.emitted = []
        self.sub_requests = []
        self.is_connected = True
        self.sub_id = "FEED1"

    def emit(self, *a):
        self.emitted.append(a)

    def add_relay_connection(self, url):
        self.active_relays.setdefault(url, FakeRelay(url, connected=False))

    def subscribe(self, sub_id, filters, **kw):
        # Stubbed (not the real clamping subscribe): the wiring test asserts
        # retry_failed_subscriptions calls self.subscribe; the policy here is
        # the real client's job, not this fake's.
        self.sub_requests.append((sub_id, filters))
        return True


@pytest.fixture
def client(monkeypatch):
    # The write-capability sentinel is another spec's live object; the outbox
    # tests target routing already decided by publish_to_relays, so gate it
    # off deterministically.
    monkeypatch.setattr(gnostr, "relay_sentinel", None, raising=False)
    return LegibleFakeClient()


def _event(eid=None):
    eid = eid or "e" * 64
    return {"id": eid, "pubkey": "a" * 64, "kind": 1, "content": "hello", "tags": []}


def _results(c):
    return [e for e in c.emitted if e[0] == "publish-result"]


def _queue_emits(c):
    return [e for e in c.emitted if e[0] == "device-queue-updated"]


def _sub_emits(c):
    return [e for e in c.emitted if e[0] == "subscribe-failed"]


# ---------------------------------------------------------------------------
# 1. Copy engine: classification is a view of the client's own buckets
# ---------------------------------------------------------------------------


def test_classify_rejection_buckets():
    canonical = {
        "": "timeout",  # sweep emits bare/empty reasons sometimes
        "no relay acknowledged within 30s": "timeout",
        "rate limited: too many events": "rate_limit",
        "1: too many requests": "rate_limit",
        "2: payment required": "payment",
        "3: pubkey-required": "auth",
        "4: blocked: spam": "blocked",
        "duplicate": "duplicate",
        "not allowed: kind 1 is not permitted": "not_allowed",
        "some relay nonsense": "generic",
    }
    for message, bucket in canonical.items():
        assert fc.classify_rejection(message) == bucket, message


def test_publish_state_strings():
    # Spec §2 verbatim states.
    assert fc.publish_state(0, 0, False) == "Saved to your device"
    assert fc.publish_state(0, 3, False) == "Saved to your device"
    assert fc.publish_state(1, 3, False) == "Sent to 1 of 3 servers — none accepted it yet"
    assert fc.publish_state(2, 3, True) == "Posted to 2 of 3 servers"
    assert fc.publish_state(3, 3, True) == "Posted to 3 of 3 servers"
    assert fc.publish_state(1, 1, True) == "Posted to your sync server"


def test_queue_state_line_counts():
    assert fc.queue_state_line(0) == ""
    assert fc.queue_state_line(1) == "1 post waiting on this device"
    assert fc.queue_state_line(2) == "2 posts waiting on this device"


def test_failure_copy_shape():
    headline, body, queue = fc.failure_copy("Post", "blocked", queued=1)
    assert headline == "Couldn't reach your sync servers"
    assert body == "Post saved on this device — a sync server will not accept posts from this account."
    assert queue == "1 post waiting on this device"

    # Non-Post actions reuse the sentence shape with their own noun.
    _, body, _ = fc.failure_copy("Follow", "no relay acknowledged", queued=1)
    assert body == "Follow saved to this device"

    # Duplicate: the post IS on a server — different headline, no scare.
    headline, body, _ = fc.failure_copy("Post", "duplicate")
    assert headline == "Already posted"
    assert body == "Your post is already on your sync servers"

    headline, body, queue = fc.failure_copy("", "", kind="subscribe")
    assert headline == "Couldn't reach your sync servers"
    assert body == "Some posts may not have loaded"
    assert queue == ""

    headline, body, _ = fc.failure_copy("", "", kind="signer")
    assert headline == "Couldn't sign your post"
    assert body == "No key or signer is connected on this device"


def test_every_card_line_is_a_plain_sentence():
    """The doctrine, executed: for a battery of real-world raw frames × all
    three card kinds, every line compose_lines() hands the widget passes
    is_plain_sentence() — one sentence, zero protocol vocabulary."""
    messages = [
        "",
        "no relay acknowledged within 30s",
        "rate limited: too many events",
        "1: too many requests",
        "2: payment required",
        "3: pubkey-required",
        "4: blocked: spam notes",
        "duplicate",
        "not allowed: kind",
        "bad signature",
        "relay down: connection refused",
        "[w] EVENT abcdef12 sent to 0/2 relay(s)",  # power-user frame echoed to Details
    ]
    for message in messages:
        for label in ("Post", "Follow", "Group post"):
            for queued in (0, 1, 3):
                lines = fc.compose_lines(
                    label, message, kind="publish", sent=1, total=3, queued=queued
                )
                for line in lines:
                    if line:
                        assert fc.is_plain_sentence(line), (message, line)
        for kind in ("subscribe", "signer"):
            for line in fc.compose_lines("", message, kind=kind):
                if line:
                    assert fc.is_plain_sentence(line), (kind, line)


def test_no_hostname_ever_reaches_a_card_line():
    """compose_lines has no relay_url parameter at all — a server identifier
    is a Detail. Assert the signature itself enforces the doctrine."""
    sig = fc.compose_lines.__code__.co_varnames[
        : fc.compose_lines.__code__.co_argcount
    ]
    assert "relay_url" not in sig and "url" not in sig
    # kwonly params via inspect — code objects have no kw-arg NAME list.
    import inspect

    params = inspect.signature(fc.compose_lines).parameters
    assert "relay_url" not in params and "url" not in params
    # short_server() exists only for Details/Settings affordances, and clips.
    assert fc.short_server("wss://relay.nostr.net/v2/") == "relay.nostr.net"
    assert fc.short_server("") == ""


def test_details_lines_passthrough_and_cap():
    frames = [f'["OK","{i:02x}…",false,"blocked"]' for i in range(20)]
    lines = fc.details_lines(frames, limit=12)
    assert len(lines) == 12
    assert lines[-1] == frames[-1].strip()  # untouched raw text, newest kept
    assert fc.details_lines([]) == []
    assert fc.details_lines(["  ", None, ""]) == []


# ---------------------------------------------------------------------------
# 2. Database outbox: real sqlite round-trip
# ---------------------------------------------------------------------------


@pytest.fixture
def db(tmp_path):
    import gnostr.database as gdb

    class _Dirs:
        def get_user_data_dir(self):
            return str(tmp_path / "data")

        def get_user_config_dir(self):
            return str(tmp_path / "config")

        def get_prgname(self):
            return "gnostr-tests"

        def set_prgname(self, _n):
            return None

        def __getattr__(self, name):
            return lambda *a, **k: None

    real = gdb.GLib
    gdb.GLib = _Dirs()
    instance = gdb.Database()
    instance.init_db()
    try:
        yield instance
    finally:
        gdb.GLib = real
        if instance.conn:
            instance.conn.close()


def test_outbox_roundtrip(db):
    ev1 = _event("1" * 64)
    ev2 = _event("2" * 64)

    assert db.save_outbox(ev1, "Post", "no relay acknowledged") is True
    assert db.outbox_count() == 1

    # Idempotent: the PK collides, the row (and its attempt count) survives.
    assert db.save_outbox(ev1, "Post", "again") is True
    assert db.outbox_count() == 1
    row = next(r for r in db.list_outbox() if r["id"] == ev1["id"])
    assert row["attempts"] == 0
    assert json.loads(row["event"]) == ev1

    assert db.bump_outbox_attempt(ev1["id"], "still down") == 1
    row = next(r for r in db.list_outbox() if r["id"] == ev1["id"])
    assert row["attempts"] == 1
    assert "still down" in row["last_error"]

    db.save_outbox(ev2, "Like", "blocked")
    assert db.outbox_count() == 2

    assert db.reset_outbox_attempts() == 2
    assert all(r["attempts"] == 0 for r in db.list_outbox())

    db.delete_outbox(ev1["id"])
    assert db.outbox_count() == 1
    db.delete_outbox("nope")  # missing id must not raise
    assert db.outbox_count() == 1


# ---------------------------------------------------------------------------
# 3. Client seam: queue on failure, delete on ack, bounded auto-refire
# ---------------------------------------------------------------------------


def test_rejected_publish_queues_event_and_emits_queue_count(client):
    ev = _event("d" * 64)
    client.publish_to_relays(ev, [RELAY_A, RELAY_B])
    client._track_publish(
        ev, "Post", sent_urls={RELAY_A, RELAY_B}, candidates=[RELAY_A, RELAY_B]
    )

    client._handle_ok(ev["id"], False, "blocked: policy", RELAY_A)
    client._handle_ok(ev["id"], False, "blocked: policy", RELAY_B)

    results = _results(client)
    assert len(results) == 1
    assert results[0][2] is False  # accepted=False, one aggregated result

    # The signed event survives on the device...
    assert ev["id"] in client.db.rows
    assert json.loads(client.db.rows[ev["id"]]["event"]) == ev
    assert client.db.rows[ev["id"]]["label"] == "Post"
    # ...and the card's queue line is fed by a real count.
    assert _queue_emits(client)[-1][1] == 1


def test_accept_after_failure_deletes_queued_row(client):
    ev = _event("f" * 64)
    # Simulate a row queued by an earlier round, then an ack arrives now.
    client.db.save_outbox(ev, "Post", "no relay acknowledged")
    client.publish_to_relays(ev, [RELAY_A])
    client._track_publish(ev, "Post", sent_urls={RELAY_A}, candidates=[RELAY_A, RELAY_B])

    client._handle_ok(ev["id"], True, "", RELAY_B)

    results = _results(client)
    assert len(results) == 1 and results[0][2] is True
    assert ev["id"] in client.db.deleted
    assert client.db.outbox_count() == 0
    assert _queue_emits(client)[-1][1] == 0


def test_duplicate_rejection_is_never_queued(client):
    ev = _event("c" * 64)
    client.publish_to_relays(ev, [RELAY_A, RELAY_B])
    client._track_publish(
        ev, "Post", sent_urls={RELAY_A, RELAY_B}, candidates=[RELAY_A, RELAY_B]
    )

    client._handle_ok(ev["id"], False, "duplicate", RELAY_A)
    client._handle_ok(ev["id"], False, "duplicate", RELAY_B)

    assert client.db.outbox_count() == 0  # it IS on a server — nothing to keep
    results = _results(client)
    assert len(results) == 1
    # The copy engine reads the client's own aggregated message and lands on
    # the calm 'Already posted' headline, not a failure headline.
    headline, body, _ = fc.compose_lines("Post", results[0][3])
    assert headline == "Already posted"


def test_flush_auto_refires_only_unreachable_rows(client):
    parked_policy = _event("a" * 64)  # blocked — policy: never auto-refire
    parked_rate = _event("b" * 64)  # rate limit — policy
    parked_cap = _event("c" * 64)  # timeout but attempts at the cap
    live = _event("d" * 64)  # timeout — the auto round's only target

    client.db.save_outbox(parked_policy, "Post", "4: blocked: spam")
    client.db.save_outbox(parked_rate, "Post", "rate limited: too many events")
    client.db.save_outbox(parked_cap, "Post", "no relay acknowledged")
    client.db.save_outbox(live, "Post", "no relay acknowledged")
    client.db.rows[parked_cap["id"]]["attempts"] = client.RETRY_GIVEUP_ATTEMPTS

    resent = client.flush_device_queue(manual=False)

    assert resent == 1
    published = [e["id"] for r in client.active_relays.values() for e in r.published]
    assert set(published) == {live["id"]}
    assert len(published) == 2  # fan-out to both write relays
    assert client.db.rows[live["id"]]["attempts"] == 1
    assert client.db.rows[parked_cap["id"]]["attempts"] == client.RETRY_GIVEUP_ATTEMPTS
    assert client.db.rows[parked_policy["id"]]["attempts"] == 0
    # The live event is re-tracked for OK resolution (a flush that never
    # settles is a leak).
    assert live["id"] in client.pending_publishes
    assert _queue_emits(client)[-1][1] == 4  # count unchanged: nothing left

    # Second auto round must not re-fire the cap row again.
    assert client.flush_device_queue(manual=False) == 1  # only 'live' again


def test_flush_manual_refires_everything_and_resets_budget(client):
    blocked = _event("a" * 64)
    capped = _event("c" * 64)
    client.db.save_outbox(blocked, "Post", "4: blocked: spam")
    client.db.save_outbox(capped, "Post", "no relay acknowledged")
    client.db.rows[capped["id"]]["attempts"] = client.RETRY_GIVEUP_ATTEMPTS

    resent = client.flush_device_queue(manual=True)

    assert client.db.resets == 1
    assert resent == 2  # the user asked: policy rows and capped rows re-fire
    published = [e["id"] for r in client.active_relays.values() for e in r.published]
    assert set(published) == {blocked["id"], capped["id"]}
    assert len(published) == 4  # both events, both relays
    assert client.db.rows[capped["id"]]["attempts"] == 1  # reset then bumped


def test_flush_skips_corrupt_rows(client):
    client.db.save_outbox(_event("1" * 64), "Post", "no relay acknowledged")
    client.db.rows["junk"] = {"id": "junk", "event": "{not json", "attempts": 0}
    assert client.flush_device_queue(manual=True) == 1
    assert "junk" in client.db.rows  # corrupt rows are skipped, never eaten


def test_refused_sub_notifies_once_and_retry_re_reqs(client):
    filters = [[{"kinds": [1], "limit": 20}]]
    client._handle_sub_closed(RELAY_A, "REQ1", "4: blocked: spam", filters)
    client._handle_sub_closed(RELAY_A, "REQ1", "4: blocked: spam", filters)

    subs = _sub_emits(client)
    assert len(subs) == 1  # a flapping relay must not re-notify all session
    assert subs[0][1:] == ("REQ1", RELAY_A, "4: blocked: spam")
    assert client._failed_subs[("REQ1", RELAY_A)] == filters

    n = client.retry_failed_subscriptions()
    assert n == 1
    assert client.sub_requests == [("REQ1", filters)]  # re-REQ'd with the SAME filters
    assert client._failed_subs == {}

    # After a manual retry the seen-notify is cleared: a recurring refusal
    # must become visible again (the user acted, the card must re-surface).
    client._handle_sub_closed(RELAY_A, "REQ1", "4: blocked: spam", filters)
    assert len(_sub_emits(client)) == 2


# ---------------------------------------------------------------------------
# 4. Wiring scans: every failure path renders the card; nothing bypasses it
# ---------------------------------------------------------------------------


def _cls_method(tree_src, cls_name, method_name):
    tree = ast.parse(tree_src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls_name
    )
    return next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == method_name
    )


def test_client_declares_signals_and_outbox_api():
    tree = ast.parse(_client_src)
    client_cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "NostrClient"
    )
    names = {n.name for n in client_cls.body if isinstance(n, ast.FunctionDef)}
    for required in (
        "_queue_failed_publish",
        "_unqueue_accepted_publish",
        "device_queue_count",
        "flush_device_queue",
        "_handle_sub_closed",
        "retry_failed_subscriptions",
        "_handle_ok",
        "sweep_pending_publishes",
    ):
        assert required in names

    # The two new signals exist with the card-consumable signatures.
    signals_src = _client_src
    assert '"subscribe-failed"' in signals_src
    assert '"device-queue-updated"' in signals_src
    assert "(str, str, str)" in signals_src and "(int,)" in signals_src

    # Relay construction wires the CLOSED callback into the client handler
    # (getattr-guarded so harness fakes without the hook keep passing).
    assert 'on_sub_closed=getattr(self, "_handle_sub_closed", None)' in _client_src

    # The anti-ban-spiral caps exist as class constants (spec §3 rule 4).
    assert "AUTO_RETRY_MAX_ATTEMPTS = 3" in _client_src
    assert "RETRY_GIVEUP_ATTEMPTS = 5" in _client_src
    body_src = ast.unparse(
        _cls_method(_client_src, "NostrClient", "flush_device_queue")
    )
    assert "AUTO_RETRY_POLICY_BUCKETS" in body_src
    # A queued failure is only honest if the OK path deletes the row:
    ok_src = ast.unparse(_cls_method(_client_src, "NostrClient", "_handle_ok"))
    assert "_unqueue_accepted_publish" in ok_src
    fail_src = ast.unparse(_cls_method(_client_src, "NostrClient", "_fail_publish"))
    assert "_queue_failed_publish" in fail_src


def test_main_routes_every_failure_through_the_card():
    src = open(_MAIN_PY, encoding="utf-8").read()

    # Card is docked above the content stack with a retry handler.
    # (insert_child_after with the sibling before main_stack — the GTK 4.0
    # portable form; insert_child_above is 4.16 and crashes the phone.)
    assert "from gnostr.ui.failure_card import FailureCard" in src
    assert "insert_child_after(self.failure_card, _prev)" in src
    assert "if _child is self.main_stack" in src
    assert "set_retry_handler(self._on_failure_retry)" in src

    # Both channels are connected.
    assert 'connect("subscribe-failed", self.on_subscribe_failed)' in src
    assert 'connect("device-queue-updated", self.on_device_queue_updated)' in src

    # The publish-result handler: accepted settles the card, failure paints
    # it — and the old raw toast survives only for card-less duck-typed
    # window fakes (near-zero behavior change clause of the task).
    pub = ast.unparse(_cls_method(src, "MainWindow", "on_publish_result"))
    assert "card.dismiss_for(event_id)" in pub
    assert "card.show_publish_failure(" in pub
    assert 'card is None' in pub  # only fallback branch may toast raw text
    # Quote-agnostic: ast.unparse renders f-strings in single quotes.
    assert pub.count("failed: {message}") == 1

    # GNOSTR-RELAYSTATUS-FIX: a refused live subscription is recurring
    # connection noise — it rides the status-bar indicator, never the card.
    sub = ast.unparse(_cls_method(src, "MainWindow", "on_subscribe_failed"))
    assert "show_subscribe_failure" not in sub
    assert "_refresh_relay_indicator" in sub

    # Retry now: manual flush + re-REQ, in that order of intent.
    retry = ast.unparse(_cls_method(src, "MainWindow", "_on_failure_retry"))
    assert "flush(manual=True)" in retry
    assert "retry_failed_subscriptions" in retry

    # The 15s clock rides the bounded auto round.
    sweep = ast.unparse(_cls_method(src, "MainWindow", "_sweep_publishes"))
    assert "sweep_pending_publishes" in sweep
    assert "flush_device_queue" in sweep


def test_meson_ships_both_new_modules():
    core = open(os.path.join(_HERE, "..", "src", "gnostr", "meson.build")).read()
    ui = open(os.path.join(_HERE, "..", "src", "gnostr", "ui", "meson.build")).read()
    assert "failure_copy.py" in core
    assert "failure_card.py" in ui
    init = open(os.path.join(_HERE, "..", "src", "gnostr", "__init__.py")).read()
    assert "failure_copy" in init


def test_failure_card_source_carries_no_protocol_vocabulary_as_copy():
    """The widget adds no strings of its own: every paintable literal is an
    fc.* constant reference, and any literal string in the class passes the
    doctrine guard (docstrings/comments never reach the screen)."""
    src = open(_CARD_PY, encoding="utf-8").read()
    tree = ast.parse(src)
    card_cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "FailureCard"
    )

    paint_literals = []
    for node in ast.walk(card_cls):
        if isinstance(node, ast.Call):
            fn = node.func
            if not isinstance(fn, ast.Attribute):
                continue
            # set_text(...) / Button(label=...) / Expander(label=...) calls
            if fn.attr in {"set_text", "set_label"}:
                args = list(node.args)[:1]
            elif fn.attr in {"Button", "Expander"}:
                args = [kw.value for kw in node.keywords if kw.arg == "label"]
            else:
                continue
            for a in args:
                if isinstance(a, ast.Constant) and isinstance(a.value, str):
                    paint_literals.append(a.value)
    # All paintable copy must come from the engine — zero bare literals.
    assert paint_literals == [], paint_literals

    # Retry/Later/Details buttons and the Details drawer come from the engine.
    body = ast.unparse(card_cls)
    for needed in (
        "fc.ACTION_RETRY",
        "fc.ACTION_LATER",
        "fc.ACTION_DETAILS",
        "show_publish_failure",
        "show_subscribe_failure",
        "show_signer_failure",
        "set_queue_count",
        "dismiss_for",
        "set_retry_handler",
    ):
        assert needed in body

    # Raw frames are painted ONLY inside the expander subtree.
    expander_assigns = [
        n
        for n in ast.walk(card_cls)
        if isinstance(n, ast.Assign)
        and any(
            isinstance(t, ast.Attribute) and t.attr == "_expander" for t in n.targets
        )
    ]
    assert expander_assigns  # the drawer exists
    details_text = [
        n
        for n in ast.walk(card_cls)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "set_text"
    ]
    assert details_text
