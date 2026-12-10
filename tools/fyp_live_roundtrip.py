#!/usr/bin/env python3
"""Live interest-pack round-trip probe (nipw-find-your-people-v1 acceptance).

Fetches real kind-39089 People lists from a live relay (default wss://nos.lol),
runs the §7 validation gate on each, then exercises the full apply ->
idempotent re-apply -> whole-pack removal inverse against a synthetic user
kind-3 tag set. No signing, no publishing: the merge math is local-only by
design (v1 ships no contacts-upload); publishing stays on the user's existing
signed kind-3 path.

Usage:  python3 tools/fyp_live_roundtrip.py [wss://relay...]
Exit 0 only if at least one live pack validated and round-tripped.
"""

import json
import os
import sys
import threading

import websocket  # websocket-client, same dep as client.py

# Import gnostr.packs WITHOUT executing gnostr/__init__.py (it pulls GTK
# window templates that need compiled GResource — absent outside the bundle).
import types

_PKG = types.ModuleType("gnostr")
_PKG.__path__ = [os.path.join(os.path.dirname(__file__), "..", "src", "gnostr")]
sys.modules["gnostr"] = _PKG

from gnostr import packs  # noqa: E402

TIMEOUT_S = 20


def fetch(url):
    """REQ/EOSE collection with a wall-clock cap."""
    events = {}
    sub = "fyp-live-probe"

    def on_open(ws):
        ws.send(json.dumps(["REQ", sub, {"kinds": [packs.PACK_KIND], "limit": 8}]))

    def on_message(ws, message):
        msg = json.loads(message)
        if msg[0] == "EVENT" and msg[1] == sub:
            ev = msg[2]
            events[ev["id"]] = ev
        elif msg[0] == "EOSE" and msg[1] == sub:
            ws.close()

    def on_error(ws, error):
        print(f"  ws error: {error}", file=sys.stderr)
        ws.close()

    ws = websocket.WebSocketApp(
        url, on_open=on_open, on_message=on_message, on_error=on_error
    )
    timer = threading.Timer(TIMEOUT_S, ws.close)
    timer.daemon = True
    timer.start()
    ws.run_forever(ping_interval=10)
    timer.cancel()
    return events


def roundtrip(pack):
    """apply -> idempotent -> removal inverse on a synthetic user kind-3."""
    synthetic_user_follows = [
        ["p", "a" * 64],
        ["p", "b" * 64, "wss://relay.damus.io"],
    ]
    members = packs.pack_members(pack)
    merged = packs.apply_pack(synthetic_user_follows, members)
    again = packs.apply_pack(merged, members)
    assert again == merged, "re-apply not idempotent"
    removed = packs.remove_pack_members(merged, members)
    assert removed == synthetic_user_follows, "removal is not the exact inverse"
    return {
        "members": len(members),
        "merged_tags": len(merged),
        "idempotent": True,
        "removal_inverse": True,
    }


def main():
    urls = sys.argv[1:] or ["wss://nos.lol"]
    ok = 0
    report = []
    for url in urls:
        print(f"== {url}")
        events = fetch(url)
        valid = [ev for ev in events.values() if packs.validate_pack_event(ev)]
        print(f"  fetched={len(events)} valid(§7 gate)={len(valid)}")
        entry = {"relay": url, "fetched": len(events), "valid": len(valid), "packs": []}
        for ev in valid[:3]:
            try:
                res = roundtrip(ev)
            except AssertionError as exc:
                print(f"  FAIL {ev['id'][:12]}: {exc}")
                entry["packs"].append({"id": ev["id"], "error": str(exc)})
                continue
            title = packs.pack_title(ev)
            print(
                f"  OK {ev['id'][:12]} d={packs.pack_d_tag(ev)!r} "
                f"title={title!r} {res}"
            )
            entry["packs"].append(
                {"id": ev["id"], "d": packs.pack_d_tag(ev), "title": title, **res}
            )
            ok += 1
        report.append(entry)
    print(json.dumps({"roundtrips_ok": ok, "report": report}, indent=2))
    if ok == 0:
        print("NO valid live 39089 pack round-tripped", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
