"""NIPW-1210-P2: NIP-42 AUTH client (kind 22242) — private relays + groups.

Spec: nipw2026-1210-nip42-auth-v1. Two harnesses:

1. gnostr.auth42 PURE tests (direct import — the module is GTK-free by
   contract, same house split as goals.py). The byte-exact spec vector:
   fixed key sk=11…11 (pk 4f355bdc…) + fixed clock 1765382400 must
   reproduce the AUTH event
   (id 1db6994b3f90f04b195cf681639b47511fd83127d7d0a13130cd836f58ed9e5e)
   byte-for-byte, and the parser must reject foreign/malformed challenges.

2. client.py ast-extract harness (gnostr-testing-harness pattern): NostrRelay
   owns the per-connection auth state machine (solicit -> challenge -> AUTH
   -> OK -> replay); older suites see only getattr-guarded call sites, so
   their fakes run the pre-AUTH path untouched (NIPW-P3-FIX-3 Bug B skip
   stands when there is no signer).
"""

import ast
import json
import textwrap
import time

import pytest

import gnostr.groups
from gnostr.auth42 import (
    AUTH_KIND,
    CHALLENGE_PREFIX,
    RELAY_TAG,
    auth_required_reason,
    build_auth_event,
    challenge_text,
    parse_challenge,
)
from gnostr.nostr_utils import compute_event_id, sign_event
from gnostr.zaps.request import verify_event_sig

CLIENT_PATH = "src/gnostr/client.py"

# --- spec vector constants (nipw-2026-12-10-proposals.md P1/P2) ---
FIXED_PRIV = "11" * 32
FIXED_PUB = "4f355bdcb7cc0af728ef3cceb9615d90684bb5b2ca5f859ab0f0b704075871aa"
FIXED_CLOCK = 1765382400
AUTH_URL = "wss://auth.example"
CHALLENGE_TOKEN = "deadbeef"  # spec vector token
CHALLENGE_ID = "c81c9463a6d745b524682ae4bff0279a579855facc99e7497ed8a6d1fa093b84"
CHALLENGE_TS = 1765382399  # relay mints its challenge one tick before our AUTH
EXPECTED_AUTH_ID = "1db6994b3f90f04b195cf681639b47511fd83127d7d0a13130cd836f58ed9e5e"
EXPECTED_AUTH_SIG = (
    "cbdbb0dcd3b7c0c5ed1b55b444d72a05ee701320327874eb93d134858ec928c3"
    "b4e08af879d369f7f6d7a1ce42dce1256e5f7410062821b6ce5fc791e6e7dd7b"
)


def _challenge_event(signed=True):
    """The spec's relay challenge (kind 22242 from the fixed key acting as
    the relay — same substrate as P1). When signed=True the sig is real, so
    parse_challenge's BIP-340 check passes; a garbage-sig variant is built
    by mutating the sig afterwards."""
    ev = {
        "pubkey": FIXED_PUB,
        "created_at": CHALLENGE_TS,
        "kind": AUTH_KIND,
        "tags": [[RELAY_TAG, AUTH_URL], ["challenge", CHALLENGE_TOKEN]],
        "content": "",
    }
    if signed:
        sign_event(ev, FIXED_PRIV)
    else:
        ev["id"] = compute_event_id(ev)
    return ev


# ============================ pure auth42 harness ==========================


def test_vector_byte_exact_challenge_id():
    ev = _challenge_event()
    assert ev["id"] == CHALLENGE_ID


