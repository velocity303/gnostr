#!/usr/bin/env python3
"""E2E leg A: is gnostr's GOAL-FORM 9734 accepted by a live public LNURLp?

The GNOSTR_GOALS_TALLY flip needs proof that a 9734 built by
goals.build_goal_zap_request (recipient = goal author, e tag = goal id,
relays copied verbatim from the goal's relays tag) passes a REAL LNURLp
host's validation — the host re-verifies the 9734 sig, the p tag, and the
amount range before returning an invoice.

Flow (no money moves):
  1. parse the vendored nos.lol goal sample -> first zappable goal
  2. fetch the goal author's kind-0 from nos.lol -> lnurl field
  3. resolve LNURLp metadata (callback, min/max, allowsNostr)
  4. goals.build_goal_zap_request with the agent key as sender
  5. GET the callback via zaps.request.fetch_invoice (production path)
  6. ACCEPTED = response has pr=bolt11. The invoice is never paid.

Run from the worktree root:
  ~/.hermes/cache/scratch/venv-gn/bin/python tools/probe_goal_zap_legA.py
"""

import asyncio
import json
import os
import sys
import urllib.parse
import urllib.request
from unittest.mock import Mock

gi_mock = Mock()
gi_mock.require_version = lambda *a, **k: None
sys.modules["gi"] = gi_mock
sys.modules["gi.repository"] = Mock()
sys.path.insert(0, os.path.join(os.getcwd(), "src"))

import websockets  # noqa: E402

from gnostr import goals  # noqa: E402
from gnostr.zaps import lnurl as zlnurl
from gnostr.zaps import request as zreq

RELAYS = ["wss://relay.primal.net", "wss://relay.damus.io", "wss://nos.lol"]
FIXTURE = os.path.join(
    os.path.dirname(__file__), "..", "tests", "fixtures", "goals_noslol_sample.json"
)


async def fetch_profiles(pks: list[str]) -> dict[str, dict]:
    """Kind-0 REQ on every relay; merge across relays (authors move).
    Proper sub_id on the REQ (NIP-01) and any EVENT frame accepted — relays
    echo the subscription id verbatim; a sub_id-less REQ is rejected
    outright by some (nos.lol, primal), which is what made the first leg-A
    run report 0/13 profiles."""
    out: dict[str, dict] = {}
    for relay in RELAYS:
        try:
            async with websockets.connect(relay, open_timeout=10, ping_timeout=5) as ws:
                await ws.send(
                    json.dumps(
                        [
                            "REQ",
                            "probeA0",
                            {"kinds": [0], "authors": pks, "limit": 500},
                        ]
                    )
                )
                while True:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=12))
                    if msg[0] == "EVENT":
                        ev = msg[2] if len(msg) > 2 else None
                        if isinstance(ev, dict) and ev.get("kind") == 0:
                            out.setdefault(ev["pubkey"], ev)
                    if msg[0] == "EOSE":
                        break
        except Exception:
            continue
    return out


def get_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "gnostr-probe/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


async def fetch_live_goals() -> list[dict]:
    """Recent live 9041 goals from damus + nos.lol (probe-1 relays)."""
    out: list[dict] = []
    seen: set[str] = set()
    for relay in ["wss://relay.damus.io", "wss://nos.lol"]:
        try:
            async with websockets.connect(relay, open_timeout=10, ping_timeout=5) as ws:
                await ws.send(
                    json.dumps(["REQ", "probeA9041", {"kinds": [9041], "limit": 40}])
                )
                while True:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=12))
                    if msg[0] == "EVENT":
                        ev = msg[2] if len(msg) > 2 else None
                        if isinstance(ev, dict) and ev.get("kind") == 9041:
                            if ev["id"] not in seen:
                                seen.add(ev["id"])
                                out.append(ev)
                    if msg[0] == "EOSE":
                        break
        except Exception:
            continue
    return out


