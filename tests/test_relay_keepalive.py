"""relay-keepalive-v1 test vectors (spec docs/specs/relay-keepalive-v1.md §5).

V1 silent relay: half-open socket detected within interval+2*timeout, routed
into the issue-#26 backoff path WITHOUT resetting backoff. V2 ponging relay:
alive, pings flowing, no close. V3 NIP-11 clamp table (pure). V4 pongs must
not defeat the idle sweep. Plus a deterministic spy test pinning the §2.3
kwargs wiring and the §3.4 strikes guard.

Under conftest's plain-Mock gi, `class NostrRelay(GObject.Object)` evaluates
against a Mock base and the class body never runs (house quirk), so these
tests re-exec client.py once against a gi stub whose GObject.Object is a REAL
class and whose GLib.idle_add runs inline. The stub delegates every other
attribute to conftest's mock_gi so nothing else diverges. Real sockets, real
websocket-client (importorskip: CI installs it via requirements-dev.txt).
"""

import importlib.util
import os
import sys
import time

import pytest

import gnostr  # noqa: F401  (conftest has mocked gi; caches client.py's deps)
import gnostr.client  # noqa: F401  (deps cached before the live re-exec below)
from gnostr.util.connection_state import ConnectionState

from fake_relay_keepalive import PongFakeRelay, SilentFakeRelay

pytest.importorskip("websocket")

_HERE = os.path.dirname(os.path.abspath(__file__))
_CLIENT_PATH = os.path.normpath(os.path.join(_HERE, "..", "src", "gnostr", "client.py"))


def _build_live_client():
    """Re-exec client.py with a gi stub whose GObject.Object is a real class
    (so NostrRelay is a real class) and whose GLib.idle_add runs inline (the
    WS-thread callbacks marshal through it). Everything else delegates to
    conftest's mock_gi so sibling imports behave exactly as in the suite."""
    mock_gi_mod = sys.modules["gi"]
    mock_gi = sys.modules["gi.repository"]

    class _RealObject:
        def __init__(self, *a, **kw):
            pass

    class _GObjectStub:
        Object = _RealObject

        def __getattr__(self, name):
            return getattr(mock_gi.GObject, name)

    def _idle_add(func, *args):
        func(*args)
        return False

    class _GLibStub:
        def __getattr__(self, name):
            return getattr(mock_gi.GLib, name)

    gobject_stub, glib_stub = _GObjectStub(), _GLibStub()
    glib_stub.idle_add = _idle_add

    class _RepoStub:
        GObject = gobject_stub
        GLib = glib_stub

        def __getattr__(self, name):
            return getattr(mock_gi, name)

    repo = _RepoStub()

    class _GiStub:
        repository = repo
        require_version = staticmethod(lambda *a: None)

        def __getattr__(self, name):
            return getattr(mock_gi_mod, name)

    gi_stub = _GiStub()
    saved = {k: sys.modules[k] for k in ("gi", "gi.repository")}
    sys.modules["gi"] = gi_stub
    sys.modules["gi.repository"] = repo
    try:
        spec = importlib.util.spec_from_file_location(
            "gnostr_client_keepalive_live", _CLIENT_PATH
        )
        live = importlib.util.module_from_spec(spec)
        live.__package__ = "gnostr"
        sys.modules[spec.name] = live
        spec.loader.exec_module(live)
    finally:
        sys.modules["gi"] = saved["gi"]
        sys.modules["gi.repository"] = saved["gi.repository"]
    return live


LIVE = _build_live_client()


def _make_relay(url, statuses):
    return LIVE.NostrRelay(
        url,
        on_event=lambda ev: None,
        on_status=lambda u, s: statuses.append(s),
    )


# ---------------------------------------------------------------------------
# V1 — silent relay (half-open): detected in interval+2*timeout, backoff intact
# ---------------------------------------------------------------------------