def test_vector_byte_exact_auth_event():
    """Builder with fixed key + fixed clock reproduces the spec's AUTH event
    byte-for-byte (acceptance item 1)."""
    challenge = _challenge_event()
    unsigned = build_auth_event(
        challenge, AUTH_URL, pubkey=FIXED_PUB, created_at=FIXED_CLOCK
    )
    assert unsigned is not None
    assert unsigned["kind"] == AUTH_KIND
    assert unsigned["content"] == ""
    assert unsigned["tags"] == [[RELAY_TAG, AUTH_URL], ["challenge", CHALLENGE_TOKEN]]
    signed = sign_event(unsigned, FIXED_PRIV)
    got = {
        "id": signed["id"],
        "pubkey": signed["pubkey"],
        "created_at": signed["created_at"],
        "kind": signed["kind"],
        "tags": signed["tags"],
        "content": signed["content"],
        "sig": signed["sig"],
    }
    want = {
        "id": EXPECTED_AUTH_ID,
        "pubkey": FIXED_PUB,
        "created_at": FIXED_CLOCK,
        "kind": AUTH_KIND,
        "tags": [[RELAY_TAG, AUTH_URL], ["challenge", CHALLENGE_TOKEN]],
        "content": "",
        "sig": EXPECTED_AUTH_SIG,
    }
    assert got == want
    # json.dumps default separators are what the wire frame carries; compare
    # the exact serialized bytes too (byte-exact means bytes, not just fields)
    assert json.dumps(got) == json.dumps(want)


def test_parser_rejects_foreign_relay_tag():
    """Acceptance item 2: a challenge whose relay tag differs from the
    connection URL is refused (spec §2)."""
    ev = _challenge_event()
    notice = challenge_text(ev)
    assert parse_challenge(notice, "wss://evil.example") is None
    # same event, right url: passes (proves the rejection is the tag, not the sig)
    assert parse_challenge(notice, AUTH_URL) is not None


def test_parser_rejects_wrong_kind():
    ev = _challenge_event()
    ev["kind"] = 22241
    sign_event(ev, FIXED_PRIV)  # resign so only the kind defect remains
    assert parse_challenge(challenge_text(ev), AUTH_URL) is None


def test_parser_rejects_bad_signature():
    ev = _challenge_event(signed=False)
    ev["sig"] = "00" * 64
    assert parse_challenge(challenge_text(ev), AUTH_URL) is None


def test_parser_rejects_malformed_challenge_tag():
    ev = _challenge_event()
    ev["tags"] = [[RELAY_TAG, AUTH_URL]]  # missing challenge tag
    sign_event(ev, FIXED_PRIV)  # resign so only the tag defect remains
    assert parse_challenge(challenge_text(ev), AUTH_URL) is None


def test_parser_enforces_expected_relay_pubkey_phishing_guard():
    """Spec §5: never AUTH to a relay whose challenge pubkey is not the
    connection relay key. expected_pk=None is the permissive path (no NIP-11
    doc cached); a wrong expected_pk drops the challenge even if the sig is
    internally valid for its own claimed key."""
    ev = _challenge_event()
    notice = challenge_text(ev)
    foreign_pk = "a" * 64
    assert parse_challenge(notice, AUTH_URL, expected_pk=foreign_pk) is None
    ok = parse_challenge(notice, AUTH_URL, expected_pk=FIXED_PUB)
    assert ok is not None and ok["id"] == CHALLENGE_ID
    assert parse_challenge(notice, AUTH_URL, expected_pk=None) is not None


def test_parser_non_json_notice_tolerated():
    assert parse_challenge("keepalive", AUTH_URL) is None
    assert parse_challenge(CHALLENGE_PREFIX + "{not json", AUTH_URL) is None
    assert parse_challenge("unrelated notice", AUTH_URL) is None  # prefix guard


def test_helpers():
    ev = _challenge_event()
    assert challenge_text(ev).startswith(CHALLENGE_PREFIX)
    assert auth_required_reason("auth-required: NIP-42 AUTH required")
    assert not auth_required_reason("rate-limit: slow down")
    assert not auth_required_reason(None)


def test_build_refuses_cross_relay_replay():
    """Spec §5: a challenge minted for another relay can never be answered
    on this connection (build-side guard, independent of the parser)."""
    ev = _challenge_event()
    assert build_auth_event(ev, "wss://evil.example", pubkey=FIXED_PUB) is None


# =================== client.py harness (ast-extract) =======================

_SOURCE = open(CLIENT_PATH).read()


