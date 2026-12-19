#!/usr/bin/env python3
"""Probe 3: is primal's concurrent-REQ limit per-connection or per-IP?
Two simultaneous connections, C REQs each. If per-connection: 0 notices.
If per-IP: notices = 2C - 20 (when 2C > 20)."""
import asyncio, json, sys, time
import websockets

URL = "wss://relay.primal.net"
C = 15  # per connection; 30 total

async def one(conn_idx):
    async with websockets.connect(URL, open_timeout=10, max_size=2**22) as ws:
        for i in range(C):
            await ws.send(json.dumps(["REQ", f"c{conn_idx}_{i:02d}",
                                       {"kinds": [1], "limit": 1}]))
            await asyncio.sleep(0.05)
        notices = eoses = 0
        deadline = time.monotonic() + 5.0
        try:
            while time.monotonic() < deadline:
                msg = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
                if msg[0] == "NOTICE" and "too many concurrent" in msg[1].lower():
                    notices += 1
                elif msg[0] == "EOSE":
                    eoses += 1
        except (asyncio.TimeoutError, TimeoutError):
            pass
        return {"conn": conn_idx, "reqs": C, "notices": notices, "eoses": eoses}

async def main():
    # stagger starts so conn 1's 15 subs are already open when conn 2 arrives
    r1 = await one(1)
    print(json.dumps(r1))
    r2 = await one(2)
    print(json.dumps(r2))
    total = r1["notices"] + r2["notices"]
    print(json.dumps({"interpretation": "per_connection" if total == 0 else "per_ip_or_shared",
                      "total_notices": total}))

asyncio.run(main())
