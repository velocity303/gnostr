"""NIPW1126-P1 NIP-51 pure planner (contract nipw1126-p1-list-guard-v1).

Pure planning: no network, no gating, no signing side effects on caller
input. It consumes only ALREADY-GATED values — the caller resolves relay caps
through the two relay_sentinel shims (sentinel_max_event_tags / can_write)
and hands this module the resulting list of advertised caps (or None entries).

Frozen constants (final-v1, no re-deciding):
  DEFAULT_MAX_EVENT_TAGS = 2000  (fallback when NO writeable relay advertises)
  CAP_MARGIN = 8                  head_max = cap - 8 ('p' tags)
  shard_max  = cap - 8 - 1        (30000 shards: 30000 'p', +1 reserved 'd')
  d-tag      = "gnostr-follows-{i}"
  pointer    = kind-10021, tags ["a", "30000:<pubkey>:<d>"]  (NOT 'k')
  mono ts    = max(now, last_list_ts + 1)   (caller supplies via db seam)
  mute priority p > word > t > e (deterministic truncation cut)
"""

import hashlib
import json
import re
from typing import NamedTuple

KIND_CONTACTS = 3
KIND_MUTES = 10000
KIND_FAVORITE_FOLLOW_SETS = 10021
KIND_FOLLOW_SET = 30000

DEFAULT_MAX_EVENT_TAGS = 2000
CAP_MARGIN = 8
MUTE_TAG_ORDER = ("p", "word", "t", "e")

# BIP-340 curve constants (verify_signature_hex only; signing routes through
# nostr_utils so the house signer stays the single signing implementation).
_P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_G = (
    0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
    0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8,
)


