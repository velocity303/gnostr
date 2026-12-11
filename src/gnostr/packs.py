"""Interest packs (spec nipw-find-your-people-v1) — pure protocol logic.

No GTK, no network: every function here is a pure transformation over event
dicts / tag lists so the attached test vectors (V1/V2/V3/V4/V6) run offline.
UI wiring lives in ui/find_people.py; relay fetch/publish glue lives in
client.py. Vocabulary: this module never renders strings to users — display
copy comes from the vocab layer at the UI seam.

Normative anchors (nipw-find-your-people-v1-spec.md):
  §5.1 pack author event (kind 39089)   §5.3 apply = merge into own kind-3
  §5.4 whole-pack removal recomputation §5.5 applied-packs registry
  §5.6 share card (nprofile QR)         §5.7 add-a-friend (resolve table)
  §5.8 pack sharing via naddr           §7 verification invariants
"""

import json
import os

from . import nostr_utils
from .zaps.request import verify_event_sig as _verify_event_sig

# Canonical NIP-51 People-list kind for pack authorship (spec §2 decision:
# kind-3 pack lists are FORBIDDEN for authoring; 30000-class rejected).
PACK_KIND = 39089

# Recommended curation size (spec §5.1): warn above this, NEVER truncate.
PACK_SIZE_WARN = 100

# Share-card relay TLVs: max 4 read relays (spec §5.6).
SHARE_RELAY_MAX = 4


# --------------------------------------------------------------------------
# §7 verification — every fetched pack event passes BEFORE display or apply
# --------------------------------------------------------------------------


def validate_pack_event(event, expected_author=None):
    """True iff event is a well-formed, correctly signed 39089 pack.

    Checks (spec §7): kind == 39089, and the house event verifier
    (zaps.request.verify_event_sig — id recompute + BIP-340 against the
    event's own pubkey, same gate as 9735 receipts and 39000 group
    metadata). When the fetch filter requested one, the pubkey must match
    the requested author: a relay serving a foreign pubkey is a protocol
    error. A lying relay cannot forge a pack by copying pubkey fields.
    """
    if not isinstance(event, dict):
        return False
    if event.get("kind") != PACK_KIND:
        return False
    pubkey = event.get("pubkey")
    if not (isinstance(pubkey, str) and len(pubkey) == 64):
        return False
    if expected_author is not None and pubkey != expected_author:
        return False
    try:
        return bool(_verify_event_sig(event))
    except (KeyError, TypeError):
        return False


# --------------------------------------------------------------------------
# §5.1 pack field accessors
# --------------------------------------------------------------------------


def _tag_value(event, name):
    for t in event.get("tags", []):
        if len(t) >= 2 and t[0] == name:
            return t[1]
    return ""


def pack_d_tag(event):
    return _tag_value(event, "d")


def pack_title(event):
    return _tag_value(event, "title")


def pack_description(event):
    return _tag_value(event, "description")


def pack_members(event):
    """Member pubkeys (order preserved, deduped)."""
    seen, out = set(), []
    for t in event.get("tags", []):
        if len(t) >= 2 and t[0] == "p" and len(t[1]) == 64:
            if t[1] not in seen:
                seen.add(t[1])
                out.append(t[1])
    return out


def pack_coord(event):
    """Registry / dedup coordinate: '39089:<pubkey>:<d>'."""
    return f"{PACK_KIND}:{event.get('pubkey', '')}:{pack_d_tag(event)}"


def pack_size_warning(event):
    """Legible warning above the recommended size; never truncates (spec §5.1)."""
    n = len(pack_members(event))
    if n > PACK_SIZE_WARN:
        return f"This pack follows {n} accounts — large packs may be trimmed by some servers."
    return None


# --------------------------------------------------------------------------
# §5.3 apply / §5.4 remove — pure tag-list transformations (vector V2)
# --------------------------------------------------------------------------


def apply_pack(existing_tags, members, relay_hint=""):
    """Merge pack members into the user's own kind-3 tag list.

    Existing p tags are NEVER rewritten (relay hint + petname preserved);
    added members get petname '' (pack application must not mint petnames,
    NIP-02). Idempotent: applying twice yields a byte-identical tag list.
    """
    merged = [list(t) for t in existing_tags]
    present = {t[1] for t in merged if len(t) >= 2 and t[0] == "p" and len(t[1]) == 64}
    for pk in members:
        if pk not in present:
            present.add(pk)
            merged.append(["p", pk, relay_hint or "", ""])
    return merged


def remove_pack_members(existing_tags, members):
    """Whole-pack removal inverse: drop every p tag whose pubkey is a pack
    member. Callers MUST pre-filter members covered by other applied packs
    (use recompute_follows / registry_removal)."""
    drop = set(members)
    return [
        list(t)
        for t in existing_tags
        if not (len(t) >= 2 and t[0] == "p" and t[1] in drop)
    ]


# --------------------------------------------------------------------------
# §5.5 applied-packs registry + §5.4 recomputation
# --------------------------------------------------------------------------


def registry_apply(registry, pack_event, applied_at, source_relay=""):
    """Insert/replace a pack entry (coordinate-keyed). Returns a new dict."""
    reg = dict(registry)
    reg[pack_coord(pack_event)] = {
        "pack_title": pack_title(pack_event),
        "curator_pubkey": pack_event.get("pubkey", ""),
        "members": pack_members(pack_event),
        "applied_at": int(applied_at),
        "source_relay": source_relay or "",
    }
    return reg