def _cls_source(name):
    node = next(
        n
        for n in ast.parse(_SOURCE).body
        if isinstance(n, ast.ClassDef) and n.name == name
    )
    return ast.get_source_segment(_SOURCE, node)


def _exec_fn(src, fn, ns, fname):
    """Compile one (possibly indented) method node into ns."""
    text = textwrap.dedent(ast.get_source_segment(src, fn))
    exec(compile(text, f"<extract:{fname}>", "exec"), ns)


def _client_ns(name):
    """Extract a NostrClient method (module-level or in-class) into a bare
    function namespace, per the gnostr-testing-harness pattern."""
    import gnostr.client as client_mod

    ns = {"gnostr": gnostr, "json": json, "time": time}
    tree = ast.parse(_SOURCE)
    for n in tree.body:
        if isinstance(n, ast.Assign):
            for t in n.targets:
                if isinstance(t, ast.Name) and t.id in (
                    "AUTH_MAX_SOLICITS",
                    "AUTH_EVENT_MEMORY",
                    "AUTH_SOLICIT_SUB",
                    "SUB_ID_MAX_LEN",
                ):
                    ns[t.id] = getattr(client_mod, t.id)
    for n in tree.body:
        cands = [n]
        if isinstance(n, ast.ClassDef):
            cands = list(n.body)
        for fn in cands:
            if isinstance(fn, ast.FunctionDef) and fn.name == name:
                _exec_fn(_SOURCE, fn, ns, name)
                return ns[name]
    raise AssertionError(f"{name} not found")


class FakeWS:
    def __init__(self):
        self.sent = []

    def send(self, msg):
        self.sent.append(json.loads(msg))

    def frames_of(self, kind):
        return [f for f in self.sent if f[0] == kind]


class FakeRelay:
    """Minimal NostrRelay surface the auth state machine touches."""

    def __init__(self, url=AUTH_URL, signer=None):
        self.url = url
        self.ws = FakeWS()
        self.is_connected = True
        self.live_subs = {}
        self.snapshot_ids = set()
        self.active_sub_ids = set()
        self.queued_sub_ids = set()
        self.request_queue = []
        self.closed_live = set()
        self.chunk_live = {}
        self.sub_filters = {}
        self.sub_info = {}
        self._chunks_by_base = {}
        self._chunk_base = {}
        self._reopen_counts = {}
        self._closed_notified = False
        self.on_sub_closed = None
        self.on_ok = None
        self._auth_required = False
        self._sign_auth = signer
        self._authenticated = False
        self._auth_event_id = None
        self._auth_inflight = False
        self._auth_pending_events = []
        self._auth_pending_reqs = {}
        self._auth_solicits = 0
        self._recent_events = []

    def _base_of_sid(self, sid):
        return sid.split("#")[0]

    def _enqueue(self, sid, filters):
        # stand-in for the rate-limited queue: straight to the wire
        self.ws.send(json.dumps(["REQ", sid, *filters]))


def _relay_ns():
    import gnostr.client as client_mod

    ns = {
        "gnostr": gnostr,
        "json": json,
        "time": time,
        "nip01_sub_id": client_mod.nip01_sub_id,
        "is_group_sub_id": client_mod.is_group_sub_id,
        "AUTH_MAX_SOLICITS": client_mod.AUTH_MAX_SOLICITS,
        "AUTH_EVENT_MEMORY": client_mod.AUTH_EVENT_MEMORY,
        "AUTH_SOLICIT_SUB": client_mod.AUTH_SOLICIT_SUB,
    }
    src = _cls_source("NostrRelay")
    # NB: no whole-class exec — NostrRelay's base/decorators reference gi
    # names the harness ns lacks; only the extracted methods are needed.
    cls = next(n for n in ast.parse(src).body if isinstance(n, ast.ClassDef))
    methods = {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}
    for fname in (
        "_nip11_cached_doc",
        "_nip11_relay_pk",
        "_nip11_auth_required",
        "_solicit_challenge",
        "_maybe_handle_challenge",
        "_maybe_handle_auth_frame",
        "_answer_bare_token",
        "_answer_challenge",
        "_remember_event",
        "_defer_event_for_auth",
        "_handle_auth_ok",
        "_fail_auth",
        "_reset_auth_state",
        "handle_sub_closed",
        "publish",
    ):
        _exec_fn(src, methods[fname], ns, fname)
    return ns


