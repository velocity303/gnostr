#!/usr/bin/env python3
"""Probe relay.primal.net's concurrent-REQ ceiling (GNOSTR-REQBUDGET spec vector).

Open one WebSocket, send N REQs spaced SPACING s apart (below the client's
18/s token bucket so we test CONCURRENCY, not rate), keep them all open
(no CLOSE), listen WAIT s, count NOTICE 'too many concurrent REQs'.
Exit prints JSON: {"n": N, "notices": k, "eoses": e, "closed": c}.
"""
import asyncio, json, sys, time
import websockets

URL = "wss://relay.primal.net"
SPACING = 0.05   # 20 REQ/s max — concurrency test, not rate test
WAIT = 5.0

async def probe(n):
    async with websockets.connect(URL, open_timeout=10, max_size=2**22) as ws:
        async def sender():
            for i in range(n):
                await ws.send(json.dumps(["REQ", f"probe_{i:03d}",
                                           {"kinds": [1], "limit": 1}]))
                await asyncio.sleep(SPACING)
        async def listener():
            notices = eoses = closed = 0
            deadline = time.monotonic() + WAIT + n * SPACING
            try:
                while time.monotonic() < deadline:
                    msg = json.loads(await asyncio.wait_for(ws.recv(),
                                                            timeout=deadline - time.monotonic()))
                    if msg[0] == "NOTICE":
                        if "too many concurrent" in msg[1].lower():
                            notices += 1
                    elif msg[0] == "EOSE":
                        eoses += 1
                    elif msg[0] == "CLOSED":
                        closed += 1
                        print(f"  CLOSED {msg[1]}: {msg[2]}", file=sys.stderr)
            except (asyncio.TimeoutError, TimeoutError):
                pass
            return notices, eoses, closed
        await sender()
        k, e, c = await listener()
        return {"n": n, "notices": k, "eoses": e, "closed": c}

if __name__ == "__main__":
    ns = [int(a) for a in sys.argv[1:]] or [25]
    for n in ns:
        print(json.dumps(asyncio.run(probe(n))))