def registry_remove(registry, coord):
    reg = dict(registry)
    reg.pop(coord, None)
    return reg


def registry_pack_members(registry, coord):
    entry = registry.get(coord)
    return list(entry["members"]) if entry else []


def registry_union(registry):
    """⋃ members of all applied packs (order-stable)."""
    seen, out = set(), []
    for entry in registry.values():
        for pk in entry.get("members", []):
            if pk not in seen:
                seen.add(pk)
                out.append(pk)
    return out


def manual_follows(current_follows, registry):
    """Follows not attributable to any applied pack (spec §5.4: the registry
    is the SOLE source for pack identity; kind-3 alone cannot split them)."""
    pack_set = set(registry_union(registry))
    return [pk for pk in current_follows if pk not in pack_set]


def recompute_follows(current_follows, registry, remove_coord=None):
    """§5.4 deterministic recomputation:
    follows = manual ∪ ⋃(members of applied \\ {removed}).
    Members shared with a still-applied pack survive."""
    manual = manual_follows(current_follows, registry)
    remaining = registry_remove(registry, remove_coord) if remove_coord else registry
    union = registry_union(remaining)
    out = list(manual)
    seen = set(out)
    for pk in union:
        if pk not in seen:
            seen.add(pk)
            out.append(pk)
    return out


def registry_load(path):
    """Local JSON registry (mirrored self-encrypted via 30078 elsewhere)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def registry_save(path, registry):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(registry, f, sort_keys=True)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------
# §5.6 share card — nprofile QR (vector V3)
# --------------------------------------------------------------------------


def _tlv(t, value_bytes):
    return bytes([t, len(value_bytes)]) + value_bytes


def encode_nprofile(pubkey_hex, relays):
    """NIP-19 nprofile: TLV type 0 = pubkey, type 1 = relay (repeatable,
    in order). Byte-exact per vector V3. Returns None on bad input."""
    if not (isinstance(pubkey_hex, str) and len(pubkey_hex) == 64):
        return None
    try:
        raw = _tlv(0, bytes.fromhex(pubkey_hex))
        for r in relays or []:
            raw += _tlv(1, r.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        return None
    five = nostr_utils.convertbits(raw, 8, 5, True)
    if five is None:
        return None
    return nostr_utils.bech32_encode("nprofile", five)


def share_card_payload(pubkey_hex, relays):
    """QR payload: 'nostr:' + nprofile — NEVER a bare npub (spec §5.6)."""
    nprofile = encode_nprofile(pubkey_hex, relays)
    return f"nostr:{nprofile}" if nprofile else None


def npub_fallback(pubkey_hex):
    """Plain-text fallback beside the QR (no-camera humans): 'nostr:npub…'."""
    npub = nostr_utils.hex_to_npub(pubkey_hex)
    return f"nostr:{npub}" if npub else None


def shortened_handle(pubkey_hex):
    """Zero-profile fallback display (spec §4 rendering invariant):
    'npub1…<first 8 hex>'. A member whose kind-0 is unavailable is NOT an
    error state — the provenance view renders from pack data alone."""
    if not (isinstance(pubkey_hex, str) and len(pubkey_hex) == 64):
        return ""
    return f"npub1…{pubkey_hex[:8]}"


def member_display(profile, pubkey_hex):
    """Best available display for one pack member. `profile` is a kind-0
    metadata dict (or None). name fallback chain per §5.6:
    display_name -> name -> shortened handle."""
    if isinstance(profile, dict):
        name = profile.get("display_name") or profile.get("name")
        if name:
            return str(name)
    return shortened_handle(pubkey_hex)


# --------------------------------------------------------------------------
# §5.8 pack sharing via naddr (vector V6)
# --------------------------------------------------------------------------


def encode_naddr(kind, pubkey_hex, d_tag, relays):
    """NIP-19 naddr TLV: t0 = d-tag, t1 = relay (repeatable), t2 = author,
    t3 = kind u32 big-endian. Byte-exact per vector V6."""
    try:
        raw = _tlv(0, d_tag.encode("utf-8"))
        for r in relays or []:
            raw += _tlv(1, r.encode("ascii"))
        raw += _tlv(2, bytes.fromhex(pubkey_hex))
        raw += _tlv(3, int(kind).to_bytes(4, "big"))
    except (ValueError, AttributeError, UnicodeEncodeError):
        return None
    five = nostr_utils.convertbits(raw, 8, 5, True)
    if five is None:
        return None
    return nostr_utils.bech32_encode("naddr", five)


def pack_naddr(pack_event, relays=None):
    """Shareable naddr for a pack event (relays default: source relays the
    caller saw it on)."""
    return encode_naddr(
        PACK_KIND,
        pack_event.get("pubkey", ""),
        pack_d_tag(pack_event),
        relays or [],
    )


def decode_pack_naddr(naddr):
    """Decode 'naddr…' / 'nostr:naddr…' → dict(kind, pubkey, d, relays) or
    None. Decoders accept any TLV order (nostr_utils.decode_naddr already
    does order-independent lookup, spec §5.8)."""
    s = (naddr or "").strip()
    if s.lower().startswith("nostr:"):
        s = s[6:].strip()
    if not s.startswith("naddr"):
        return None
    decoded = nostr_utils.decode_naddr(s)
    if not decoded:
        return None
    kind, pubkey, d, relays = decoded
    return {"kind": kind, "pubkey": pubkey, "d": d, "relays": list(relays or [])}