def _fixed_signer(unsigned):
    """Client signing funnel stand-in: fills the pubkey the way
    NostrClient._sign does, honors build_auth_event's tags and pins the
    clock so relay-path tests hit the spec vector exactly."""
    ev = dict(unsigned)
    ev.setdefault("pubkey", FIXED_PUB)
    ev["created_at"] = FIXED_CLOCK
    return sign_event(ev, FIXED_PRIV)


@pytest.fixture(autouse=True)
def _clean_nip11_cache():
    gnostr.groups.nip11_cache_clear()
    yield
    gnostr.groups.nip11_cache_clear()


def _seed_nip11(url, doc):
    gnostr.groups._nip11_cache[url] = (doc, time.time())


def _bind(r, ns, *names):
    for name in names:
        setattr(r, name, ns[name].__get__(r))
    return r


def test_closed_auth_required_parks_and_solicits():
    ns = _relay_ns()
    r = FakeRelay(signer=_fixed_signer)
    _bind(
        r,
        ns,
        "handle_sub_closed",
        "_solicit_challenge",
        "_nip11_auth_required",
        "_nip11_cached_doc",
        "_nip11_relay_pk",
    )
    notified = []
    r.on_sub_closed = lambda *a, **k: notified.append(a)
    # live glist sub closed with auth-required: parked, challenge solicited,
    # NO subscribe-failed notification (the retry is in flight)
    r.live_subs["glist"] = ({"kinds": [3]},)
    dropped = r.handle_sub_closed("glist", "auth-required: private group")
    assert dropped is False
    assert r._auth_required is True
    assert "glist" in r._auth_pending_reqs
    reqs = r.ws.frames_of("REQ")
    assert len(reqs) == 1 and reqs[0][1] == ns["AUTH_SOLICIT_SUB"]
    assert reqs[0][2] == {"limit": 1}
    assert notified == []


def test_closed_auth_required_no_signer_keeps_bug_b_skip():
    """NIPW-P3-FIX-3 Bug B legacy path stands when there is no signer: skip
    the relay for the session and notify (the test_relay_usage_economy
    assertions ride this exact behavior)."""
    ns = _relay_ns()
    r = FakeRelay(signer=None)
    _bind(
        r,
        ns,
        "handle_sub_closed",
        "_solicit_challenge",
        "_nip11_auth_required",
        "_nip11_cached_doc",
        "_nip11_relay_pk",
    )
    notified = []
    r.on_sub_closed = lambda *a, **k: notified.append(a)
    r.live_subs["glist"] = ({"kinds": [3]},)
    r.handle_sub_closed("glist", "auth-required: private group")
    assert notified  # honest subscribe-failed
    assert r.ws.frames_of("REQ") == []  # never solicit without a key
    assert r._auth_pending_reqs == {}


def test_solicits_bounded_per_connection():
    ns = _relay_ns()
    r = FakeRelay(signer=_fixed_signer)
    r._solicit_challenge = ns["_solicit_challenge"].__get__(r)
    for i in range(ns["AUTH_MAX_SOLICITS"]):
        assert r._solicit_challenge() is True
    assert r._solicit_challenge() is False  # bounded: no REQ storm
    assert len(r.ws.frames_of("REQ")) == ns["AUTH_MAX_SOLICITS"]


