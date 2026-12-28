"""FREEZE-LEGION: idle relay parking must never block the main thread.

websocket-client's WebSocket.close() defaults to timeout=3: after sending
our close frame it sets a socket timeout and recv()s for the server's
reply for up to 3 s (pinned 1.9.0 _core.py: settimeout(timeout) then a
recv_frame loop). check_connections runs from a GLib timeout on the GTK
main thread and sweeps EVERY idle relay in one pass, so a fleet of
half-open relays (dead Tor circuit: TLS socket, no pending data) froze the
Legion UI for 13 s+ — three identical STALL dumps, one continuous block.

Contract: close_if_idle (and NostrRelay.close) call ws.close(timeout=0).
The close frame still goes out (relays free the slot cleanly) but the
reply of a connection we are discarding is never awaited.

Harness: REAL websocket.WebSocketApp + WebSocket over a socketpair whose
peer never answers — the exact "half-open relay" shape from the stack
trace. NostrRelay methods are ast-extracted from client.py and bound to a
fake self (house pattern from test_relay_usage_economy.py; the conftest gi
mocks make the imported class a Mock).
"""

import ast
import inspect
import os
import socket
import time
import types

import websocket

_HERE = os.path.dirname(os.path.abspath(__file__))
_CLIENT_PATH = os.path.normpath(os.path.join(_HERE, "..", "src", "gnostr", "client.py"))

IDLE_RELAY_TIMEOUT = 300.0


def _extract(method_name):
    """Extract a real NostrRelay method from client.py source."""
    src = open(_CLIENT_PATH, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "NostrRelay"
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    ns = {"time": time, "IDLE_RELAY_TIMEOUT": IDLE_RELAY_TIMEOUT}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), _CLIENT_PATH, "exec"), ns)
    return ns[method_name]


def _dead_peer_app():
    """Real WebSocketApp on a socket whose peer accepts but never answers
    (half-open relay: our frames write fine, recv sees nothing)."""
    srv, cli = socket.socketpair()
    ws = websocket.WebSocket()
    ws.sock = cli
    ws.connected = True
    app = websocket.WebSocketApp("wss://relay.invalid")
    app.sock = ws
    return srv, app


def _parked_self(app):
    """Fake relay self: connected, idle past the timeout, no live subs."""
    return types.SimpleNamespace(
        is_connected=True,
        _idle_closed=False,
        live_subs={},
        _last_traffic=time.monotonic() - IDLE_RELAY_TIMEOUT - 1,
        ws=app,
    )


def test_close_if_idle_never_waits_for_the_close_reply():
    """Acceptance vector: a socket that never answers the close frame must
    not delay close_if_idle — the main thread returns immediately."""
    srv, app = _dead_peer_app()
    try:
        relay = _parked_self(app)
        t0 = time.monotonic()
        assert _extract("close_if_idle").__get__(relay)() is True
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5, f"close_if_idle blocked the main thread {elapsed:.2f} s"
        assert relay._idle_closed
    finally:
        srv.close()


def test_close_frame_still_sent_and_socket_freed():
    """timeout=0 keeps protocol hygiene: the close frame (opcode 0x88)
    reaches the peer and our socket is fully closed (peer sees EOF)."""
    srv, app = _dead_peer_app()
    try:
        relay = _parked_self(app)
        _extract("close_if_idle").__get__(relay)()
        srv.settimeout(1)
        first = srv.recv(64)
        assert first and first[0] == 0x88, "close frame never sent"
        assert srv.recv(64) == b"", "our socket was not closed"
    finally:
        srv.close()


def test_library_default_would_block_negative_control():
    """Negative control: the harness really exercises the recv-wait. With
    the library's own wait (timeout=1 here instead of the default 3, to
    keep the suite fast) the same dead peer makes close() sit in recv_frame
    for the full duration — that is exactly what froze the Legion UI."""
    default = inspect.signature(websocket.WebSocket.close).parameters["timeout"].default
    assert default == 3, f"websocket-client close() default changed: {default}"
    srv, cli = socket.socketpair()
    ws = websocket.WebSocket()
    ws.sock = cli
    ws.connected = True
    try:
        t0 = time.monotonic()
        ws.close(timeout=1)
        elapsed = time.monotonic() - t0
        assert elapsed >= 0.9, "recv-wait not exercised — harness is lying"
    finally:
        srv.close()


def test_relay_close_also_never_waits():
    """NostrRelay.close() (relay removal, Tor-DOWN onion teardown,
    shutdown — all main-thread) carries the same contract."""
    srv, app = _dead_peer_app()
    try:
        relay = types.SimpleNamespace(ws=app)
        t0 = time.monotonic()
        _extract("close").__get__(relay)()
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5, f"NostrRelay.close blocked {elapsed:.2f} s"
        assert app.sock is None
    finally:
        srv.close()
