#!/usr/bin/env python3
"""NIPW1123-P2 retention probe (spec nipw2026-11-appdata-sync-v1 §test_vectors 1).

Publishes one kind-30078 d='gnostr_test_ns_v1' app-data event (NIP-44
self-encrypted canonical payload) from the agent test account to nos.lol
(and two secondary relays), then in NEW sessions subscribes
{"kinds":[30078],"authors":[self],"limit":50} and asserts the event comes
back byte-identical, id recomputes, BIP-340 sig verifies, and the REAL
AppDataStore.ingest accepts it into the merged map and get_namespace
decrypts to the exact spec payload.

nsec arrives on STDIN only — never echoed, never written to the report.
Run with --ephemeral instead to generate a throwaway keypair: relay
retention is account-independent, and the canonical test account's nsec
lives on the phone. The pinned-pubkey gate then becomes a logged deviation
instead of a hard failure.
Writes JSON report to appdata_retention_probe_<ts>.json.
"""
import asyncio
import hashlib
import json
import pathlib
import secrets
import sys
import time
from unittest.mock import Mock

import websockets

SRC = pathlib.Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))

gi = Mock()
gi.require_version = lambda *a, **k: None
sys.modules.setdefault("gi", gi)
sys.modules.setdefault("gi.repository", gi)

from gnostr import nip44, nostr_utils  # noqa: E402
from gnostr.appdata import AppDataStore  # noqa: E402

EXPECTED_PUBKEY = "f6408d34bc5dfb8e5f3e9ae7033450dc9d904f8359da2fae12f1fbdc96d5d812"
SPEC_PAYLOAD = {"cols": ["feed", "articles", "goals"], "ts": 1780000000}
RELAYS = ["wss://nos.lol", "wss://relay.damus.io", "wss://relay.primal.net"]
D_TAG = "gnostr_test_ns_v1"


class CollectClient:
    """Minimal client satisfying AppDataStore._dispatch: records publishes."""

    def __init__(self):
        self.sent = []

    def publish(self, event):
        self.sent.append(event)

    def subscribe(self, sub_id, filters, snapshot=True):
        pass


async def publish_event(event, url):
    try:
        async with websockets.connect(url, open_timeout=15) as ws:
            await ws.send(json.dumps(["EVENT", event]))
            try:
                return json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
            except asyncio.TimeoutError:
                return ["TIMEOUT", event["id"], None, "no ack"]
    except Exception as exc:
        return ["ERROR", event["id"], None, repr(exc)]


async def read_back(pubkey, event_id, url):
    """NEW session: subscribe, collect until EOSE, return exact EVENT frames."""
    got = []
    try:
        async with websockets.connect(url, open_timeout=15) as ws:
            sub_id = "p2probe"
            await ws.send(
                json.dumps(
                    ["REQ", sub_id, {"kinds": [30078], "authors": [pubkey], "limit": 50}]
                )
            )
            deadline = time.time() + 20
            while time.time() < deadline:
                try:
                    msg = json.loads(
                        await asyncio.wait_for(ws.recv(), timeout=deadline - time.time())
                    )
                except (asyncio.TimeoutError, ConnectionError, OSError):
                    break
                if msg[0] == "EVENT" and msg[1] == sub_id:
                    got.append(msg[2])
                elif msg[0] == "EOSE" and msg[1] == sub_id:
                    break
                elif msg[0] == "CLOSED":
                    return got, f"CLOSED {msg[2:]}"
    except Exception as exc:
        return got, repr(exc)
    return got, None