def test_challenge_verified_signed_auth_sent_on_same_connection():
    ns = _relay_ns()
    r = FakeRelay(signer=_fixed_signer)
    _bind(
        r,
        ns,
        "_maybe_handle_challenge",
        "_answer_challenge",
        "_nip11_relay_pk",
        "_nip11_cached_doc",
        "_solicit_challenge",
    )
    _seed_nip11(r.url, {"pubkey": FIXED_PUB, "limits": {"auth_required": True}})
    notice = challenge_text(_challenge_event())
    assert r._maybe_handle_challenge(notice) is True
    auth = r.ws.frames_of("AUTH")
    assert len(auth) == 1
    ev = auth[0][1]
    # full relay-path byte-exactness against the spec vector
    assert ev["id"] == EXPECTED_AUTH_ID
    assert ev["sig"] == EXPECTED_AUTH_SIG
    assert ev["tags"] == [[RELAY_TAG, AUTH_URL], ["challenge", CHALLENGE_TOKEN]]
    assert r._auth_event_id == EXPECTED_AUTH_ID
    assert r._auth_inflight is True
    # the AUTH event verifies against the client pubkey on its own terms
    assert verify_event_sig(ev)


def test_auth_frame_challenge_answered():
    """NIP-42: a relay may carry the challenge event in an AUTH frame.
    The dict form (and its JSON-string form) must reach the same verified
    answer path as the NOTICE carrier."""
    ns = _relay_ns()
    r = FakeRelay(signer=_fixed_signer)
    _bind(
        r,
        ns,
        "_maybe_handle_auth_frame",
        "_answer_challenge",
        "_nip11_relay_pk",
        "_nip11_cached_doc",
    )
    _seed_nip11(r.url, {"pubkey": FIXED_PUB, "limits": {"auth_required": True}})
    assert r._maybe_handle_auth_frame(_challenge_event()) is True
    auth = r.ws.frames_of("AUTH")
    assert len(auth) == 1
    assert auth[0][1]["id"] == EXPECTED_AUTH_ID
    assert auth[0][1]["sig"] == EXPECTED_AUTH_SIG
    # JSON-string form (some relays stringify) takes the same path
    r2 = FakeRelay(signer=_fixed_signer)
    _bind(
        r2,
        ns,
        "_maybe_handle_auth_frame",
        "_answer_challenge",
        "_nip11_relay_pk",
        "_nip11_cached_doc",
    )
    _seed_nip11(r2.url, {"pubkey": FIXED_PUB})
    assert r2._maybe_handle_auth_frame(json.dumps(_challenge_event())) is True
    assert r2.ws.frames_of("AUTH")[0][1]["id"] == EXPECTED_AUTH_ID


def test_auth_frame_bare_token_answered_immediately():
    """GNOSTR-AUTH42 policy change (2026-12-18): an AUTH frame ON THIS
    SOCKET is itself the relay's demand — a bare token is answered at once,
    with NO prior auth-required CLOSED. buzz sends ["AUTH", <token>]
    up-front and closes the socket at 5 s (auth_timeout); gating the answer
    on a CLOSED first guaranteed that timeout on every connection. The
    spec §5 phishing guard is NOT relaxed: the reply binds
    ["relay", this url] + ["challenge", this token], is single-use, and
    validates only on the socket that issued the token. The UUID flavor
    (aggr.nostr.land, live probe 2026-12-10) is answered too — answering a
    demand is NIP-42-conformant; a relay that cannot validate its own
    token simply ignores it. Malformed frames (None, too-short strings)
    stay ignored."""
    ns = _relay_ns()
    r = FakeRelay(signer=_fixed_signer)
    _bind(
        r,
        ns,
        "_maybe_handle_auth_frame",
        "_answer_bare_token",
        "_answer_challenge",
        "_nip11_relay_pk",
        "_nip11_cached_doc",
    )
    assert r._maybe_handle_auth_frame("acc1642d-b5fd-400b-8078-c62ced1fce40") is True
    assert r._auth_upfront_token is True  # sticky relay knowledge
    assert len(r.ws.frames_of("AUTH")) == 1
    assert r._maybe_handle_auth_frame(None) is False
    assert r._maybe_handle_auth_frame("short") is False
    assert len(r.ws.frames_of("AUTH")) == 1  # malformed frames answer zero


