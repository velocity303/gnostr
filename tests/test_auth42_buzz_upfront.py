"""GNOSTR-AUTH42: buzz-style UP-FRONT bare-token NIP-42 auth (live forensics
2026-12-18, probe_buzz2/3).

buzz (wss://buzz.livingonlinux.tech, crates/buzz-relay/src/connection.rs)
sends ["AUTH", <64-hex token>] unasked at socket open (AuthState::Pending
seeded at connect) and closes the socket 5 s later if no signed kind-22242
arrives (AUTH_TIMEOUT_SECS=5 -> the auth_timeout flood). It also races its
CLOSED "auth-required: not authenticated" ahead of the OK for an AUTH we
already answered, because REQs leave while the ack is in flight.

This file pins the client behavior that fixes both:
  1. an AUTH frame on this socket IS the demand — answer immediately;
  2. a CLOSED arriving while an AUTH is in flight PARKS the sub (no second
     solicit, no subscribe-failed) — _handle_auth_ok re-REQs it;
  3. sticky relay knowledge (_auth_upfront_token): later connections gate
     the REQ burst behind the token (bounded by AUTH_GATE_GRACE_S) instead
     of soliciting with a REQ buzz would bounce;
  4. per-relay AUTH identity (set_relay_auth_key) defaults to the active
     account signer.

Harness: tier-1 ast-extract (gnostr-testing-harness pattern) — no gi.
"""

import ast
import json
import os
import sys
import textwrap
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import gnostr  # noqa: E402
from gnostr import nostr_utils  # noqa: E402
from gnostr.zaps.request import verify_event_sig  # noqa: E402  (BIP-340 verifier)

CLIENT_PATH = os.path.join(
    os.path.dirname(__file__), "..", "src", "gnostr", "client.py"
)
_SOURCE = open(CLIENT_PATH).read()

AUTH_URL = "wss://buzz.livingonlinux.tech"
FIXED_PRIV = "a" * 64
FIXED_PUB = nostr_utils.get_public_key(FIXED_PRIV)
BUZZ_TOKEN = "0f8109a18ea46694a941543eb64b7d2b623ce84de74e873876d7bc26546b8f86"


def _exec_fn(fn, ns, fname):
    text = textwrap.dedent(ast.get_source_segment(_SOURCE, fn))
    exec(compile(text, f"<extract:{fname}>", "exec"), ns)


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
        "AUTH_GATE_GRACE_S": client_mod.AUTH_GATE_GRACE_S,
        "AUTH_GATE_WAIT_S": client_mod.AUTH_GATE_WAIT_S,
    }
    cls = next(
        n
        for n in ast.parse(_SOURCE).body
        if isinstance(n, ast.ClassDef) and n.name == "NostrRelay"
    )
    methods = {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}
    for fname in (
        "_nip11_cached_doc",
        "_nip11_relay_pk",
        "_nip11_auth_required",
        "_solicit_challenge",
        "_maybe_handle_auth_frame",
        "_answer_bare_token",
        "_answer_challenge",
        "_remember_event",
        "_defer_event_for_auth",
        "_handle_auth_ok",
        "_fail_auth",
        "_reset_auth_state",
        "_arm_auth_gate",
        "_auth_gate_wait",
        "handle_sub_closed",
    ):
        _exec_fn(methods[fname], ns, fname)
    return ns


def _client_ns(name):
    """Extract a NostrClient method into a bare function namespace."""
    ns = {"gnostr": gnostr, "json": json, "time": time}
    tree = ast.parse(_SOURCE)
    for n in tree.body:
        cands = [n]
        if isinstance(n, ast.ClassDef):
            cands = list(n.body)
        for fn in cands:
            if isinstance(fn, ast.FunctionDef) and fn.name == name:
                _exec_fn(fn, ns, name)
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
    """Minimal NostrRelay surface the buzz-flavor auth machine touches."""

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
        # GNOSTR-AUTH42 fields
        self._auth_upfront_token = False
        self._auth_gate_until = 0.0

    def _base_of_sid(self, sid):
        return sid.split("#")[0]

    def _enqueue(self, sid, filters):
        self.ws.send(json.dumps(["REQ", sid, *filters]))


def _fixed_signer(unsigned):
    ev = dict(unsigned)
    ev.setdefault("pubkey", FIXED_PUB)
    ev["created_at"] = int(time.time())
    return nostr_utils.sign_event(ev, FIXED_PRIV)


def _bind(r, ns, *names):
    for name in names:
        setattr(r, name, ns[name].__get__(r))
    return r