def test_v1_silent_relay_detected_backoff_intact(monkeypatch):
    monkeypatch.setattr(LIVE, "RELAY_PING_INTERVAL_S", 2)
    monkeypatch.setattr(LIVE, "RELAY_PING_TIMEOUT_S", 1)
    fake = SilentFakeRelay()
    statuses = []
    r = _make_relay(fake.url, statuses)
    try:
        r.start()
        t0 = time.monotonic()
        deadline = t0 + 2 + 2 * 1 + 2.0
        # wait for CONNECTED first (start() connects on a thread), then for
        # the ping-timeout close.
        while time.monotonic() < deadline and not r.is_connected:
            time.sleep(0.02)
        assert r.is_connected
        while time.monotonic() < deadline and r.is_connected:
            time.sleep(0.05)
        dt = time.monotonic() - t0
        assert fake.pings_seen >= 1
        assert not r.is_connected
        assert 2.0 <= dt <= 5.0  # spec window: (interval, interval+2*timeout]
        assert statuses and statuses[-1] is ConnectionState.DISCONNECTED
        # I4: the missed-pong close must NOT reset backoff — it stays at (or
        # above) the start value and keeps doubling through restart().
        assert r._backoff >= LIVE.RECONNECT_BACKOFF_START
        # restart() inside the backoff window must not open a new socket.
        r._backoff = 8.0
        r._last_attempt = time.monotonic()
        pings_before = fake.pings_seen
        r.restart()
        time.sleep(0.3)
        assert fake.pings_seen == pings_before or not r.is_connected
    finally:
        if r.ws:
            r.ws.close()
        fake.close()


# ---------------------------------------------------------------------------
# V2 — ponging relay: stays connected, pings flowing, no close
# ---------------------------------------------------------------------------


def test_v2_ponging_relay_stays_connected(monkeypatch):
    monkeypatch.setattr(LIVE, "RELAY_PING_INTERVAL_S", 2)
    monkeypatch.setattr(LIVE, "RELAY_PING_TIMEOUT_S", 1)
    fake = PongFakeRelay()
    statuses = []
    r = _make_relay(fake.url, statuses)
    try:
        r.start()
        time.sleep(3 * 2 + 0.5)  # three intervals
        assert r.is_connected
        assert fake.pings_seen >= 2
        assert ConnectionState.DISCONNECTED not in statuses
    finally:
        if r.ws:
            r.ws.close()
        fake.close()


# ---------------------------------------------------------------------------
# V3 — NIP-11 clamp table (pure function, no sockets)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "idle,expected",
    [
        (None, (30, 10)),  # doc absent / field absent -> default
        (120, (60, 10)),  # 60 clamped at CEIL
        (40, (20, 10)),  # mid-range passthrough
        (10, (15, 10)),  # 5 clamped up to FLOOR
        (0, (30, 10)),  # ignored
        (-5, (30, 10)),  # ignored
        ("x", (30, 10)),  # ignored
    ],
)
def test_v3_nip11_clamp_table(idle, expected):
    doc = {"limitation": {"idle_timeout": idle}} if idle is not None else None
    assert LIVE.relay_ping_params(doc) == expected
    interval, timeout = LIVE.relay_ping_params(doc)
    assert interval > timeout > 0  # websocket-client hard invariant


@pytest.mark.parametrize(
    "doc",
    [
        {},
        {"limitation": {}},
        {"limitation": None},
        {"limitation": "junk"},
        "not-a-dict",
    ],
)
def test_v3_malformed_docs_fall_back_to_default(doc):
    assert LIVE.relay_ping_params(doc) == (30, 10)


# ---------------------------------------------------------------------------
# V4 — pongs must not defeat the idle sweep (invariant I3)
# ---------------------------------------------------------------------------


def test_v4_pongs_do_not_defeat_idle_parking(monkeypatch):
    monkeypatch.setattr(LIVE, "RELAY_PING_INTERVAL_S", 2)
    monkeypatch.setattr(LIVE, "RELAY_PING_TIMEOUT_S", 1)
    fake = PongFakeRelay()
    statuses = []
    r = _make_relay(fake.url, statuses)
    try:
        r.start()
        time.sleep(2.5)  # at least one ping+pong round-trip
        assert r.is_connected and fake.pings_seen >= 1
        # The library consumes pongs internally; _last_traffic (data frames
        # only) must be untouched — otherwise the 300 s sweep never fires.
        traffic = r._last_traffic
        time.sleep(2.5)
        assert fake.pings_seen >= 2
        assert r._last_traffic == traffic
        parked = r.close_if_idle(now=r._last_traffic + LIVE.IDLE_RELAY_TIMEOUT + 1)
        assert parked is True
        assert r._idle_closed
    finally:
        if r.ws:
            r.ws.close()
        fake.close()