def test_auth_frame_bare_token_answered_after_auth_required():
    """buzz (live probe 2026-12-15): after the relay demands auth-required,
    its AUTH frame carries a bare hex token; the client must answer with a
    kind-22242 event tagged [relay, challenge] on the same socket."""
    ns = _relay_ns()
    r = FakeRelay(signer=_fixed_signer)
    _bind(
        r,
        ns,
        "_maybe_handle_auth_frame",
        "_answer_bare_token",
        "_answer_challenge",
        "_nip11_relay_pk",
        "_nip11_cached_doc",
    )
    r._auth_required = True
    token = "0f8109a18ea46694a941543eb64b7d2b623ce84de74e873876d7bc26546b8f86"
    assert r._maybe_handle_auth_frame(token) is True
    auth = r.ws.frames_of("AUTH")
    assert len(auth) == 1
    ev = auth[0][1]
    assert ev["kind"] == 22242
    assert ["relay", r.url] in ev["tags"]
    assert ["challenge", token] in ev["tags"]
    # second frame while inflight: ignored (single in-flight AUTH)
    assert r._maybe_handle_auth_frame(token) is False
    assert len(r.ws.frames_of("AUTH")) == 1


def test_challenge_phishing_guard_drops_foreign_relay_key():
    """Spec §5 via the relay path: NIP-11 says the relay is pk A, the
    challenge is signed by pk B -> dropped, no AUTH frame."""
    ns = _relay_ns()
    r = FakeRelay(signer=_fixed_signer)
    _bind(
        r,
        ns,
        "_maybe_handle_challenge",
        "_answer_challenge",
        "_nip11_relay_pk",
        "_nip11_cached_doc",
    )
    _seed_nip11(r.url, {"pubkey": "b" * 64})
    notice = challenge_text(_challenge_event())
    assert r._maybe_handle_challenge(notice) is False
    assert r.ws.frames_of("AUTH") == []


def test_challenge_wrong_relay_tag_dropped_by_relay_path():
    ns = _relay_ns()
    r = FakeRelay(signer=_fixed_signer)
    _bind(
        r,
        ns,
        "_maybe_handle_challenge",
        "_answer_challenge",
        "_nip11_relay_pk",
        "_nip11_cached_doc",
    )
    ev = _challenge_event()
    ev["tags"][0][1] = "wss://evil.example"
    sign_event(ev, FIXED_PRIV)  # resign: internally valid, externally wrong
    assert r._maybe_handle_challenge(challenge_text(ev)) is False
    assert r.ws.frames_of("AUTH") == []


def test_auth_ok_replays_parked_events_and_reqs():
    ns = _relay_ns()
    r = FakeRelay(signer=_fixed_signer)
    _bind(
        r,
        ns,
        "_handle_auth_ok",
        "_fail_auth",
        "_remember_event",
        "_defer_event_for_auth",
        "_solicit_challenge",
    )
    ev = {
        "id": "e" * 64,
        "kind": 7,
        "content": "hi",
        "pubkey": FIXED_PUB,
        "created_at": FIXED_CLOCK,
        "tags": [],
        "sig": "00" * 64,
    }
    r._remember_event(ev)
    assert r._defer_event_for_auth(ev["id"]) is True
    r._auth_pending_reqs["glist"] = ({"kinds": [3]},)
    r._auth_inflight = True
    r._auth_event_id = EXPECTED_AUTH_ID
    r._handle_auth_ok(True, "")
    assert r._authenticated is True
    assert r._auth_required is False
    assert r.ws.frames_of("EVENT") == [["EVENT", ev]]  # §4 re-publish
    reqs = r.ws.frames_of("REQ")
    assert reqs and reqs[-1][1] == "glist"  # §4 re-REQ
    assert r.live_subs.get("glist") == ({"kinds": [3]},)  # replayable
    assert r._auth_pending_events == [] and r._auth_pending_reqs == {}