BUZZ_METHODS = (
    "_maybe_handle_auth_frame",
    "_answer_bare_token",
    "_answer_challenge",
    "_handle_auth_ok",
    "_fail_auth",
    "_reset_auth_state",
    "_solicit_challenge",
    "_nip11_auth_required",
    "_nip11_cached_doc",
    "_nip11_relay_pk",
    "_arm_auth_gate",
    "_auth_gate_wait",
    "handle_sub_closed",
)


def _buzz_relay(ns, signer=_fixed_signer):
    return _bind(FakeRelay(signer=signer), ns, *BUZZ_METHODS)


# ==================== 1. up-front token answered immediately ================


def test_upfront_token_answered_without_any_closed():
    """The core fix: buzz's AUTH frame arrives BEFORE any CLOSED/OK. The
    old _auth_required gate ignored it -> guaranteed auth_timeout. Now the
    frame itself is the demand: a kind-22242 bound to this relay+token
    goes out immediately, and the relay is marked sticky-upfront."""
    ns = _relay_ns()
    r = _buzz_relay(ns)
    assert r._maybe_handle_auth_frame(BUZZ_TOKEN) is True
    assert r._auth_upfront_token is True
    auth = r.ws.frames_of("AUTH")
    assert len(auth) == 1
    ev = auth[0][1]
    assert ev["kind"] == 22242
    assert ["relay", r.url] in ev["tags"]
    assert ["challenge", BUZZ_TOKEN] in ev["tags"]
    assert verify_event_sig(ev)
    assert r._auth_inflight is True
    assert r._auth_event_id == ev["id"]
    # single-use: a repeat frame while inflight answers nothing
    assert r._maybe_handle_auth_frame(BUZZ_TOKEN) is False
    assert len(r.ws.frames_of("AUTH")) == 1


def test_upfront_handshake_ok_replays_parked_sub():
    """Full buzz walk: token -> AUTH -> OK true -> parked sub re-REQs on
    the same socket, auth state settles, gate releases."""
    ns = _relay_ns()
    r = _buzz_relay(ns)
    r._maybe_handle_auth_frame(BUZZ_TOKEN)
    r._auth_pending_reqs["timeline"] = ({"kinds": [1], "limit": 5},)
    r._handle_auth_ok(True, "")
    assert r._authenticated is True
    assert r._auth_gate_until == 0.0
    reqs = r.ws.frames_of("REQ")
    assert reqs and reqs[-1][1] == "timeline"
    assert r._auth_pending_reqs == {}


# ================= 2. CLOSED race while AUTH in flight =====================


def test_closed_race_while_inflight_parks_without_solicit():
    """buzz races CLOSED 'auth-required' ahead of the OK for an AUTH we
    already answered. The sub must PARK (not fail, not re-solicit):
    _handle_auth_ok re-REQs it on this socket."""
    ns = _relay_ns()
    r = _buzz_relay(ns)
    r._maybe_handle_auth_frame(BUZZ_TOKEN)  # AUTH answered, OK pending
    notified = []
    r.on_sub_closed = lambda *a, **k: notified.append(a)
    r.live_subs["timeline"] = ({"kinds": [1]},)
    dropped = r.handle_sub_closed("timeline", "auth-required: not authenticated")
    assert dropped is False
    assert r._auth_pending_reqs.get("timeline") == ({"kinds": [1]},)
    assert notified == []  # honest failure suppressed: retry is in flight
    # exactly one REQ total: the AUTH answer did not solicit, and the
    # CLOSED did not solicit a second challenge
    assert r.ws.frames_of("REQ") == []
    # and the parked sub rides the OK
    r._handle_auth_ok(True, "")
    reqs = r.ws.frames_of("REQ")
    assert reqs and reqs[-1][1] == "timeline"


def test_closed_auth_required_without_inflight_still_solicits():
    """Regression: the standard solicitation path (no AUTH in flight) is
    unchanged — CLOSED alone parks AND solicits a challenge."""
    ns = _relay_ns()
    r = _buzz_relay(ns)
    r.live_subs["glist"] = ({"kinds": [3]},)
    r.handle_sub_closed("glist", "auth-required: private group")
    assert r._auth_pending_reqs.get("glist") == ({"kinds": [3]},)
    reqs = r.ws.frames_of("REQ")
    assert len(reqs) == 1 and reqs[0][1] == ns["AUTH_SOLICIT_SUB"]


# ======================= 3. REQ gate (sticky knowledge) =====================


def test_gate_holds_until_auth_settles():
    ns = _relay_ns()
    r = _buzz_relay(ns)
    r._auth_upfront_token = True
    r._arm_auth_gate()
    assert r._auth_gate_until > time.monotonic()
    assert r._auth_gate_wait() == ns["AUTH_GATE_WAIT_S"]
    # auth settles -> gate releases immediately
    r._authenticated = True
    assert r._auth_gate_wait() == 0.0
    assert r._auth_gate_until == 0.0


