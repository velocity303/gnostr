"""Raw-socket fake relays for relay-keepalive-v1 (spec §5). Stdlib only.

SilentFakeRelay completes the WS handshake, counts incoming ping frames, and
NEVER pongs — the half-open simulation. PongFakeRelay answers every ping with
an UNMASKED pong (RFC 6455 §5.1: server frames must never be masked;
websocket-client drops masked server frames, which would fake a false V1).
"""

import base64
import hashlib
import socket
import threading

_WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"  # RFC 6455 §1.3


class _FakeRelay:
    """Minimal RFC 6455 server: handshake + control-frame decode on one
    accepted connection. pong=False models a half-open peer (pings vanish);
    pong=True answers each ping with the same payload, unmasked."""

    pong = False

    def __init__(self):
        self.pings_seen = 0
        self.pongs_sent = 0
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    @property
    def url(self):
        return f"ws://127.0.0.1:{self.port}"

    def _serve(self):
        self.sock.listen(1)
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return
        buf = b""
        while not self._stop.is_set():
            try:
                data = conn.recv(4096)
            except OSError:
                break
            if not data:
                break
            buf += data
            if b"\r\n\r\n" in buf:  # handshake request complete -> answer 101
                head = buf.split(b"\r\n\r\n", 1)[0].decode("latin-1")
                key = ""
                for line in head.split("\r\n"):
                    if line.lower().startswith("sec-websocket-key:"):
                        key = line.split(":", 1)[1].strip()
                accept = base64.b64encode(
                    hashlib.sha1((key + _WS_MAGIC).encode()).digest()
                ).decode()
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode()
                )
                break
        while not self._stop.is_set():
            frame = self._read_frame(conn)
            if frame is None:
                break
            opcode, payload = frame
            if opcode == 0x9:  # ping
                self.pings_seen += 1
                if self.pong:
                    self._send_frame(conn, 0xA, payload)
                    self.pongs_sent += 1
            elif opcode == 0x8:  # close
                break
        try:
            conn.close()
        except OSError:
            pass

    @staticmethod
    def _read_frame(conn):
        try:
            hdr = conn.recv(2)
            if len(hdr) < 2:
                return None
            opcode, ln = hdr[0] & 0xF, hdr[1] & 0x7F
            if ln == 126:
                ln = int.from_bytes(conn.recv(2), "big")
            elif ln == 127:
                ln = int.from_bytes(conn.recv(8), "big")
            mask = conn.recv(4)
            payload = conn.recv(ln) if ln else b""
        except OSError:
            return None
        if len(mask) == 4:  # client frames are masked
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return opcode, payload

    @staticmethod
    def _send_frame(conn, opcode, payload):
        # server -> client frames are NEVER masked (RFC 6455 §5.1)
        conn.sendall(bytes([0x80 | opcode, len(payload)]) + payload)

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


class SilentFakeRelay(_FakeRelay):
    """Counts pings, never pongs (the half-open simulation)."""

    pong = False


class PongFakeRelay(_FakeRelay):
    """Answers every ping with an unmasked pong of the same payload."""

    pong = True