def test_auth_ok_rejected_surfaces_parked_subs():
    ns = _relay_ns()
    r = FakeRelay(signer=_fixed_signer)
    _bind(r, ns, "_handle_auth_ok", "_fail_auth")
    closed = []
    r.on_sub_closed = lambda *a, **k: closed.append(a)
    r._auth_inflight = True
    r._auth_pending_reqs["glist"] = ({"kinds": [3]},)
    r._handle_auth_ok(False, "auth-required: membership denied")
    assert r._authenticated is False
    assert closed and "membership denied" in closed[0][2]
    assert r._auth_pending_reqs == {}


def test_ok_auth_required_defers_event_when_auth_possible():
    ns = _relay_ns()
    r = FakeRelay(signer=_fixed_signer)
    _bind(
        r,
        ns,
        "_remember_event",
        "_defer_event_for_auth",
        "_solicit_challenge",
        "_nip11_auth_required",
        "_nip11_cached_doc",
        "_nip11_relay_pk",
        "publish",
    )
    ev = {
        "id": "f" * 64,
        "kind": 7,
        "content": "hi",
        "pubkey": FIXED_PUB,
        "created_at": FIXED_CLOCK,
        "tags": [],
        "sig": "00" * 64,
    }
    r.publish(ev)  # publish() remembers via _remember_event seam
    assert r._defer_event_for_auth(ev["id"]) is True
    assert r._auth_pending_events == [ev]
    assert r.ws.frames_of("REQ")  # challenge solicited
    # parked -> caller must NOT surface the failure; not parked -> honest on_ok
    assert r._defer_event_for_auth("z" * 64) is False


def test_defer_refused_without_signer():
    ns = _relay_ns()
    r = FakeRelay(signer=None)
    _bind(r, ns, "_remember_event", "_defer_event_for_auth")
    ev = {"id": "f" * 64}
    r._remember_event(ev)
    assert r._defer_event_for_auth(ev["id"]) is False
    assert r._auth_pending_events == []


def test_on_open_reset_preseeds_preauth_from_nip11_cache():
    """Spec OQ-b: cached NIP-11 limits.auth_required pre-warms the state
    machine — reset (on_open) solicits a challenge BEFORE the first REQ."""
    ns = _relay_ns()
    r = FakeRelay(signer=_fixed_signer)
    _bind(
        r,
        ns,
        "_reset_auth_state",
        "_nip11_auth_required",
        "_nip11_cached_doc",
        "_solicit_challenge",
    )
    assert r._solicit_challenge.__self__ is r
    _seed_nip11(r.url, {"pubkey": FIXED_PUB, "limits": {"auth_required": True}})
    r._reset_auth_state()
    assert r.ws.frames_of("REQ") == [["REQ", ns["AUTH_SOLICIT_SUB"], {"limit": 1}]]
    # and a NON-gated cached doc does not solicit
    r2 = FakeRelay(signer=_fixed_signer)
    _bind(
        r2,
        ns,
        "_reset_auth_state",
        "_nip11_auth_required",
        "_nip11_cached_doc",
        "_solicit_challenge",
    )
    _seed_nip11(r2.url, {"pubkey": FIXED_PUB, "software": "strfry"})
    r2._reset_auth_state()
    assert r2.ws.frames_of("REQ") == []


def test_routed_relays_keeps_authenticated_gated_relay():
    """Client gate: _auth_required alone stays skipped (Bug B); once THIS
    connection is authenticated the relay returns to the read set."""
    routed = _client_ns("_routed_relays")

    class FakeClient:
        all_relays = {}
        active_relays = {}

    class R:
        def __init__(self, auth_required, authenticated):
            self.url = "wss://gated.example"
            self._auth_required = auth_required
            self._authenticated = authenticated

    c = FakeClient()
    c.active_relays = {"wss://gated.example": R(True, False)}
    out = routed(c, "read")
    assert "wss://gated.example" not in out
    c.active_relays = {"wss://gated.example": R(True, True)}
    out = routed(c, "read")
    assert "wss://gated.example" in out
