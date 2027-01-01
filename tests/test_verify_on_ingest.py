"""GNOSTR-VERIFY (t_74ae6ce2): verify-on-ingest — id recompute + BIP-340.

Two layers:
  1. gnostr.verify primitives (pure Python, real ecdsa — no gi needed):
     valid / mutated-sig / mutated-payload / wrong-pubkey events, batch
     verdicts (incl. the MSM correctness sweep across window boundaries),
     and non-standard-serialization kinds (addressable, encrypted) to
     prove the canonical serializer causes no false drops.
  2. The client gate (_ingest_event / _verify_batch / _count_dropped_event)
     ast-extracted onto a fake self (house pattern, cf.
     test_relay_usage_economy._extract): NostrClient subclasses GObject and
     is a Mock under conftest's mock-gi, so the real methods are bound
     manually.
  3. Database.has_event (the persisted-verdict skip) against a real
     tmp-dir SQLite.
"""

import ast
import copy
import json
import os
import queue
import threading
import time
import types

import pytest

from gnostr.nostr_utils import compute_event_id, generate_keypair, sign_event
from gnostr.verify import batch_verify, parse_event_fields, verify_event

_SRC = os.path.join(os.path.dirname(__file__), "..", "src", "gnostr")


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------


def _signed_event(sk, pk, content="hello verify", kind=1, **extra):
    ev = {
        "pubkey": pk,
        "created_at": 1734600000,
        "kind": kind,
        "tags": [],
        "content": content,
    }
    ev.update(extra)
    return sign_event(ev, sk)


@pytest.fixture(scope="module")
def keys():
    return generate_keypair()


# ---------------------------------------------------------------------------
# 1. verify.py primitives
# ---------------------------------------------------------------------------


def test_valid_event_passes(keys):
    sk, pk = keys
    ev = _signed_event(sk, pk)
    assert verify_event(ev) is True
    assert batch_verify([ev]) is True


def test_mutated_sig_fails(keys):
    sk, pk = keys
    ev = _signed_event(sk, pk)
    bad = dict(ev)
    # flip one hex char in the signature (still valid hex, wrong sig)
    flip = "0" if ev["sig"][0] != "0" else "1"
    bad["sig"] = flip + ev["sig"][1:]
    assert verify_event(bad) is False
    assert batch_verify([bad]) is False


def test_mutated_payload_fails(keys):
    """Content changed after signing: id no longer matches serialization."""
    sk, pk = keys
    ev = _signed_event(sk, pk)
    bad = dict(ev)
    bad["content"] = ev["content"] + " (tampered)"
    assert verify_event(bad) is False
    assert batch_verify([bad]) is False
    # sanity: the id recompute is what rejects it
    assert compute_event_id(bad) != bad["id"]


def test_mutated_tags_fails(keys):
    sk, pk = keys
    ev = _signed_event(sk, pk, tags=[["e", "a" * 64]])
    bad = dict(ev)
    bad["tags"] = [["e", "b" * 64]]
    assert verify_event(bad) is False


def test_wrong_pubkey_fails(keys):
    """Pubkey swapped AFTER signing (id mismatch path)."""
    sk, pk = keys
    _sk2, pk2 = generate_keypair()
    ev = _signed_event(sk, pk)
    bad = dict(ev)
    bad["pubkey"] = pk2
    assert verify_event(bad) is False


def test_wrong_pubkey_recomputed_sig_fails(keys):
    """Pubkey swapped AND id recomputed: the BIP-340 check itself rejects.

    This is the case an id-only gate would wave through — proves the sig is
    bound to the pubkey, not just the id present.
    """
    sk, pk = keys
    _sk2, pk2 = generate_keypair()
    ev = _signed_event(sk, pk)
    bad = dict(ev)
    bad["pubkey"] = pk2
    bad["id"] = compute_event_id(bad)  # id now canonical for the forged pubkey
    assert compute_event_id(bad) == bad["id"]  # id gate would pass
    assert verify_event(bad) is False  # schnorr gate catches it


def test_addressable_and_encrypted_kinds_no_false_drop(keys):
    """Card constraint: addressable (d-tagged) and NIP-44-style encrypted
    payloads use the SAME canonical serializer — no false drops."""
    sk, pk = keys
    addr = _signed_event(
        sk,
        pk,
        kind=30023,
        tags=[["d", "my-article"]],
        content="# Title\n\nbody with ünïcode ✓",
    )
    enc = _signed_event(
        sk, pk, kind=4, content="iv=7a9f...&nonce=3f2b...", tags=[["p", pk]]
    )
    assert verify_event(addr) is True
    assert verify_event(enc) is True
    assert batch_verify([addr, enc]) is True


