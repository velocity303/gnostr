# Probe 2: `#a` filter matching on 9041 using the agent keypair (nos.lol
# blocks the 11..11 test key). Publish goal -> REQ #a on same relays.
import asyncio
import json
import os
import ssl
import sys
import time
from unittest.mock import Mock

gi_mock = Mock()
gi_mock.require_version = lambda *a, **k: None
sys.modules["gi"] = gi_mock
sys.modules["gi.repository"] = Mock()
sys.path.insert(0, os.path.join(os.getcwd(), "src"))

import websockets  # noqa: E402

from gnostr import nostr_utils as nu  # noqa: E402

sk = open(os.path.expanduser("~/.hermes/secrets/agent-nostr.key")).read().strip()
AGENT_PK = "95205c92566921d7e41ecb399faec7d196b54122f6ff9d28710471b698523558"
assert nu.get_public_key(sk) == AGENT_PK
RELAYS = [
    "wss://bywinhck627337ft6nbfv66v4jn42e2arcuai4jhizzdn3dgtruop4id.local/",
    "wss://nostr.wine/",
    "wss://relay.primal.net/",
]
A_TAG = f"30023:{AGENT_PK}:probe-article-goals"
now = int(time.time())
goal = nu.sign_event(
    {
        "pubkey": AGENT_PK,
        "kind": 9041,
        "created_at": now,
        "tags": [
            ["amount", "21000000"],
            ["relays", RELAYS[0], "wss://nostr.wine", "wss://relay.primal.net"],
            ["closed_at", str(now + 30 * 86400)],
            ["a", A_TAG],
        ],
        "content": "gnostr article-goals probe goal",
    },
    sk,
)
print("GOAL_ID", goal["id"])


async def run():
    out = {}
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # nosemgrep: gnostr-tls-verify-disabled, house-tls-verification-disabled -- dev probe against self-signed lab endpoint only
    for url in RELAYS:
        try:
            async with websockets.connect(url, ssl=ctx, max_size=2**22) as ws:
                await ws.send(json.dumps(["EVENT", goal]))
                ack = None
                t0 = time.time()
                while time.time() - t0 < 10:
                    raw = json.loads(await asyncio.wait_for(ws.recv(), 10))
                    if raw[0] == "OK" and raw[1] == goal["id"]:
                        ack = str(raw[3])[:80] or "OK"
                        break
                await ws.send(
                    json.dumps(["REQ", "a_probe", {"kinds": [9041], "#a": [A_TAG], "limit": 10}])
                )
                got, notices, eose = [], [], False
                t0 = time.time()
                while not eose and time.time() - t0 < 12:
                    try:
                        raw = json.loads(await asyncio.wait_for(ws.recv(), 12))
                    except asyncio.TimeoutError:
                        break
                    if raw[0] == "EVENT" and raw[1] == "a_probe":
                        got.append(raw[2])
                    elif raw[0] == "EOSE" and raw[1] == "a_probe":
                        eose = True
                    elif raw[0] == "NOTICE":
                        notices.append((raw[1] if len(raw) > 1 else "")[:120])
                out[url] = {
                    "ack": ack,
                    "a_filter_n": len(got),
                    "has_goal": any(g["id"] == goal["id"] for g in got),
                    "eose": eose,
                    "notices": notices,
                }
        except Exception as e:
            out[url] = {"error": str(e)[:160]}
    print(json.dumps(out, indent=1))


asyncio.run(run())
