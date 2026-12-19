# GNOSTR-KEEPALIVE — WS ping keepalive + fast dead-socket detection (relay-keepalive-v1)

Author: miku (researcher)
Status: Draft — spec only, no implementation in this branch
Base: main @ 4a0c89c · Branch: `docs/relay-keepalive`
Foundation: PR #168 (NWC keepalive 30/10, merged), issue #26 (randomized
exponential reconnect backoff + idle parking), `relay_sentinel.py`
(NIP-11 capability cache, `LIMIT_FIELDS` incl. `idle_timeout` passthrough)

---

## 0. Problem and honest evidence statement

`NostrRelay` (src/gnostr/client.py) opens relay sockets with **no WebSocket
control-frame keepalive** (grep: no `ping`/`pong` in the relay path; only
`wallet/nwc.py` has it). Consequence on flaky mobile networks (Librem 5 on
LTE):

1. A half-open socket (carrier NAT dropped the mapping, phone slept, TLS
   session silently dead) keeps `is_connected == True`.
2. The 300 s `check_connections` sweep only restarts relays whose
   `is_connected` is already `False` — **it can never notice a half-open
   socket**. The green dot lies indefinitely.
3. Inbound events silently stop. The failure surfaces only when the next
   send (REQ/publish) errors — which for a passive reader may be minutes
   or never.