def _mutate(event, **changes):
    event.update(changes)
    return event


def _drop_id(event):
    event.pop("id")
    return event


@pytest.mark.parametrize(
    "mutate, reason",
    [
        (lambda e: "not-a-dict", "not-a-dict"),
        (lambda e: _mutate(e, id="zz" * 32), "bad-id"),
        (lambda e: _mutate(e, id="ab12"), "bad-id"),
        (lambda e: _mutate(e, pubkey=None), "bad-pubkey"),
        (lambda e: _mutate(e, sig="f" * 127), "bad-sig"),
        (lambda e: _mutate(e, sig=e["sig"] + "00"), "bad-sig"),
        (lambda e: _mutate(e, kind=True), "bad-kind-or-created_at"),
        (lambda e: _mutate(e, created_at=False), "bad-kind-or-created_at"),
        (lambda e: _mutate(e, id="A" * 64), "bad-id"),
        (lambda e: _mutate(e, pubkey="A" * 64), "bad-pubkey"),
        (lambda e: _mutate(e, sig="A" * 128), "bad-sig"),
        (lambda e: _mutate(e, kind="1"), "bad-kind-or-created_at"),
        (lambda e: _mutate(e, created_at="now"), "bad-kind-or-created_at"),
        (lambda e: _mutate(e, content=None), "bad-content-or-tags"),
        (lambda e: _mutate(e, tags="not-a-list"), "bad-content-or-tags"),
        (_drop_id, "bad-id"),
    ],
)
def test_malformed_shapes(keys, mutate, reason):
    sk, pk = keys
    ev = _signed_event(sk, pk)
    bad = mutate(copy.deepcopy(ev))
    ok, got = parse_event_fields(bad)
    assert ok is False
    assert got == reason
    assert verify_event(bad) is False


def test_parse_rejects_uppercase_hex(keys):
    """NIP-01 mandates lowercase hex. Pre-fix the two verify paths
    disagreed on an uppercase-id event: batch_verify lowercased
    ev["id"] (accepted) while verify_event_sig compared the digest
    against the exact string (rejected). Both must now reject."""
    sk, pk = keys
    ev = _signed_event(sk, pk)
    assert any(c.isalpha() for c in ev["id"])  # fixture sanity: upper() bites
    upper = dict(ev)
    upper["id"] = ev["id"].upper()
    ok, reason = parse_event_fields(upper)
    assert ok is False and reason == "bad-id"
    assert verify_event(upper) is False
    assert batch_verify([upper]) is False


# ---------------------------------------------------------------------------
# batch_verify: MSM correctness + adversarial
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("n", [1, 2, 5, 63, 64, 65, 255, 256, 257])
def test_batch_all_valid_true_across_window_boundaries(keys, n):
    """The fixed-window MSM must accept every all-valid batch size, incl.
    sizes crossing the 6-bit window boundaries (63/64/65, 255/256/257)."""
    sk, pk = keys
    batch = [
        _signed_event(sk, pk, content=f"b{i}", created_at=1734600000 + i)
        for i in range(n)
    ]
    assert batch_verify(batch) is True


def test_batch_single_bad_poisons_batch_and_fallback_isolates(keys):
    sk, pk = keys
    _sk2, pk2 = generate_keypair()
    good = [
        _signed_event(sk, pk, content=f"g{i}", created_at=1734600000 + i)
        for i in range(10)
    ]
    bad = _signed_event(sk, pk, content="evil", created_at=1734699999)
    bad["content"] = "evil-tampered"  # id mismatch
    batch = good[:5] + [bad] + good[5:]
    assert batch_verify(batch) is False
    # per-event fallback (what _verify_batch does) admits exactly the good ones
    verdicts = [verify_event(e) for e in batch]
    assert sum(verdicts) == 10
    assert verdicts[5] is False


def test_batch_malformed_member_returns_false(keys):
    sk, pk = keys
    good = _signed_event(sk, pk)
    assert batch_verify([good, {"kind": 1}]) is False


def test_batch_randomized_coefficients_each_call(keys):
    """A batch that fails must fail deterministically for the same inputs
    regardless of the per-call random a_i (randomness defeats forgery, not
    honest verdicts)."""
    sk, pk = keys
    good = [
        _signed_event(sk, pk, content=f"r{i}", created_at=1734600000 + i)
        for i in range(8)
    ]
    for _ in range(5):
        assert batch_verify(good) is True
    tampered = dict(good[3])
    tampered["content"] += "!"
    mixed = good[:3] + [tampered] + good[4:]
    for _ in range(5):
        assert batch_verify(mixed) is False