# ---------------------------------------------------------------------------
# Wiring + strikes guard (deterministic spy; no timing)
# ---------------------------------------------------------------------------


class _SpyWS:
    """WebSocketApp stand-in: records run_forever kwargs and exposes the
    callbacks so the ping-timeout close sequence can be driven by hand."""

    instances = []

    def __init__(
        self, url, on_open=None, on_message=None, on_error=None, on_close=None
    ):
        self.rf_kwargs = None
        self.last_ping_tm = 0
        self.last_pong_tm = 0
        self._cb = {"error": on_error, "close": on_close}
        _SpyWS.instances.append(self)

    def run_forever(self, **kwargs):
        self.rf_kwargs = kwargs

    def close(self, **kwargs):
        pass

    def fire_ping_timeout(self):
        self.last_ping_tm = 100.0  # a ping went out, no pong ever came
        self._cb["error"](self, Exception("ping/pong timed out"))
        self._cb["close"](self, None, None)


def _ping_timeout_close(r, ws, ponged=False):
    ws.last_ping_tm = 100.0
    ws.last_pong_tm = 50.0 if ponged else 0
    ws._cb["error"](ws, Exception("ping/pong timed out"))
    ws._cb["close"](ws, None, None)


def test_keepalive_kwargs_wired_and_strikes_disable(monkeypatch):
    _SpyWS.instances.clear()
    monkeypatch.setattr(LIVE.websocket, "WebSocketApp", _SpyWS)
    monkeypatch.setattr(LIVE.proxy_settings, "socks_proxy_kwargs", lambda: {})
    statuses = []
    r = _make_relay("wss://relay.test", statuses)

    r.start()
    ws1 = _SpyWS.instances[-1]
    deadline = time.monotonic() + 2.0
    while ws1.rf_kwargs is None and time.monotonic() < deadline:
        time.sleep(0.005)
    # §2.3: keepalive rides the same run_forever kwargs dict, defaults 30/10.
    assert ws1.rf_kwargs == {"ping_interval": 30, "ping_timeout": 10}

    # Strike 1: never-ponged ping-timeout close.
    _ping_timeout_close(r, ws1)
    assert r._ping_strikes == 1 and not r._ping_disabled

    # Strike 2 (consecutive): keepalive disables for this relay object.
    r.start()
    ws2 = _SpyWS.instances[-1]
    _ping_timeout_close(r, ws2)
    assert r._ping_strikes == 2 and r._ping_disabled

    # Next start: no ping kwargs at all (pre-spec behavior restored).
    r.start()
    assert "ping_interval" not in _SpyWS.instances[-1].rf_kwargs

    # A ponged ping-timeout close RESETS the streak (not "consecutive").
    r._ping_disabled = False
    r._ping_strikes = 1
    r.start()
    _ping_timeout_close(r, _SpyWS.instances[-1], ponged=True)
    assert r._ping_strikes == 0


def test_keepalive_params_flow_through_nip11_cache(monkeypatch):
    # §2.2: a cached NIP-11 doc with limitation.idle_timeout steers the kwargs
    # through the cache-only seam (groups.peek_nip11) — no network fetch on
    # the connect path (I6).
    _SpyWS.instances.clear()
    monkeypatch.setattr(LIVE.websocket, "WebSocketApp", _SpyWS)
    monkeypatch.setattr(LIVE.proxy_settings, "socks_proxy_kwargs", lambda: {})
    import gnostr.groups

    monkeypatch.setattr(
        gnostr.groups,
        "peek_nip11",
        lambda url: ({"limitation": {"idle_timeout": 40}}, None),
    )
    r = _make_relay("wss://relay.test", [])
    r.start()
    ws = _SpyWS.instances[-1]
    deadline = time.monotonic() + 2.0
    while ws.rf_kwargs is None and time.monotonic() < deadline:
        time.sleep(0.005)
    assert ws.rf_kwargs == {"ping_interval": 20, "ping_timeout": 10}