def _canon_json(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


# ---------------------------------------------------------------- identity
def is_valid_pubkey_hex(value):
    """64 lowercase-hex x-only pubkey in (0, p). Acceptance only — no key
    usage decisions here."""
    if not isinstance(value, str) or len(value) != 64:
        return False
    try:
        x = int(value, 16)
    except ValueError:
        return False
    return 0 < x < _P


# ---------------------------------------------------------------- cap policy
def cap_for_publish(write_caps):
    """min over the ADVERTISED caps of gated-writeable relays; DEFAULT when
    none advertise. Gating itself is the sentinel's (can_write) — this planner
    receives the already-filtered list, exactly as the contract pins it."""
    caps = [c for c in (write_caps or []) if isinstance(c, int) and c > 0]
    return min(caps) if caps else DEFAULT_MAX_EVENT_TAGS


# pure alias kept for contract-name parity
cap_used = cap_for_publish


def canonical_follows(follows):
    return sorted(set(follows))


# ------------------------------------------------------------ shard planning
def plan_contact_list_shards(follows, max_event_tags=None):
    """(shards, head_max, cap): shards=[] when follows fit in the kind-3 head
    (<= head_max = cap - CAP_MARGIN); otherwise full shards of
    shard_max = cap - CAP_MARGIN - 1 ('d' tag reserve), canonical order."""
    cap = cap_for_publish([max_event_tags])
    canon = canonical_follows(follows)
    head_max = cap - CAP_MARGIN
    if len(canon) <= head_max:
        return [], head_max, cap
    shard_max = cap - CAP_MARGIN - 1
    shards = [canon[i : i + shard_max] for i in range(0, len(canon), shard_max)]
    return shards, head_max, cap


def follow_sets_build(pubkey, shards, created_at):
    """kind-30000 shard events (ascending d index) + one kind-10021 pointer
    whose 'a' tags address every shard coordinate."""
    events = []
    for i, shard in enumerate(shards):
        d = f"gnostr-follows-{i}"
        events.append(
            {
                "kind": KIND_FOLLOW_SET,
                "pubkey": pubkey,
                "created_at": created_at,
                "content": "",
                "tags": [["d", d]] + [["p", pk] for pk in shard],
            }
        )
    if shards:
        events.append(
            {
                "kind": KIND_FAVORITE_FOLLOW_SETS,
                "pubkey": pubkey,
                "created_at": created_at,
                "content": "",
                "tags": [
                    ["a", f"{KIND_FOLLOW_SET}:{pubkey}:gnostr-follows-{i}"]
                    for i in range(len(shards))
                ],
            }
        )
    return events


def follow_sets_resolve(events):
    """Canonical follows set rebuilt from a reader's fetched 30000 shards
    (dedup across stale overlapping shards, canonical sort)."""
    pk = set()
    for ev in events:
        if ev.get("kind") == KIND_FOLLOW_SET:
            for t in ev.get("tags") or []:
                if t[0] == "p" and len(t) > 1:
                    pk.add(t[1])
    return sorted(pk)


class FollowPlan(NamedTuple):
    """Planner output exactly as pinned in §api_or_abi (fields frozen)."""

    events: list
    cap: int
    canonical: list
    shards: list
    head_max: int
    d_tags: list = []


def plan_follow_events(pubkey, following, write_caps, now_ts, prior_d_tags=()):
    """Pinned ABI entry point (nipw1126-p1-list-guard-v1 §api_or_abi[3]).
    build_contact_list_events is the same planner with a dict face — the
    vector harness and the client seam use it; both names stay open on purpose
    so no caller has to know which one the spec paragraph was written against.
    PURE: no network, no gating, no signing — write_caps are already-gated
    values coming from relay_sentinel.can_write / sentinel_max_event_tags."""
    plan = build_contact_list_events(
        pubkey, following, write_caps, now_ts, prior_d_tags
    )
    d_tags = [
        t[1]
        for ev in plan["events"]
        if ev["kind"] == KIND_FOLLOW_SET
        for t in ev["tags"]
        if t and t[0] == "d" and len(t) > 1
    ]
    return FollowPlan(
        plan["events"],
        plan["cap"],
        plan["canonical"],
        plan["shards"],
        plan["head_max"],
        d_tags,
    )


def build_contact_list_events(pubkey, follows, write_caps, created_at, prior_d_tags=()):
    """Full republish plan (same event ORDER as the shipped fixtures:
    shards, pointer, head, tombstones, pointer-clear):
      - kind-3 head: canonical follows[:head_max] (legacy clients keep
        working off the head alone);
      - kind-30000 shards + kind-10021 'a'-tag pointer when sharding;
      - tombstones: prior shard d_tags no longer in the plan -> empty
        replacements (TV6); a prior-shard account whose new plan has no
        shards gets an EMPTY 10021 to clear its pointer.
    Returns a dict: events / cap / canonical / shards / head_max."""
    cap = cap_for_publish(write_caps)
    canon = canonical_follows(follows)
    shards, head_max = plan_contact_list_shards(canon, cap)[:2]
    events = follow_sets_build(pubkey, shards, created_at)
    events.append(
        {
            "kind": KIND_CONTACTS,
            "pubkey": pubkey,
            "created_at": created_at,
            "content": "",
            "tags": [["p", pk] for pk in canon[:head_max]],
        }
    )
    live_d = {f"gnostr-follows-{i}" for i in range(len(shards))}
    for d in sorted(set(prior_d_tags or ()) - live_d):
        events.append(
            {
                "kind": KIND_FOLLOW_SET,
                "pubkey": pubkey,
                "created_at": created_at,
                "content": "",
                "tags": [["d", d]],
            }
        )
    if not shards and prior_d_tags:
        events.append(
            {
                "kind": KIND_FAVORITE_FOLLOW_SETS,
                "pubkey": pubkey,
                "created_at": created_at,
                "content": "",
                "tags": [],
            }
        )
    return {
        "events": events,
        "cap": cap,
        "canonical": canon,
        "shards": shards,
        "head_max": head_max,
    }


def load_own_contact_list(db, pubkey):
    """Own follow list from the local DB (the 'follows' table via
    Database.get_following_list) — planning input only, never a network read."""
    try:
        return list(db.get_following_list(pubkey))
    except Exception:
        return []


# ------------------------------------------------------------------ mute list
def parse_mute_event(event):
    """Pinned ABI name (§api_or_abi[4]): kind-10000 event -> MuteState (dict
    of sets). Unknown tag values are dropped: 'p'/'e' must be 64-hex, 'word'
    and 't' are lower-cased, anything else ignored."""
    state = {k: set() for k in MUTE_TAG_ORDER}
    for t in event.get("tags") or []:
        if not t or len(t) < 2:
            continue
        key, value = t[0], t[1]
        if key not in state or not isinstance(value, str):
            continue
        if key in ("p", "e"):
            if not re.fullmatch(r"[0-9a-f]{64}", value.lower()):
                continue
            state[key].add(value.lower())
        else:
            state[key].add(value.lower())
    return state


def build_mute_event(pubkey, mutes, write_caps, now_ts):
    """Pinned ABI name (§api_or_abi[3]); same planner as mute_list_build."""
    return mute_list_build(pubkey, mutes, write_caps, now_ts)


def apply_mute_filter(mutes, event):
    """Pinned ABI name (§api_or_abi[5]); same semantics as mute_list_filter."""
    return mute_list_filter(mutes, event)


def mute_list_build(pubkey, mutes, write_caps, created_at):
    """One replaceable kind-10000 event, cap-guarded. Canonical order:
    sorted within each category; category order p > word > t > e — truncation
    is then a deterministic prefix cut (frozen priority).
    Returns (event, cap, truncated)."""
    cap = cap_for_publish(write_caps)
    canon = {
        "p": sorted(mutes.get("p", ())),
        "word": sorted(mutes.get("word", ())),
        "t": sorted(mutes.get("t", ())),
        "e": sorted(mutes.get("e", ())),
    }
    tags = [[k, v] for k in MUTE_TAG_ORDER for v in canon[k]]
    truncated = len(tags) > cap
    if truncated:
        tags = tags[:cap]
    ev = {
        "kind": KIND_MUTES,
        "pubkey": pubkey,
        "created_at": created_at,
        "content": "",
        "tags": tags,
    }
    return ev, cap, truncated


def mute_list_filter(mutes, ev):
    """Feed-filter semantics: True when `ev` must be hidden (author in p-set,
    root 'e' tag in e-set, any lowercase 't' tag collision, or a muted word
    in lowercase content). Read side is OWN-list-only (authors=[self] filter)
    per the list-guard contract; this function knows nothing about relays."""
    if ev.get("pubkey") in mutes.get("p", ()):
        return True
    root = next((t[1] for t in ev.get("tags") or [] if t and t[0] == "e"), None)
    if root and root in mutes.get("e", ()):
        return True
    ev_hashtags = {
        t[1].lower() for t in ev.get("tags") or [] if t and t[0] == "t" and len(t) > 1
    }
    if ev_hashtags & mutes.get("t", set()):
        return True
    content = (ev.get("content") or "").lower()
    return any(w in content for w in mutes.get("word", ()))


def mute_list_serialize(mutes):
    """Compact JSON persistence form (sets -> sorted lists)."""
    return _canon_json({k: sorted(mutes.get(k, ())) for k in MUTE_TAG_ORDER})


def mute_list_parse(text):
    """Inverse of mute_list_serialize -> dict of sets (tolerant of malformed
    input: empty sets)."""
    try:
        raw = json.loads(text)
    except Exception:
        raw = {}
    return {k: set(raw.get(k) or ()) for k in MUTE_TAG_ORDER}


# ------------------------------------------------------------- generic guards
def plan_event_tags(tags, max_event_tags):
    """Cap backstop for non-list kinds with a tagged relay: deterministic
    prefix cut to max_event_tags. None cap -> untouched (relay advertised
    nothing; the relay's own gate is the authority then)."""
    if (
        isinstance(max_event_tags, int)
        and max_event_tags > 0
        and len(tags) > max_event_tags
    ):
        return list(tags[:max_event_tags])
    return list(tags)


# ------------------------------------------------------- canonical event wire
def canonical_event_json(ev):
    """Pinned serialization (fixture wire key order pubkey,kind,created_at,
    tags,content; id/sig EXCLUDED — they are computed from the digest)."""
    ordered = {
        k: ev[k] for k in ("pubkey", "kind", "created_at", "tags", "content") if k in ev
    }
    return _canon_json(ordered)


def event_digest_hex(ev):
    """NIP-01 id: sha256 over [0,pubkey,created_at,kind,tags,content]."""
    data = [0, ev["pubkey"], ev["created_at"], ev["kind"], ev["tags"], ev["content"]]
    return hashlib.sha256(_canon_json(data).encode("utf-8")).hexdigest()


def sign_hex(ev, privkey_hex):
    """Return the BIP-340 sig hex for ev (a COPY is digested; the input event
    is never mutated — pure planner discipline). Signing itself routes
    through nostr_utils so there is exactly one signer in the codebase."""
    from . import nostr_utils

    ev_copy = {
        k: ev[k] for k in ("pubkey", "kind", "created_at", "tags", "content") if k in ev
    }
    digest = event_digest_hex(ev_copy)
    sk = nostr_utils.ecdsa.SigningKey.from_string(
        bytes.fromhex(privkey_hex), curve=nostr_utils.ecdsa.SECP256k1
    )
    return nostr_utils.schnorr_sign_with_key(bytes.fromhex(digest), sk)


# ------------------------------------------------- BIP-340 verification (pure)
def _tagged_hash(tag, msg):
    t = hashlib.sha256(tag.encode()).digest()
    return hashlib.sha256(t + t + msg).digest()


def _point_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    if p1[0] == p2[0] and (p1[1] != p2[1] or p1[1] == 0):
        return None
    if p1 == p2:
        lam = (3 * p1[0] * p1[0]) * pow(2 * p1[1], _P - 2, _P) % _P
    else:
        lam = (p2[1] - p1[1]) * pow(p2[0] - p1[0], _P - 2, _P) % _P
    x3 = (lam * lam - p1[0] - p2[0]) % _P
    return (x3, (lam * (p1[0] - x3) - p1[1]) % _P)


def _point_mul(k, pt):
    acc = None
    addend = pt
    while k:
        if k & 1:
            acc = _point_add(acc, addend)
        addend = _point_add(addend, addend)
        k >>= 1
    return acc


def _lift_x(x):
    if x >= _P:
        return None
    y2 = (pow(x, 3, _P) + 7) % _P
    y = pow(y2, (_P + 1) // 4, _P)
    if (y * y) % _P != y2:
        return None
    return (x, y if y % 2 == 0 else _P - y)


def verify_signature_hex(pubkey_hex, msg_digest_hex, sig_hex):
    """BIP-340 verify: pubkey x-only, 32-byte message digest, 64-byte sig.
    Independent pure implementation (house event verifier zaps.request
    .verify_event_sig covers event-level checks; this covers raw hex)."""
    try:
        if not (
            isinstance(pubkey_hex, str)
            and isinstance(msg_digest_hex, str)
            and isinstance(sig_hex, str)
        ):
            return False
        x = int(pubkey_hex, 16)
        if not 0 < x < _P:
            return False
        if len(msg_digest_hex) != 64 or len(sig_hex) != 128:
            return False
        msg = bytes.fromhex(msg_digest_hex)
        r = int(sig_hex[:64], 16)
        s = int(sig_hex[64:], 16)
    except (ValueError, TypeError):
        return False
    if r >= _P or not 0 < s < _N:
        return False
    pub = _lift_x(x)
    if pub is None:
        return False
    e = (
        int.from_bytes(
            _tagged_hash(
                "BIP0340/challenge", r.to_bytes(32, "big") + x.to_bytes(32, "big") + msg
            ),
            "big",
        )
        % _N
    )
    q = _point_add(_point_mul(s, _G), _point_mul((_N - e) % _N, pub))
    if q is None or q[0] != r or q[1] % 2 != 0:
        return False
    return True
