# Live probe for nipw2026-1210-article-goals-v1 open questions:
#  (a) do nos.lol / relay.damus.io accept `#a` filter on kind 9041?
#  (b) does `#e` filter work on 9735 goal receipts (deferred-E2E item)?
#  (c) re-observe live goal receipts (form consumed by tally_verified_zaps path).
# Run: venv-gn python, cwd = gnostr worktree (src/gnostr present).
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

RELAYS = ["wss://nos.lol/", "wss://relay.damus.io/"]
A_TAG = "30023:4f355bdcb7cc0af728ef3cceb9615d90684bb5b2ca5f859ab0f0b704075871aa:gnostr-fund-me"
SK = "1111111111111111111111111111111111111111111111111111111111111111"
PK = nu.get_public_key(SK)
assert PK == "4f355bdcb7cc0af728ef3cceb9615d90684bb5b2ca5f859ab0f0b704075871aa", PK


def build_goal(created_at):
    ev = {
        "pubkey": PK,
        "kind": 9041,
        "created_at": created_at,
        "tags": [
            ["amount", "50000000"],
            ["relays", "wss://relay.damus.io", "wss://nos.lol"],
            ["closed_at", "1767225600"],
            ["a", A_TAG],
        ],
        "content": "Fund gnostr long-form mode",
    }
    return nu.sign_event(ev, SK)


# --- A. byte-exact check of the test vector (local, no relay) --------------
vec = build_goal(1765382400)
print("VECTOR_ID_MATCH", vec["id"] == "4f0c6802e05c456baedeacf82bda80658a1670fa392e66b61dc42223bc493ca6")
print("VECTOR_SIG_MATCH", vec["sig"] == "71efdfcabad4c01e3ecf6de9563f80ec1d3b97e3fb2511c022d0c1da64ab9cf1a2872cf22e06aa8980fcf6c417e1b155ba7d23ce6740ad8f50d4a4862a8db2a9")

now = int(time.time())
fresh = build_goal(now - 60)
fresh["tags"] = [
    ["amount", "50000000"],
    ["relays", "wss://relay.damus.io", "wss://nos.lol"],
    ["closed_at", str(now + 30 * 86400)],
    ["a", A_TAG],
]
fresh = nu.sign_event(fresh, SK)
print("FRESH_ID", fresh["id"])

# fixture goal ids for receipt #e re-observation
fx = json.load(open("tests/fixtures/goals_noslol_sample.json"))
events = fx if isinstance(fx, list) else fx.get("events", [])
fixture_ids = [e["id"] for e in events if e.get("kind") == 9041][:4]
print("FIXTURE_GOAL_IDS", fixture_ids)


async def run():
    out = {"published": {}, "queries": {}}
    ctx = ssl.create_default_context()
    for url in RELAYS:
        try:
            async with websockets.connect(url, ssl=ctx, max_size=2**22) as ws:
                for ev in (vec, fresh):
                    await ws.send(json.dumps(["EVENT", ev]))
                acks = {}
                t0 = time.time()
                while time.time() - t0 < 10 and len(acks) < 2:
                    raw = json.loads(await asyncio.wait_for(ws.recv(), 10))
                    if raw[0] == "OK" and raw[2] == "":
                        acks[raw[1]] = True
                    elif raw[0] == "OK":
                        acks[raw[1]] = raw[3]
                out["published"][url] = {"acks": {k: str(v)[:80] for k, v in acks.items()}}

                queries = {
                    "a_filter": {"kinds": [9041], "#a": [A_TAG], "limit": 10},
                    "authors_filter": {"kinds": [9041], "authors": [PK], "limit": 10},
                    "e_filter_goal": {"kinds": [9735], "#e": [fresh["id"]], "limit": 10},
                    "e_filter_fixture": {"kinds": [9735], "#e": fixture_ids, "limit": 30},
                }
                for name, filt in queries.items():
                    sub_id = f"probe_{name}"
                    await ws.send(json.dumps(["REQ", sub_id, filt]))
                    got, notices, eose = [], [], False
                    t0 = time.time()
                    while not eose and time.time() - t0 < 12:
                        try:
                            raw = json.loads(await asyncio.wait_for(ws.recv(), 12))
                        except asyncio.TimeoutError:
                            break
                        if raw[0] == "EVENT" and raw[1] == sub_id:
                            got.append(raw[2])
                        elif raw[0] == "EOSE" and raw[1] == sub_id:
                            eose = True
                        elif raw[0] == "NOTICE":
                            notices.append((raw[1] if len(raw) > 1 else "")[:120])
                    await ws.send(json.dumps(["CLOSE", sub_id]))
                    key = f"{url.rstrip('/').split('//')[1]}::{name}"
                    out["queries"][key] = {
                        "n": len(got),
                        "eose": eose,
                        "notices": notices,
                        "ids": [g["id"][:12] for g in got][:6],
                        "has_fresh": any(g["id"] == fresh["id"] for g in got),
                    }
                    if name == "e_filter_fixture" and got:
                        # record receipt form facts for the tally E2E
                        forms = []
                        for g in got[:8]:
                            tags = g.get("tags") or []
                            e_tag = any(t[0] == "e" and t[1] in fixture_ids for t in tags if isinstance(t, list) and len(t) >= 2)
                            desc = next((t[1] for t in tags if isinstance(t, list) and len(t) >= 2 and t[0] == "description"), "")
                            inner_amt = None
                            try:
                                inner = json.loads(desc)
                                inner_amt = next((t[1] for t in inner.get("tags", []) if t[0] == "amount"), None)
                            except Exception:
                                pass
                            forms.append({"id": g["id"][:12], "e_goal_tag": e_tag, "inner_amount_msat": inner_amt})
                        out["queries"][key]["forms"] = forms
        except Exception as e:
            out["published"][url] = {"error": str(e)[:200]}
    print(json.dumps(out, indent=1))


asyncio.run(run())