# ---------------------------------------------------------------------------
# 2. client gate (ast-extracted onto a fake self)
# ---------------------------------------------------------------------------

_CLIENT_PATH = os.path.abspath(os.path.join(_SRC, "client.py"))


def _extract_client_method(name, extra_ns=None):
    src = open(_CLIENT_PATH, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "NostrClient"
    )
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name)
    ns = {
        "queue": queue,
        "threading": threading,
        "time": time,
        "__package__": "gnostr",  # so `from .verify import ...` resolves
    }
    if extra_ns:
        ns.update(extra_ns)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), _CLIENT_PATH, "exec"), ns)
    return ns[name]


class _FakeDb:
    def __init__(self, persisted=()):
        self._persisted = {e.lower() for e in persisted}

    def has_event(self, eid):
        return eid.lower() in self._persisted

    def has_events(self, eids):
        # GNOSTR-MAINSTALL: _verify_batch now asks once per batch.
        return {e.lower() for e in eids} & self._persisted


class _FakeClient:
    """Minimal self for the extracted gate methods."""

    def __init__(self, persisted=()):
        self.seen_events = set()
        self.db = _FakeDb(persisted)
        self.handled = []
        self.dropped_invalid_events = 0
        self.metrics = {}
        self._drop_log_ts = 0.0
        self._log_lines = []
        self._verify_queue = queue.Queue(maxsize=4096)
        self._verify_pending = 0  # GNOSTR-AGT: mirrors client counter
        self._verify_worker = object()  # sentinel: never start a real thread
        self._verify_worker_lock = threading.Lock()

    def _handle_event(self, ev, relay_url=None):
        self.handled.append((ev["id"], relay_url))
        self.seen_events.add(ev["id"])

    def _log_relay(self, line):
        self._log_lines.append(line)


def _make_gate_client(persisted=()):
    """_FakeClient with the REAL gate methods bound (MethodType) so internal
    self._count_dropped_event / self._verify_batch calls resolve."""
    c = _FakeClient(persisted)
    for name in (
        "_ingest_event",
        "_verify_batch",
        "_count_dropped_event",
        "_verify_worker_loop",
        "_ephemeral_event_gate",
    ):
        setattr(c, name, types.MethodType(_extract_client_method(name), c))
    return c