**Evidence caveat (stated per parent t_d37d9a73):** the load-bearing
evidence is the NWC incident (t_ec2e6e8b: stale socket after phone sleep,
green dot lying, payments queued into a dead socket — fixed there with
`ping_interval=30, ping_timeout=10`, PR #168). Current device logs
(/tmp/err1.txt, /tmp/err2.txt) show threads parked in `select` inside
`run_forever` (stall dumps) but contain **no explicit relay reconnect-churn
lines**; the FLX1 churn claim is indirect. This spec fixes a failure class
proven on the sibling socket, not one with a captured relay-path trace.

---

## 1. Mechanism (verified against websocket-client 1.9.2 source)

All facts below were read from the installed library (`websocket/_app.py`,
`websocket/_dispatcher.py`), version 1.9.2 locally / 1.9.0 pinned in the
Flatpak manifest — same API surface.

1. **`run_forever(ping_interval=N, ping_timeout=M)` starts a dedicated
   daemon ping thread** (`_start_ping_thread`, `_app.py:242-255`) that
   writes a masked ping frame (`sock.ping(payload)`) every `N` seconds,
   independent of data traffic. **The UI thread never touches the socket
   for keepalive.**
2. **Half-open detection works because the read loop polls.** The
   dispatcher selects on the socket with `timeout=ping_timeout`
   (`_dispatcher.py:72-84` for plain, `:97-127` for SSL — all gnostr relays
   are `wss://`), and calls `check()` on every loop iteration even when no
   frame arrives. `check()` raises
   `WebSocketTimeoutException("ping/pong timed out")` when
   `now - last_ping > ping_timeout` and no pong arrived after that ping
   (`_app.py:503-523`).
3. **The exception routes into the existing disconnect path**:
   `handleDisconnect` → `on_error(e)` → teardown → `on_close`. gnostr's
   `on_err` sets `is_connected=False` + WARNING status; `on_close` then
   emits DISCONNECTED (unless `_idle_closed`).
4. **Hard validation**: `run_forever` raises `WebSocketException` unless
   `ping_interval >= 0`, `ping_timeout > 0` (when set), and
   **`ping_interval > ping_timeout`** (`_app.py:341-346`). The parameter
   clamp in §2 must guarantee this invariant.
5. **Pongs are consumed inside the library** (`last_pong_tm` updated; the
   pong frame is never delivered to `on_message`). Therefore pong frames
   **do not** refresh `NostrRelay._last_traffic`, and the issue-#26 idle
   parking semantics are unchanged by this spec (invariant I3, §4).
6. **Detection window** (worst case): first ping at `t=interval`; the
   `check()` poll granularity is `timeout`; detection lands in
   `(interval + timeout, interval + 2·timeout]`. With 30/10: **40-50 s**
   from the socket dying, versus *never* (until next send) today.

RFC 6455 §5.5.2/§5.5.3: a peer receiving a ping **MUST** respond with a
pong. Mainstream WS server libraries (Go gorilla/nhooyr, Rust, JS `ws`)
auto-pong, so compliant nostr relays respond without any relay-side work.
A relay that does not pong is RFC-violating; §3.4 guards against that case
so our keepalive cannot manufacture the churn it exists to fix.

---

## 2. Parameters per connection class

### 2.1 Constants (module level in `client.py`, next to `RECONNECT_BACKOFF_*`)

```python
RELAY_PING_INTERVAL_S = 30        # NWC precedent (PR #168), same class of socket
RELAY_PING_TIMEOUT_S = 10         # NWC precedent
RELAY_PING_INTERVAL_FLOOR_S = 15  # never ping more often (battery + NAT courtesy)
RELAY_PING_INTERVAL_CEIL_S = 60   # never slower than the NWC-proven default
```

Default pair **30/10** — identical to the NWC fix (same failure class, same
library, same proxy stack; the precedent is the point).

### 2.2 NIP-11 `idle_timeout` hook (forward-compatible, cache-only)

`relay_ping_params(doc) -> (interval: int, timeout: int)`:

```
idle = doc["limitation"]["idle_timeout"]   if present, int, > 0   else None
interval = RELAY_PING_INTERVAL_S                       if idle is None
         = clamp(idle // 2, FLOOR, CEIL)              otherwise
timeout  = RELAY_PING_TIMEOUT_S
# invariant (websocket-client requires interval > timeout):
#   FLOOR(15) > TIMEOUT(10) ⇒ holds for every input; assert anyway.
```

Rationale for `idle_timeout/2`: a relay advertising `idle_timeout=T` may
drop idle clients after `T` s; pinging every `T/2` guarantees ≥2 pings per
idle window. Floor/ceiling keep the value in a sane band for mobile.

**Standardness (verified 2026-12-19):** `idle_timeout` is **not a normative
NIP-11 field** — the canonical spec defines no `idle_timeout` and no
`ping_interval`, and live probes of `relay.primal.net`, `nos.lol`,
`relay.damus.io`, `nostr.land` advertise neither. `relay_sentinel.LIMIT_FIELDS`
already passes the field through if a relay ever advertises it, so the hook
is free; **the 30/10 default is the effective path today and must be the one
the tests exercise.** Do not add a NIP-11 fetch on this path — read the doc
through the existing cache-only seam `NostrRelay._nip11_cached_doc()`
(client.py:866 → `groups.peek_nip11`, never blocks on network). A doc that
arrives after connect takes effect on the next reconnect.

### 2.3 Wiring (the entire change surface)

In `NostrRelay.start()`, after `proxy_kwargs = proxy_settings.socks_proxy_kwargs()`:

```python
interval, timeout = relay_ping_params(self._nip11_cached_doc())
if not self._ping_disabled:                      # §3.4 anti-churn guard
    proxy_kwargs.setdefault("ping_interval", interval)
    proxy_kwargs.setdefault("ping_timeout", timeout)
```

`setdefault` on the same kwargs dict is exactly the NWC pattern
(nwc.py:126-129) — proxy and keepalive coexist because **ping frames are
written to the already-established TLS session**; the SOCKS5 proxy is only
involved at connect time (`http_proxy_host/port/type` consumed by the
handshake). `proxy_opener.py` is the urllib opener (NIP-11/LNURL/media) and
is **not on the WS path at all** — this spec must not touch it.

**Forbidden:** implementing keepalive with a `GLib.timeout_add` that calls
`ws.ping()` from the main thread. A write on a stalled TCP socket would
block the UI. The library's ping thread is the required mechanism.

NWC (`wallet/nwc.py`) is unchanged — already 30/10.

---

## 3. Missed-pong action and state-machine interactions

### 3.1 Close → backoff path (issue #26), backoff NOT reset

A pong-timeout close flows through the existing `on_close`. Add one line to
`on_close` (after the `_idle_closed` early-return):

```python
GLib.idle_add(self.restart)   # backoff-gated; no-op if connected/parked
```

- `restart()` is the existing randomized-exponential path: it returns
  without reconnecting while the backoff window is open, doubles
  `_backoff` (cap 60 s, jitter 0.5-1.5×) per attempt, and is a no-op when
  `_idle_closed`. Calling it from `on_close` (marshalled to the main
  thread via `GLib.idle_add`, the house pattern) merely removes the up-to-
  300 s wait for the next sweep; the sweep stays as the safety net.
- **Backoff is reset only where it is reset today**: successful CONNECTED
  (`on_open`) and explicit `wake()` (user activity on a parked relay).
  A ping-triggered close must not touch `_backoff`. A long-healthy
  connection that dies once reconnects immediately (window already
  elapsed); a flapping relay backs off exactly like any other close.
- Applies to **all** non-idle closes (relay-initiated too) — uniform
  semantics, same backoff gate, strictly faster recovery.

### 3.2 `_closed_notified` — unchanged

`_closed_notified` gates the once-per-session rate-limit NOTICE (CLOSED
`rate-limited` path, client.py:794). The ping path never writes it; it
keeps resetting on CONNECTED. No interaction.

### 3.3 `_idle_closed` parking — unchanged, and correct by construction

- A parked relay has no socket ⇒ no ping thread ⇒ no pings.
- Pongs never reach `on_message` ⇒ `_last_traffic` is refreshed only by
  data frames ⇒ `close_if_idle()` keeps parking quiet-but-alive relays
  after `IDLE_RELAY_TIMEOUT` exactly as before. Keepalive keeps *live*
  sockets honest; it does not defeat idle parking.
- `wake()` semantics unchanged.

### 3.4 Anti-churn guard: relays that never pong

Risk (must be named, not ignored): a relay whose software does not
auto-pong would be torn down by our own ping every ~40 s — the keepalive
would *create* churn. Guard, per relay object (sticky across `restart()`):

- In `on_err`: if `"ping/pong timed out" in str(e)` set
  `self._last_close_ping_timeout = True`.
- In `on_close`, when `_last_close_ping_timeout` and the closing
  `WebSocketApp` shows `last_ping_tm > 0 and last_pong_tm == 0` (a ping was
  sent and this connection **never once** poned): `_ping_strikes += 1`,
  else `_ping_strikes = 0`.
- At `_ping_strikes >= 2`: `_ping_disabled = True`, log once
  (`"<url>: keepalive disabled (relay never pongs)"`). Connection falls
  back to pre-spec behavior — never worse than today.
- Reset `_last_close_ping_timeout = False` at the end of `on_close`.

`last_ping_tm`/`last_pong_tm` are documented `WebSocketApp` attributes;
reading them is the only pong telemetry the library exposes (no on_pong
hook).

### 3.5 Status-dot truth

Sequence on a dead socket with 30/10: green → (t≈40-50 s) `on_err` WARNING
(yellow) → `on_close` DISCONNECTED (red) → backoff-gated reconnect → green
on success. The dot flips within the detection window without waiting for
a send. Invariant: **no code path may set CONNECTED without a live
handshake, and no dead socket may keep a CONNECTED status longer than
`interval + 2·timeout`.**

---

## 4. Invariants (normative)

- **I1** Every `NostrRelay` connection passes `ping_interval`/`ping_timeout`
  to `run_forever` via the same kwargs dict as the SOCKS proxy, unless
  `_ping_disabled`. `ping_interval > ping_timeout > 0` always.
- **I2** No keepalive work runs on the UI/GLib main thread except the
  `GLib.idle_add(restart)` marshalling.
- **I3** Pong frames never update `_last_traffic`; idle parking behavior is
  bit-identical to pre-spec.
- **I4** A ping-triggered close never resets `_backoff`; only CONNECTED and
  `wake()` do.
- **I5** `_idle_closed` early-return in `on_close` runs **before** the new
  `GLib.idle_add(self.restart)` line — an intentional park must not
  trigger a reconnect.
- **I6** The NIP-11 read for ping params is cache-only (`_nip11_cached_doc`);
  no network fetch on the connect hot path.
- **I7** `proxy_opener.py` and `wallet/nwc.py` are untouched.

---

## 5. Test vectors (deterministic, stdlib-only — no new dependencies)

`requirements-dev.txt` has no WS *server* library; the fake relay below is
raw-socket stdlib (RFC 6455 handshake + frame decode). Place at
`tests/fake_relay_keepalive.py`; tests mock `gi.repository` per house rules
and monkeypatch the four constants to `interval=2, timeout=1` (floor/ceiling
do not clamp test values because params are injected via
`relay_ping_params` monkeypatch or by calling `start()` with the patched
constants).

### Vector V1 — silent relay detected within interval + 2·timeout

```python
# tests/fake_relay_keepalive.py  (normative; ~60 lines)
import base64, hashlib, socket, threading, time
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

class SilentFakeRelay:
    """Accepts ONE WS client, completes the handshake, then reads and
    discards frames forever — never sends a pong. Models a half-open
    socket from the client's side (frames go into a black hole)."""
    def __init__(self):
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0)); self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.pings_seen = 0; self.connected_at = None
        threading.Thread(target=self._serve, daemon=True).start()
    def _recv_exact(self, conn, n):
        buf = b""
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk: return None
            buf += chunk
        return buf
    def _serve(self):
        conn, _ = self.sock.accept()
        self.connected_at = time.monotonic()
        data = b""
        while b"\r\n\r\n" not in data: data += conn.recv(4096)
        key = next(l.split(b":", 1)[1].strip() for l in data.split(b"\r\n")
                   if l.lower().startswith(b"sec-websocket-key"))
        accept = base64.b64encode(
            hashlib.sha1(key + GUID.encode()).digest()).decode()
        conn.sendall(("HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
        while True:                      # decode frames, never respond
            hdr = self._recv_exact(conn, 2)
            if not hdr: break
            opcode = hdr[0] & 0x0F
            length = hdr[1] & 0x7F
            if length == 126: length = int.from_bytes(self._recv_exact(conn, 2), "big")
            elif length == 127: length = int.from_bytes(self._recv_exact(conn, 8), "big")
            mask = self._recv_exact(conn, 4) if hdr[1] & 0x80 else b"\0\0\0\0"
            payload = self._recv_exact(conn, length) or b""
            if opcode == 0x9: self.pings_seen += 1   # deliberately no 0xA reply
            elif opcode == 0x8: break
        conn.close()
```

```python
# tests/test_relay_keepalive.py — V1
def test_silent_relay_detected_and_backoff_intact(monkeypatch):
    # monkeypatch client.py constants: RELAY_PING_INTERVAL_S=2, RELAY_PING_TIMEOUT_S=1
    relay_obj = SilentFakeRelay()
    statuses = []
    r = NostrRelay(f"ws://127.0.0.1:{relay_obj.port}", on_status=lambda u, s: statuses.append(s), ...)
    r.start()
    t0 = time.monotonic()
    deadline = t0 + 2 + 2*1 + 2.0          # interval + 2·timeout + 2 s slack
    while time.monotonic() < deadline and r.is_connected: time.sleep(0.05)
    dt = time.monotonic() - t0
    assert relay_obj.pings_seen >= 1, "client never pinged"
    assert not r.is_connected, f"dead socket not detected (dt={dt:.1f}s)"
    assert 2.0 <= dt <= 5.0, f"detection outside (interval, interval+2·timeout+slack]: {dt:.1f}s"
    assert statuses and statuses[-1] is ConnectionState.DISCONNECTED  # dot flipped
    # backoff intact: a ping-close must not have reset it
    assert r._backoff >= RECONNECT_BACKOFF_START
    # restart() inside the backoff window must not reconnect
    r._backoff = 8.0; r._last_attempt = time.monotonic()
    conns_before = relay_obj.pings_seen
    r.restart()
    time.sleep(0.3)
    assert r.pings_seen == conns_before or not r.is_connected  # no fresh socket
```

### Vector V2 — healthy relay pongs; connection stays up

Same harness, `PongFakeRelay` replies to every opcode `0x9` with an
**unmasked** pong (opcode `0xA`, same payload — server→client frames MUST
NOT be masked, RFC 6455 §5.1). Assert: after `3 × interval` seconds the
relay is still `is_connected`, `pings_seen >= 2`, and no DISCONNECTED
status was emitted.

### Vector V3 — clamp table (pure function, no sockets)

| input `limitation.idle_timeout` | expected `(interval, timeout)` |
|---|---|
| absent / `None` | `(30, 10)` |
| `120` | `(60, 10)` (ceiling) |
| `40` | `(20, 10)` (idle/2) |
| `10` | `(15, 10)` (floor) |
| `0`, `-5`, `"x"` | `(30, 10)` (ignored) |
| every row | assert `interval > timeout` (websocket-client hard rule) |

### Vector V4 — pong does not defeat idle parking (I3)

With `PongFakeRelay` and a monkeypatched clock, call
`close_if_idle(now=_last_traffic + IDLE_RELAY_TIMEOUT + 1)` after pings
have flowed; assert the relay parks (`_idle_closed` True) — pongs did not
refresh `_last_traffic`.

### Device smoke (manual, FLX1 — not a gate)

`sudo tcpdump -i any -nn 'tcp port 8767'` against a local test relay (or
observe `Sending ping` debug logs via `WEBSOCKET_CLIENT_DEBUG`); confirm
outbound 16-byte masked ping frames every `interval` s and zero on parked
relays.

---

## 6. Non-goals

- No NIP-11 fetching changes, no `relay_sentinel` changes (the
  `idle_timeout` passthrough already exists).
- No Settings UI for ping params (YAGNI; constants + NIP-11 hook suffice).
- No changes to `proxy_opener.py`, `wallet/nwc.py`, `gateway/` (the
  `gateway/AGENTS.md` "uses the websockets library" line is stale
  documentation — the live relay socket is `NostrRelay` in `client.py`;
  fixing that doc line is a one-liner for the implementation PR).
- No application-level (NIP-01) heartbeat messages — control frames only.

## 7. Implementation PR checklist (for code-cat)

1. Constants + `relay_ping_params()` in `client.py`; unit test V3 first.
2. `start()` wiring (§2.3); `on_close` restart line (§3.1, after the
   `_idle_closed` return); strikes guard (§3.4).
3. Tests V1-V4 (`tests/fake_relay_keepalive.py` + `tests/test_relay_keepalive.py`).
4. DOX: update `src/gnostr/AGENTS.md` client.py entry (keepalive contract,
   constants, anti-churn guard); fix stale `gateway/AGENTS.md` line.
5. `pytest tests/` under xvfb, black/isort/flake8 per CONTRIBUTING.md.

---

## 8. Machine-readable handoff

```json
{
  "spec_id": "gnostr-relay-keepalive-v1",
  "domain": "nostr",
  "claim": "Passing ping_interval/ping_timeout (default 30/10, NWC PR #168 precedent) to WebSocketApp.run_forever on every NostrRelay connection detects half-open relay sockets within interval+2*timeout via websocket-client's built-in ping thread + pong-timeout check, and routing the resulting close into the existing issue-#26 backoff path (without resetting backoff) makes the status dot truthful without touching the UI thread, the SOCKS5 connect path, or idle-parking semantics.",
  "citations": [
    "RFC 6455 §5.5.2 Ping / §5.5.3 Pong (pong response is MUST for the receiving peer)",
    "NIP-11 relay information document — limitation object; idle_timeout NOT normative (verified against canonical NIP-11 + live probes 2026-12-19)",
    "websocket-client 1.9.2 _app.py:242-255 (ping thread), :341-346 (interval>timeout validation), :503-523 (pong-timeout check); _dispatcher.py:72-127 (select timeout = ping_timeout ⇒ half-open polling)",
    "gnostr PR #168 (NWC ping_interval=30/ping_timeout=10 + self-heal, merged)",
    "gnostr issue #26 (randomized exponential backoff, idle parking, _closed_notified)"
  ],
  "code_contract": {
    "api_or_abi": "client.py module constants RELAY_PING_INTERVAL_S=30, RELAY_PING_TIMEOUT_S=10, RELAY_PING_INTERVAL_FLOOR_S=15, RELAY_PING_INTERVAL_CEIL_S=60; relay_ping_params(doc)->(interval:int,timeout:int) with clamp(idle//2,[15,60]) else 30, timeout 10, invariant interval>timeout; NostrRelay.start(): proxy_kwargs.setdefault('ping_interval'/'ping_timeout', ...) unless self._ping_disabled; on_close non-idle: GLib.idle_add(self.restart) AFTER the _idle_closed early-return; anti-churn: _ping_strikes/_ping_disabled per relay object (2 consecutive never-ponged ping-timeout closes ⇒ disable).",
    "test_vectors": [
      "V1: SilentFakeRelay (stdlib raw-socket WS handshake, reads frames, never pongs) at interval=2/timeout=1 ⇒ is_connected False and DISCONNECTED status within (2.0, 5.0] s of connect; pings_seen>=1; _backoff not reset; restart() inside backoff window opens no new socket.",
      "V2: PongFakeRelay ⇒ connected after 3*interval, pings_seen>=2, no DISCONNECTED.",
      "V3 clamp table: None→(30,10); 120→(60,10); 40→(20,10); 10→(15,10); 0/-5/'x'→(30,10); assert interval>timeout for all.",
      "V4: pongs do not refresh _last_traffic ⇒ close_if_idle still parks at IDLE_RELAY_TIMEOUT."
    ],
    "standardness_vs_consensus": "RFC 6455 mandates pong-on-ping (MUST); mainstream WS server libs auto-pong, so compliant relays need no changes. NIP-11 defines NO idle_timeout/ping_interval field — canonical spec checked 2026-12-19 and 4/4 probed majors (primal, nos.lol, damus, nostr.land) advertise neither; the idle_timeout/2 hook is a forward-compatible no-op today (relay_sentinel already passes the field through), the 30/10 default is the effective path. Client-side ping is pure RFC 6455 — no nostr-specific consensus required."
  },
  "open_questions": [
    "OQ-a: detection-window claim assumes the SSLDispatcher select-timeout path; if code-cat's device test shows a half-open wss socket surviving > interval+2*timeout on the Librem 5 dispatcher, re-verify with WEBSOCKET_CLIENT_DEBUG and report the counter-example.",
    "OQ-b: if a relay is observed that pongs only sometimes (load-shedding), the strikes rule (never-ponged connections only) may need a rate-based variant — revisit with a concrete relay URL.",
    "OQ-c: idle_timeout/2 assumes relays count WS control frames as idle-timeout traffic; if a future advertising relay resets only on data frames, tighten to idle/3 — blocked on any relay actually advertising the field."
  ]
}
```