def test_gate_expires_and_never_wedges():
    ns = _relay_ns()
    r = _buzz_relay(ns)
    r._auth_upfront_token = True
    r._arm_auth_gate()
    r._auth_gate_until = time.monotonic() + 0.05  # shrink the window
    time.sleep(0.08)
    assert r._auth_gate_wait() == 0.0  # expired: REQs flow, no wedge
    assert r._auth_gate_until == 0.0


def test_gate_releases_without_signer():
    """No key = no AUTH possible: the gate must not hold the queue (the
    honest subscribe-failed / Bug B skip path stands)."""
    ns = _relay_ns()
    r = _buzz_relay(ns, signer=None)
    r._auth_upfront_token = True
    r._arm_auth_gate()
    assert r._auth_gate_wait() == 0.0


def test_reset_auth_state_upfront_arms_gate_without_solicit():
    """On a known buzz-flavor relay a reconnect must NOT solicit with an
    empty REQ (buzz bounces it and it burns AUTH_MAX_SOLICITS): the gate
    arms and the socket's own token does the demanding."""
    ns = _relay_ns()
    r = _buzz_relay(ns)
    r._auth_upfront_token = True
    r._reset_auth_state()
    assert r.ws.frames_of("REQ") == []  # no solicit fired
    assert r._auth_gate_until > time.monotonic()
    # a NON-upfront gated relay still solicits on reset (regression)
    r2 = _buzz_relay(ns)
    r2._auth_required = True
    r2._reset_auth_state()
    assert r2.ws.frames_of("REQ") == [["REQ", ns["AUTH_SOLICIT_SUB"], {"limit": 1}]]


def test_reconnect_reauths_with_fresh_token():
    """Scope 3 (re-auth on reconnect): connection 1 authenticates; the
    reconnect resets per-connection state, the new socket's fresh token is
    answered once — no token reuse, no AUTH storm."""
    ns = _relay_ns()
    r = _buzz_relay(ns)
    r._maybe_handle_auth_frame(BUZZ_TOKEN)
    r._handle_auth_ok(True, "")
    assert r._authenticated is True
    # reconnect: on_open resets state (upfront flavor -> gate, no solicit)
    r._reset_auth_state()
    assert r._authenticated is False
    assert r.ws.frames_of("REQ") == []
    token2 = "b" * 64
    assert r._maybe_handle_auth_frame(token2) is True
    auth = r.ws.frames_of("AUTH")
    assert len(auth) == 2  # one per connection, never more
    assert ["challenge", token2] in auth[1][1]["tags"]
    assert ["challenge", BUZZ_TOKEN] not in auth[1][1]["tags"]


def test_fail_auth_clears_gate_and_surfaces_parked():
    ns = _relay_ns()
    r = _buzz_relay(ns)
    r._auth_upfront_token = True
    r._arm_auth_gate()
    closed = []
    r.on_sub_closed = lambda *a, **k: closed.append(a)
    r._maybe_handle_auth_frame(BUZZ_TOKEN)
    r._auth_pending_reqs["timeline"] = ({"kinds": [1]},)
    r._handle_auth_ok(False, "auth-required: membership denied")
    assert r._authenticated is False
    assert r._auth_gate_until == 0.0  # queued REQs flow and fail honestly
    assert closed and closed[0][1] == "timeline"
    assert r._auth_pending_reqs == {}


# ==================== 4. per-relay AUTH identity (scope 2) =================


def test_relay_auth_signer_defaults_to_account_funnel():
    set_key = _client_ns("set_relay_auth_key")
    signer_for = _client_ns("_relay_auth_signer")

    class C:
        _relay_auth_signer = None  # bound below
        _sign = "ACCOUNT"

    c = C()
    c._relay_auth_signer = signer_for.__get__(c)
    c.set_relay_auth_key = set_key.__get__(c)
    assert c._relay_auth_signer(AUTH_URL) == "ACCOUNT"  # default: _sign
    with pytest.raises(ValueError):
        c.set_relay_auth_key(AUTH_URL, "not-a-key")
    other = "b" * 64
    c.set_relay_auth_key(AUTH_URL, other)
    s = c._relay_auth_signer(AUTH_URL)
    assert s is not None and s != "ACCOUNT"
    ev = s({"kind": 22242, "content": "", "tags": [], "created_at": 1700000000})
    assert ev["pubkey"] == nostr_utils.get_public_key(other)
    assert verify_event_sig(ev)
    # clearing restores the account funnel
    c.set_relay_auth_key(AUTH_URL, None)
    assert c._relay_auth_signer(AUTH_URL) == "ACCOUNT"