class TestClientGate:
    def setup_method(self):
        self.sk, self.pk = generate_keypair()

    # -- _ingest_event ------------------------------------------------------

    def test_valid_event_enqueued(self):
        c = _make_gate_client()
        ev = _signed_event(self.sk, self.pk)
        c._ingest_event(ev, relay_url="wss://r.invalid")
        assert c.handled == []  # queued, not yet verified
        assert c._verify_queue.qsize() == 1
        assert c.dropped_invalid_events == 0

    def test_malformed_event_dropped_not_enqueued(self):
        c = _make_gate_client()
        c._ingest_event({"kind": 1}, relay_url="wss://r.invalid")
        assert c._verify_queue.qsize() == 0
        assert c.dropped_invalid_events == 1
        assert c.metrics["events_dropped_invalid"] == 1

    def test_seen_event_short_circuits(self):
        c = _make_gate_client()
        ev = _signed_event(self.sk, self.pk)
        c.seen_events.add(ev["id"])
        c._ingest_event(ev, relay_url="wss://r.invalid")
        assert c.handled == [(ev["id"], "wss://r.invalid")]
        assert c._verify_queue.qsize() == 0

    def test_queue_full_drops(self):
        c = _make_gate_client()
        c._verify_queue = queue.Queue(maxsize=1)
        c._verify_queue.put(("x", None))  # occupy the single slot
        ev = _signed_event(self.sk, self.pk, content="overflow")
        c._ingest_event(ev, relay_url="wss://r.invalid")
        assert c.dropped_invalid_events == 1  # bounded: never admitted

    def test_worker_started_once(self):
        c = _make_gate_client()
        c._verify_worker = None
        started = []

        class _T:
            daemon = False

            def __init__(self, target=None, daemon=None):
                self.target = target
                self.daemon = daemon

            def start(self):
                started.append(self.target)

        real = threading.Thread
        ns_thread = _extract_client_method(
            "_ingest_event", extra_ns={"threading": types.SimpleNamespace(Thread=_T)}
        )
        try:
            ns_thread(c, _signed_event(self.sk, self.pk))
            ns_thread(c, _signed_event(self.sk, self.pk, content="second"))
        finally:
            assert len(started) == 1  # double-checked lock: exactly one worker
            del real

    # -- _verify_batch ------------------------------------------------------

    def test_batch_all_valid_admits_all(self):
        c = _make_gate_client()
        evs = [
            _signed_event(self.sk, self.pk, content=f"v{i}", created_at=1734600000 + i)
            for i in range(5)
        ]
        c._verify_batch([(e, "wss://r.invalid") for e in evs])
        assert [h[0] for h in c.handled] == [e["id"] for e in evs]
        assert c.dropped_invalid_events == 0

    def test_batch_one_bad_isolates_verdicts(self):
        c = _make_gate_client()
        goods = [
            _signed_event(self.sk, self.pk, content=f"g{i}", created_at=1734600000 + i)
            for i in range(4)
        ]
        bad = _signed_event(self.sk, self.pk, content="tampered-src")
        bad["content"] = "tampered"  # id mismatch
        batch = [(goods[0], None), (bad, None)] + [(g, None) for g in goods[1:]]
        c._verify_batch(batch)
        assert c.dropped_invalid_events == 1
        assert [h[0] for h in c.handled] == [g["id"] for g in goods]

    def test_persisted_event_skips_reverify(self):
        """Card constraint: an event already in the DB carries a valid
        verdict — admitted without re-running crypto."""
        c = _make_gate_client()
        ev = _signed_event(self.sk, self.pk)
        c.db = _FakeDb([ev["id"]])
        # even a DB-persisted event must still be shape-checked, but the
        # crypto path is skipped: prove by feeding a sig-broken event that
        # the DB skip admits it (persisted verdict wins, per card).
        broken = dict(ev)
        flip = "0" if ev["sig"][0] != "0" else "1"
        broken["sig"] = flip + ev["sig"][1:]
        c._verify_batch([(broken, None)])
        assert c.handled == [(broken["id"], None)]
        assert c.dropped_invalid_events == 0

    def test_unpersisted_bad_sig_dropped(self):
        c = _make_gate_client()
        ev = _signed_event(self.sk, self.pk)
        flip = "0" if ev["sig"][0] != "0" else "1"
        ev["sig"] = flip + ev["sig"][1:]
        c._verify_batch([(ev, "wss://evil.invalid")])
        assert c.handled == []
        assert c.dropped_invalid_events == 1

    # -- _count_dropped_event ------------------------------------------------

    def test_drop_counter_and_metric_and_log(self):
        c = _make_gate_client()
        ev = _signed_event(self.sk, self.pk)
        c._count_dropped_event(ev, "wss://evil.invalid")
        assert c.dropped_invalid_events == 1
        assert c.metrics["events_dropped_invalid"] == 1
        assert len(c._log_lines) == 1
        assert ev["id"][:8] in c._log_lines[0]
        assert "evil.invalid" in c._log_lines[0]
        # rate-limited: a second drop within 10 s bumps the count, not the log
        c._count_dropped_event(ev, "wss://evil.invalid")
        assert c.dropped_invalid_events == 2
        assert len(c._log_lines) == 1

    def test_drop_counter_survives_non_dict(self):
        c = _make_gate_client()
        c._count_dropped_event("garbage", None)
        assert c.dropped_invalid_events == 1

    # -- _ephemeral_event_gate (arbitrary-relay snapshot fetches) ------------

    def test_ephemeral_gate_admits_valid(self):
        c = _make_gate_client()
        state = {"events": []}
        ev = _signed_event(self.sk, self.pk)
        c._ephemeral_event_gate(ev, "wss://arbitrary.invalid", state)
        assert state["events"] == [ev]
        assert c.dropped_invalid_events == 0

    def test_ephemeral_gate_drops_forged(self):
        c = _make_gate_client()
        state = {"events": []}
        ev = _signed_event(self.sk, self.pk)
        ev["content"] = "forged"  # id no longer matches
        c._ephemeral_event_gate(ev, "wss://arbitrary.invalid", state)
        assert state["events"] == []
        assert c.dropped_invalid_events == 1

    def test_ephemeral_gate_skips_crypto_for_persisted(self):
        c = _make_gate_client()
        state = {"events": []}
        ev = _signed_event(self.sk, self.pk)
        c.db = _FakeDb([ev["id"]])
        broken = dict(ev)
        flip = "0" if ev["sig"][0] != "0" else "1"
        broken["sig"] = flip + ev["sig"][1:]
        c._ephemeral_event_gate(broken, "wss://arbitrary.invalid", state)
        assert state["events"] == [broken]  # persisted verdict wins
        assert c.dropped_invalid_events == 0


