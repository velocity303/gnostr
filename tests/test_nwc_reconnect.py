"""GNOSTR-NWC-RECONNECT: stale-socket self-heal tests.

Live repro (blade17, 2026-12-18): the NWC relay dropped the idle websocket
after ~12 h; the next zap died with toast 'Zap failed: Connection is already
closed' while Settings still showed the green connected dot. Contract under
test: a relay close clears _connected immediately, the next call reconnects
transparently, a send that races the close retries once on a fresh socket,
the default transport asks for ping keepalive, and send failures are logged.
"""

import logging
import os
import sys
import time

import pytest

from gnostr.wallet.nwc import (
    NWC_PING_INTERVAL_S,
    NWC_PING_TIMEOUT_S,
    NWCBackend,
    _WsTransport,
    _is_connection_closed,
)

from test_nwc_backend import FakeWallet  # shared fake wallet service

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


@pytest.fixture
def vectors():
    import json

    with open(os.path.join(FIXTURES, "zap_test_vectors.json")) as f:
        return json.load(f)


class DeadSocketError(Exception):
    """Same name/message websocket-client raises on send over a dead
    socket (WebSocketConnectionClosedException: 'Connection is already
    closed.')."""


class DroppableWallet:
    """FakeWallet whose handed-out transports can be 'dropped by the relay':
    sends raise the websocket-client dead-socket error and the on_closed
    callback fires, exactly like a real idle-timeout close."""

    def __init__(self, vectors, **kw):
        self.inner = FakeWallet(vectors, **kw)
        self.transports = []
        self.kill_new_transports = False  # every NEW socket starts dead

    def transport_factory(self, url, on_event, on_connected, on_closed=None):
        responder = self.inner.transport_factory(url, on_event, on_connected)
        start_dead = self.kill_new_transports

        class T:
            def __init__(self):
                self.alive = not start_dead

            def start(self):
                if on_connected:
                    on_connected()

            def send(self, payload):
                if not self.alive:
                    raise DeadSocketError("Connection is already closed.")
                responder.send(payload)

            def close(self):
                responder.close()

            def simulate_relay_close(self):
                """What the relay does after hours idle: socket dies AND
                the websocket on_close callback fires."""
                self.alive = False
                if on_closed:
                    on_closed()

        t = T()
        self.transports.append(t)
        return t


def _backend(vectors, wallet):
    be = NWCBackend(
        vectors["v4_nwc_uri"],
        transport_factory=wallet.transport_factory,
        timeout_s=2.0,
    )
    be._encryption = "nip44"
    be._capabilities = ["pay_invoice", "lookup_invoice", "get_balance"]
    return be


def _bolt11(vectors):
    return vectors["bolt11_hrp_21000_sats"] + "1q" + "0" * 500


# -- scope 1: relay close clears state immediately ---------------------------


def test_relay_close_clears_connected_and_notifies(vectors):
    wallet = DroppableWallet(vectors)
    be = _backend(vectors, wallet)
    be.connect()
    assert be.is_connected
    seen = []
    be.add_status_listener(seen.append)
    wallet.transports[0].simulate_relay_close()
    assert not be._connected.is_set()
    assert not be.is_connected
    assert seen == [False]


def test_stale_close_from_superseded_transport_ignored(vectors):
    wallet = DroppableWallet(vectors)
    be = _backend(vectors, wallet)
    be.connect()
    wallet.transports[0].simulate_relay_close()
    be.connect()  # rebuilds: transports[1] is the live socket
    assert be.is_connected
    # late close callback from the OLD socket must not kill the new one
    wallet.transports[0].simulate_relay_close()
    assert be.is_connected


# -- acceptance: next pay after a relay close auto-reconnects -----------------


def test_pay_after_relay_close_auto_reconnects(vectors):
    wallet = DroppableWallet(vectors)
    be = _backend(vectors, wallet)
    be.connect()
    wallet.transports[0].simulate_relay_close()  # the blade17 moment
    result = be.pay_invoice(_bolt11(vectors))
    assert result["preimage"] == "ab" * 32
    assert wallet.inner.paid == [_bolt11(vectors)]
    assert be.is_connected
    assert len(wallet.transports) == 2  # a fresh transport was built


# -- scope 2: send racing the close self-heals with one retry -----------------


def test_send_on_dead_socket_retries_once_and_succeeds(vectors, caplog):
    wallet = DroppableWallet(vectors)
    be = _backend(vectors, wallet)
    be.connect()
    # socket dies WITHOUT the close callback having fired yet — the race
    # window on_close alone cannot cover; send() must raise like the real
    # websocket-client does.
    wallet.transports[0].alive = False
    with caplog.at_level(logging.WARNING, logger="gnostr.wallet.nwc"):
        result = be.pay_invoice(_bolt11(vectors))
    assert result["preimage"] == "ab" * 32
    assert be.is_connected
    assert len(wallet.transports) == 2
    # scope 5: the send failure is journaled, not just toasted
    assert any("NWC send failed" in r.getMessage() for r in caplog.records)


def test_send_failure_surfaces_only_after_retry_fails(vectors):
    wallet = DroppableWallet(vectors)
    be = _backend(vectors, wallet)
    be.connect()
    wallet.transports[0].alive = False
    wallet.kill_new_transports = True  # the retry socket is dead too
    with pytest.raises(DeadSocketError):
        be.get_balance()
    # the error surfaces only after the single retry — and it is journaled
    assert len(wallet.transports) == 2


# -- scope 3: keepalive kwargs on the real transport ---------------------------


def test_keepalive_kwargs_present(monkeypatch):
    import types

    captured = {}

    class FakeWSApp:
        def __init__(self, url, **handlers):
            captured["handlers"] = handlers

        def run_forever(self, **kw):
            captured["kw"] = kw

        def close(self):
            pass

    fake = types.ModuleType("websocket")
    fake.WebSocketApp = FakeWSApp
    monkeypatch.setitem(sys.modules, "websocket", fake)
    from gnostr import proxy_settings

    monkeypatch.setattr(
        proxy_settings, "socks_proxy_kwargs", lambda: {"http_proxy_host": "x"}
    )

    t = _WsTransport("wss://relay.test", lambda e: None)
    t.start()
    deadline = time.time() + 5
    while "kw" not in captured and time.time() < deadline:
        time.sleep(0.01)
    assert captured["kw"]["ping_interval"] == NWC_PING_INTERVAL_S
    assert captured["kw"]["ping_timeout"] == NWC_PING_TIMEOUT_S
    assert captured["kw"]["http_proxy_host"] == "x"  # proxy kwargs survive
    # scope 1: close/error handlers are registered on the socket
    assert captured["handlers"]["on_close"] is not None
    assert captured["handlers"]["on_error"] is not None


# -- dead-socket detector -------------------------------------------------------


def test_is_connection_closed_detector():
    assert _is_connection_closed(DeadSocketError("Connection is already closed."))
    assert _is_connection_closed(OSError("Broken pipe"))
    assert not _is_connection_closed(ValueError("bad json"))
    assert not _is_connection_closed(RuntimeError("wallet busy"))


# -- status listener lifecycle ----------------------------------------------------


def test_status_listener_roundtrip(vectors):
    wallet = DroppableWallet(vectors)
    be = _backend(vectors, wallet)
    seen = []
    cb = be.add_status_listener(seen.append)
    be.connect()
    wallet.transports[0].simulate_relay_close()
    be.connect()  # rebuild -> transports[1]
    be.remove_status_listener(cb)
    wallet.transports[1].simulate_relay_close()
    # connect/close transitions delivered before removal only
    assert seen == [True, False, True]