async def main() -> None:
    with open(os.path.expanduser("~/.hermes/secrets/agent-nostr.key")) as f:
        sk = f.read().strip()
    from gnostr.nostr_utils import get_public_key

    pk = get_public_key(sk)

    import time

    now = int(time.time())

    # Primary: vendored fixture (known-good parse); plus live recent goals so
    # we find an author who still has a kind-0 + LNURLp today.
    with open(FIXTURE) as f:
        sample = json.load(f)
    cards = [goals.parse_goal(ev, now=now) for ev in sample]
    live = await fetch_live_goals()
    cards += [goals.parse_goal(ev, now=now) for ev in live]
    zappable = [c for c in cards if c is not None and c.zappable]
    print(
        f"goals: {len(sample)} fixture + {len(live)} live -> "
        f"{len(zappable)} zappable"
    )

    authors = list(dict.fromkeys(c.pubkey for c in zappable))
    profiles = await fetch_profiles(authors)
    print(f"profiles fetched for {len(profiles)}/{len(authors)} goal authors")

    tried = []
    # goals whose author has a live kind-0 first (stable sort)
    zappable.sort(key=lambda c: 0 if c.pubkey in profiles else 1)
    lnurl_attempts = 0
    for card in zappable:
        prof = profiles.get(card.pubkey)
        if not prof:
            continue
        prof = dict(prof)
        try:
            content = json.loads(prof.get("content") or "{}")
        except ValueError:
            content = {}
        # Use the app's own resolver (lud16 -> lud06 -> nip05 fallback), not
        # the raw lnurl field: most live profiles expose lud16 only.
        ln = zlnurl.resolve_target(content) or ""
        if not ln:
            tried.append((card.id[:8], "not zapable (lud16/lud06/nip05)"))
            continue
        lnurl_attempts += 1
        if lnurl_attempts > 10:
            break
        try:
            meta_url = zlnurl.lnurl_to_url(ln)
            meta = get_json(meta_url)
        except Exception as e:
            tried.append((card.id[:8], f"lnurl resolve failed: {e}"))
            continue
        if meta.get("tag") != "payRequest":
            tried.append((card.id[:8], f"tag={meta.get('tag')}"))
            continue
        lo = int(meta.get("minSendable", 1000))
        hi = int(meta.get("maxSendable", 1000))
        amount = min(max(lo, 10000), hi)  # 10 sats unless range forces otherwise
        try:
            req9734 = goals.build_goal_zap_request(
                pk, card, ln, amount, priv_key=sk
            )
        except Exception as e:
            tried.append((card.id[:8], f"9734 build failed: {e}"))
            continue
        # sanity: goal-form tags present
        e_tags = [t for t in req9734["tags"] if t and t[0] == "e"]
        assert e_tags and e_tags[0][1] == card.id, "9734 e tag must name the goal id"
        try:
            inv = zreq.fetch_invoice(meta["callback"], req9734, ln)
        except Exception as e:
            tried.append((card.id[:8], f"callback rejected: {e}"))
            continue
        print(
            json.dumps(
                {
                    "goal_id": card.id,
                    "goal_author": card.pubkey,
                    "lnurl_host": urllib.parse.urlparse(meta["callback"]).netloc,
                    "amount_msat": amount,
                    "9734_e_tag": e_tags[0][1][:16],
                    "9734_k_tag": [t for t in req9734["tags"] if t and t[0] == "k"],
                    "9734_relays": [
                        t for t in req9734["tags"] if t and t[0] == "relays"
                    ],
                    "callback_result": {
                        "pr": inv.get("pr", "")[:24] + "...",
                        "successAction": inv.get("successAction"),
                    },
                    "verdict": "ACCEPTED (bolt11 returned, invoice NOT paid)",
                },
                indent=1,
            )
        )
        return
    print("NO LNURLp ACCEPTANCE:", json.dumps(tried, indent=1))


asyncio.run(main())