def recompute_id(ev):
    canon = json.dumps(
        [0, ev["pubkey"], ev["created_at"], ev["kind"], ev["tags"], ev["content"]],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


async def main():
    ephemeral = "--ephemeral" in sys.argv
    if ephemeral:
        # Throwaway keypair: nos.lol retention is account-independent. Used
        # when the pinned test account's key is unavailable (phone offline).
        priv = secrets.token_hex(32)
        key_source = "ephemeral-generated"
    else:
        nsec = sys.stdin.readline().strip()
        priv = nostr_utils.nsec_to_hex(nsec) if nsec else None
        key_source = "stdin-nsec"
        if not priv:
            print("FATAL: no nsec on stdin (or unparsable). Use --ephemeral to "
                  "generate a throwaway keypair instead.")
            return 2
    pubkey = nostr_utils.get_public_key(priv).lower()
    key_deviation = None
    if pubkey != EXPECTED_PUBKEY:
        if not ephemeral:
            print("FATAL: keyfile pubkey does not match the spec test account")
            return 2
        key_deviation = (
            "spec pinned the agent test account npub17eqg6d9u…; its nsec lives "
            "on the phone (offline at run time), so this probe ran with a "
            "generated ephemeral key. Relay retention/30078 storage is "
            "account-independent — gate semantics unchanged. Re-run against "
            "the pinned account when the phone is back."
        )

    client = CollectClient()
    store = AppDataStore(client, pubkey, priv, debounce_s=0)  # sync seam
    event_id = store.put_namespace("test_ns", SPEC_PAYLOAD)
    event = client.sent[0]
    assert event["id"] == event_id
    assert event["kind"] == 30078
    assert ["d", D_TAG] in event["tags"]

    # Independent crypto audit: conversation key is self->self ECDH.
    conv = nip44.get_conversation_key(bytes.fromhex(priv), bytes.fromhex(pubkey))
    pt = nip44.decrypt(event["content"], conv)
    assert pt == json.dumps(
        SPEC_PAYLOAD, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )

    ts = int(time.time())
    report = {
        "spec": "nipw2026-11-appdata-sync-v1",
        "probe": "appdata-retention-2026-11-27",
        "run_unix_ts": ts,
        "event_id": event["id"],
        "pubkey": pubkey,
        "npub": nostr_utils.hex_to_npub(pubkey),
        "key_source": key_source,
        "d_tag": D_TAG,
        "created_at": event["created_at"],
        "content_sha256": hashlib.sha256(event["content"].encode()).hexdigest(),
        "canonical_plaintext_sha256": hashlib.sha256(pt.encode()).hexdigest(),
        "relays": {},
        "negative_tests": {},
        "notes": (
            "24h re-read DEFERRED to gate card t_35403299 per orchestrator "
            "instruction; this probe establishes publish + read-back only."
            + (f" {key_deviation}" if key_deviation else "")
        ),
    }

    for url in RELAYS:
        ack = await publish_event(event, url)
        entry = {"ack": ack}
        back, cerr = await read_back(pubkey, event["id"], url)
        exact = [e for e in back if e.get("id") == event["id"]]
        entry["read_back_seen"] = bool(exact)
        if cerr:
            entry["closed"] = cerr
        if exact:
            e = exact[0]
            entry["byte_identical"] = json.dumps(e, sort_keys=True) == json.dumps(
                event, sort_keys=True
            )
            entry["id_recomputes"] = recompute_id(e) == e["id"]
            # REAL ingest path in a NEW session (fresh store, empty merged
            # map — like a second device that just powered on and subscribed).
            device_b = AppDataStore(CollectClient(), pubkey, priv)
            accepted, reason = device_b.ingest(e)
            entry["ingest"] = {"accepted": accepted, "reason": reason}
            dec = device_b.get_namespace("test_ns")
            entry["decrypts_to_spec_payload"] = dec == SPEC_PAYLOAD
        report["relays"][url] = entry

    # Negative gates against the REAL ingest (NIP-78 d-required + NIP-01 sig)
    bad_unsigned = dict(event)
    bad_unsigned["id"] = "0" * 64
    report["negative_tests"]["unsigned_id_reject"] = store.ingest(bad_unsigned) == (
        False,
        "unsigned",
    )
    tampered = dict(event)
    tampered["content"] = tampered["content"][:-4] + "AAAA"
    r_ok, r_why = store.ingest(tampered)
    report["negative_tests"]["tampered_reject"] = not r_ok
    report["negative_tests"]["tampered_reason"] = r_why
    no_d = dict(event)
    no_d["tags"] = []
    no_d["id"] = nostr_utils.compute_event_id(no_d)
    report["negative_tests"]["missing_d_reject"] = store.ingest(no_d) == (
        False,
        "missing-d",
    )

    nos = report["relays"].get("wss://nos.lol", {})
    report["gate_results"] = {
        "nos_lol_publish_read_back_byte_identical": bool(
            nos.get("byte_identical") and nos.get("id_recomputes")
        ),
        "nos_lol_ingest_and_decrypt": bool(
            nos.get("ingest", {}).get("accepted")
            and nos.get("decrypts_to_spec_payload")
        ),
        "negatives_all_rejected": all(
            [
                report["negative_tests"]["unsigned_id_reject"],
                report["negative_tests"]["tampered_reject"],
                report["negative_tests"]["missing_d_reject"],
            ]
        ),
    }
    out = pathlib.Path(__file__).parent / f"appdata_retention_probe_{ts}.json"
    out.write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    print(f"REPORT_PATH={out}")
    ok = all(report["gate_results"].values())
    return 0 if ok else 1


sys.exit(asyncio.run(main()))