# ---------------------------------------------------------------------------
# 3. wiring pins (source scans — guard the gate against regressions)
# ---------------------------------------------------------------------------


def test_relay_callback_wires_ingest_gate():
    """AST guard: the NostrRelay construction inside add_relay_connection
    must pass a callback that routes events through _ingest_event, never
    straight into _handle_event (the original gap)."""
    tree = ast.parse(open(_CLIENT_PATH, encoding="utf-8").read())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "NostrClient"
    )
    connect = next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "add_relay_connection"
    )
    relay_call = next(
        n
        for n in ast.walk(connect)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == "NostrRelay"
    )
    cb = relay_call.args[1]  # second positional: the on_event callback
    assert isinstance(cb, ast.Lambda), "on_event callback must be a lambda"
    body = cb.body
    # body is a call (possibly wrapped in an `or` short-circuit)
    calls = (
        [body]
        if isinstance(body, ast.Call)
        else [n for n in ast.walk(body) if isinstance(n, ast.Call)]
    )
    attrs = {c.func.attr for c in calls if isinstance(c.func, ast.Attribute)}
    assert "_ingest_event" in attrs
    assert "_handle_event" not in attrs  # the gap this card closes


def test_ephemeral_callback_wires_gate():
    """AST guard: _open_ephemeral's NostrRelay callback must route through
    _ephemeral_event_gate (arbitrary-relay fetches are also hostile input)."""
    tree = ast.parse(open(_CLIENT_PATH, encoding="utf-8").read())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "NostrClient"
    )
    opener = next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "_open_ephemeral"
    )
    relay_call = next(
        n
        for n in ast.walk(opener)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == "NostrRelay"
    )
    cb = relay_call.args[1]
    assert isinstance(cb, ast.Lambda)
    calls = {
        c.func.attr
        for c in ast.walk(cb.body)
        if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
    }
    assert "_ephemeral_event_gate" in calls
    # raw append of an unvetted event into the snapshot state is forbidden
    appends = [
        c
        for c in ast.walk(cb.body)
        if isinstance(c, ast.Call)
        and isinstance(c.func, ast.Attribute)
        and c.func.attr == "append"
    ]
    assert not appends


def test_client_exposes_drop_counter():
    src = open(_CLIENT_PATH, encoding="utf-8").read()
    assert "self.dropped_invalid_events = 0" in src
    assert 'self.metrics["events_dropped_invalid"]' in src


# ---------------------------------------------------------------------------
# 4. Database.has_event (persisted-verdict skip)
# ---------------------------------------------------------------------------


def test_database_has_event(tmp_path, monkeypatch):
    from gi.repository import GLib  # conftest mock

    monkeypatch.setattr(
        GLib, "get_user_data_dir", lambda: str(tmp_path / "data"), raising=False
    )
    from gnostr.database import Database

    db = Database()
    sk, pk = generate_keypair()
    ev = _signed_event(sk, pk)
    assert db.has_event(ev["id"]) is False
    db.save_events([ev])
    assert db.has_event(ev["id"]) is True
    assert db.has_event("f" * 64) is False


def test_ingest_pipeline_end_to_end_thread(keys):
    """Real worker thread: _ingest_event -> queue -> _verify_batch ->
    _handle_event. Proves the daemon-thread path actually drains."""
    sk, pk = keys
    c = _make_gate_client()
    c._verify_worker = None
    done = threading.Event()

    def handle(ev, relay_url=None):
        c.handled.append(ev["id"])
        if len(c.handled) == 3:
            done.set()

    c._handle_event = handle
    ingest = _extract_client_method("_ingest_event")
    batch = _extract_client_method("_verify_batch")

    # bind the worker loop the thread will run
    loop = _extract_client_method("_verify_worker_loop")
    c._verify_batch = lambda b: batch(c, b)
    t = threading.Thread(target=lambda: loop(c), daemon=True)
    c._verify_worker = t  # pre-set so _ingest_event does not spawn its own
    t.start()
    try:
        for i in range(3):
            ingest(
                c, _signed_event(sk, pk, content=f"e2e {i}", created_at=1734600000 + i)
            )
        assert done.wait(timeout=10)
        assert c.dropped_invalid_events == 0
    finally:
        pass  # daemon thread dies with the test process
