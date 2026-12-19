# Generate deterministic test vectors for the curation-packs spec by executing
# the REAL gnostr house code (trust_shield.py, appdata.py) — gnostr-spec-vectors skill.
import sys, types, importlib, json, hashlib

sys.path.insert(0, "src")
pkg = types.ModuleType("gnostr"); pkg.__path__ = ["src/gnostr"]; sys.modules["gnostr"] = pkg
zaps = types.ModuleType("gnostr.zaps"); zaps.__path__ = ["src/gnostr/zaps"]; sys.modules["gnostr.zaps"] = zaps

nu = importlib.import_module("gnostr.nostr_utils")
ts = importlib.import_module("gnostr.trust_shield")
ad = importlib.import_module("gnostr.appdata")

SEC_PACK = hashlib.sha256(b"gnostr-curation-pack-vector-1").hexdigest()
SEC_PROV = hashlib.sha256(b"gnostr-curation-pack-vector-2").hexdigest()
PROV = nu.get_public_key(SEC_PROV)
SUBJ = nu.get_public_key(SEC_PACK)
OTHER = nu.get_public_key(hashlib.sha256(b"gnostr-curation-pack-vector-3").hexdigest())

out = {"secrets": {"pack_author": SEC_PACK, "provider": SEC_PROV},
       "pubkeys": {"provider": PROV, "subject": SUBJ, "other": OTHER}}

# V1: kind-30382 rank event, fixed ts, signed by provider -> parse_rank_event golden
ev = {"kind": 30382, "pubkey": PROV, "created_at": 1893456000,
      "tags": [["d", SUBJ], ["rank", "89"]], "content": ""}
nu.sign_event(ev, SEC_PROV)
out["v1_rank_event"] = ev
out["v1_parse_by_provider"] = ts.parse_rank_event(ev, PROV)
out["v1b_forged_provider_rejected"] = ts.parse_rank_event(ev, SUBJ)  # must be None

# V2: REQ filter shape for a pack feed's rank subscription
out["v2_rank_req"] = ts.rank_req_filters(PROV, [SUBJ])

# V3: decision-ladder matrix (threshold 40, follows={SUBJ})
pol = ts.TrustShieldPolicy(40, follows={SUBJ}, self_pk="00" * 32)
out["v3_follow_high"] = pol.decide(SUBJ, 89)
out["v3_follow_below_threshold"] = pol.decide(SUBJ, 10)   # E2: follows exempt
out["v3_stranger_low"] = pol.decide(OTHER, 5)             # E4: collapse
out["v3_stranger_norank"] = pol.decide(OTHER, None)       # E3: normal

# V4: kind-10040 discovery parse (bad hint dropped, good kept)
disc = {"kind": 10040, "pubkey": OTHER, "tags": [
    ["30382:rank", PROV, "wss://nip85.nostr.band"],
    ["30382:rank", "not-hex", "http://nope"],
    ["t", "unrelated"]]}
out["v4_discovery"] = ts.parse_discovery_entries(disc)

# V5: canonical pack definition (gnostr-pack-v1) via appdata.canonical_json
pack = {
    "schema": "gnostr-pack-v1",
    "slug": "no-spam",
    "name": "No spam",
    "about": "Global kind-1 firehose; posts ranked below 40 by the selected WoT provider are collapsed (expandable, never hidden).",
    "feed": {"type": "firehose", "kinds": [1], "limit": 50},
    "scoring": {"type": "nip85-rank", "provider": "self", "threshold": 40, "mode": "collapse"},
    "ui": {"why_chip": True, "raw_toggle": True},
}
cj = ad.canonical_json(pack)
out["v5_pack_canonical"] = cj
out["v5_pack_sha256"] = hashlib.sha256(cj.encode("utf-8")).hexdigest()

# V6: pack d-tag passes the house NIP-01 #d alphabet gate
out["v6_dtag_ok"] = bool(ad._D_TAG_RE.match("gnostr_pack_no-spam_v1"))
out["v6_dtag_reject_colon"] = bool(ad._D_TAG_RE.match("gnostr:pack:no-spam"))

# V7: the shareable artifact — public kind-30078 pack-definition event
PACK_AUTHOR = nu.get_public_key(SEC_PACK)
pack_ev = {"kind": 30078, "pubkey": PACK_AUTHOR, "created_at": 1893456000,
           "tags": [["d", "gnostr_pack_no-spam_v1"], ["title", "No spam"]],
           "content": cj}
nu.sign_event(pack_ev, SEC_PACK)
out["v7_pack_event"] = pack_ev
out["v7_address"] = f"30078:{PACK_AUTHOR}:gnostr_pack_no-spam_v1"

print(json.dumps(out, indent=2))
