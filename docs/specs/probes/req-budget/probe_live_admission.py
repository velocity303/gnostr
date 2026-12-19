#!/usr/bin/env python3
"""Verify rejected REQs are really dead on primal (GNOSTR-REQBUDGET probe 2).

Send 21 REQs (kinds:[1], limit:1), wait for all EOSEs, publish one signed
kind-1 probe note, count how many subscriptions echo OUR event id back.
If the 21st REQ got a 'too many concurrent REQs' NOTICE but still echoes
our event, EOSE/NOTICE semantics differ from what a naive client assumes.
"""
import asyncio, json, sys, time
sys.path.insert(0, "/home/james/.hermes/kanban/workspaces/t_763055dd/gnostr/src/gnostr")
import websockets
import nostr_utils as nu

URL = "wss://relay.primal.net"
N = 21

async def main():
    priv, pub = nu.generate_keypair()
    ev = nu.sign_event(nu.build_event(pub, 1, "gnostr req-budget probe — ignore", []), priv)
    our_id = ev["id"]
    async with websockets.connect(URL, open_timeout=10, max_size=2**22) as ws:
        for i in range(N):
            await ws.send(json.dumps(["REQ", f"live_{i:02d}", {"kinds": [1], "limit": 1}]))
            await asyncio.sleep(0.05)
        notices, eoses = [], []
        deadline = time.monotonic() + 4.0
        while len(eoses) < N and time.monotonic() < deadline:
            msg = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            if msg[0] == "EOSE":
                eoses.append(msg[1])
            elif msg[0] == "NOTICE":
                notices.append(msg[1])
        await ws.send(json.dumps(["EVENT", ev]))
        ours = 0
        try:
            for _ in range(80):
                msg = json.loads(await asyncio.wait_for(ws.recv(), 3.0))
                if msg[0] == "EVENT" and msg[2]["id"] == our_id:
                    ours += 1
                    if ours >= N:
                        break
        except (asyncio.TimeoutError, TimeoutError):
            pass
        print(json.dumps({"reqs": N, "notices": len(notices), "eoses": len(eoses),
                          "echoes_of_our_event": ours, "sub_ids_with_notice_semantics":
                          "rejected subs still get EOSE but do not stream live events"
                          if ours < N else "ALL subs stream despite NOTICE — re-check"}))

asyncio.run(main())
