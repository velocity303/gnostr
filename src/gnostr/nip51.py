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

from .textnorm import normalize_text

KIND_CONTACTS = 3
KIND_MUTES = 10000
KIND_SUBSCRIBED_MUTE_LISTS = 10026  # Community Shield: a-tags -> 30029 sets
KIND_SHAREABLE_MUTE_SETS = 30029  # addressable mute sets (d tag)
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
    per the list-guard contract; this function knows nothing about relays.

    Semantics live in mute_state_match (shared with the Community Shield
    overlay so own-list and subscribed-set rules can never drift); this stays
    the pinned ABI name from nipw1126-p1-list-guard-v1."""
    return mute_state_match(mutes, ev) is not None


# ---------------------------------------------------------------------------
# NIPW-UA Community Shield (proposal P1, card t_db7541ea): kind-10026
# subscribed lists resolving kind-30029 shareable mute sets, overlaid on the
# kind-10000 guard. Pure functions — the client/db own fetch + persistence.
# ---------------------------------------------------------------------------


def mute_set_coord(author_hex, d_tag):
    """NIP-51 'a'-tag coordinate of a shareable mute set (kind 30029)."""
    return f"{KIND_SHAREABLE_MUTE_SETS}:{author_hex}:{d_tag}"


def parse_mute_set_coord(value):
    """Parse a '30029:<author-hex>:<d>' coordinate -> (author_hex, d_tag).

    Kind must be exactly 30029, author valid hex64, d non-empty (may contain
    colons — split maxsplit=2). None for any other shape. The byte-exact
    probe vector (Amethyst 'Spam and scam') uses a hyphenated-UUID d value:
    any non-empty d is accepted, the coordinate round-trips verbatim.
    """
    parts = str(value or "").split(":", 2)
    if len(parts) != 3:
        return None
    kind_part, author_hex, d_tag = parts
    if kind_part != str(KIND_SHAREABLE_MUTE_SETS):
        return None
    if not is_valid_pubkey_hex(author_hex) or not d_tag:
        return None
    return author_hex, d_tag


def parse_subscribed_mute_sets(ev):
    """10026 -> ordered deduped list of 'a'-tag coordinates pointing to kind
    30029 mute sets. Foreign kinds inside 'a' tags, malformed coordinates and
    unknown tags are dropped (NIP-51 unknown-tag tolerance contract). A list
    encrypted in content is unreadable in v1 -> graceful empty list."""
    out, seen = [], set()
    for tag in ev.get("tags") or []:
        if not tag or tag[0] != "a" or len(tag) < 2:
            continue
        coord = str(tag[1])
        if parse_mute_set_coord(coord) is None or coord in seen:
            continue
        seen.add(coord)
        out.append(coord)
    return out


def parse_shareable_mute_set(ev):
    """kind-30029 event -> set record {coord, author, d, title, description,
    created_at, state(p/word/t/e)} — same tag semantics as 10000 for the mute
    state; extra tags (client, title, description) are read for provenance
    and never disturb it. None when the event is not 30029 or its own
    coordinate (pubkey + d tag) fails parse_mute_set_coord."""
    if ev.get("kind") != KIND_SHAREABLE_MUTE_SETS:
        return None
    d_tag = next(
        (t[1] for t in ev.get("tags") or [] if t and t[0] == "d" and len(t) > 1),
        "",
    )
    parsed = parse_mute_set_coord(mute_set_coord(ev.get("pubkey") or "", d_tag))
    if parsed is None:
        return None

    def _text(name):
        return next(
            (t[1] for t in ev.get("tags") or [] if t and t[0] == name and len(t) > 1),
            "",
        )

    return {
        "coord": mute_set_coord(parsed[0], parsed[1]),
        "author": parsed[0],
        "d": parsed[1],
        "id": str(ev.get("id") or ""),
        "title": _text("title"),
        "description": _text("description"),
        "created_at": int(ev.get("created_at") or 0),
        "state": parse_mute_event(ev),
    }


def subscribed_sets_build(pubkey, coords, write_caps, created_at):
    """The user's OWN kind-10026 subscribed-mute-sets list as one replaceable
    event (plain 'a' tags — NIP-51 public form). Cap-guarded by the shipped
    list guard: the same strictest-advertised-cap planner the 10000 list uses,
    so a long subscription list can never produce an event relays reject.
    Coordinates are deduped and sorted (deterministic payload). Returns
    (event, cap, truncated)."""
    cap = cap_for_publish(write_caps)
    ordered = sorted({c for c in coords or () if parse_mute_set_coord(c)})
    tags = [["a", c] for c in ordered]
    truncated = len(tags) > cap
    if truncated:
        tags = tags[:cap]
    ev = {
        "kind": KIND_SUBSCRIBED_MUTE_LISTS,
        "pubkey": pubkey,
        "created_at": created_at,
        "content": "",
        "tags": tags,
    }
    return ev, cap, truncated


def merge_mute_states(states):
    """Union overlay of dict-of-sets mute states (spec formula:
    mute_effective = 10000 ∪ ⋃(enabled 30029 sets))."""
    merged = {k: set() for k in MUTE_TAG_ORDER}
    for state in states or ():
        for key in MUTE_TAG_ORDER:
            merged[key] |= set((state or {}).get(key) or ())
    return merged


def merge_mute_set_record(records, record):
    """Replaceable-event upsert for 30029 sets, keyed by coordinate: highest
    created_at wins; an exact created_at tie resolves on the event id so a
    relay re-delivery of a same-second edit is deterministic. None records
    (unparseable sets) are ignored."""
    if not record or not record.get("coord"):
        return records
    old = records.get(record["coord"])
    if old is None:
        records[record["coord"]] = record
        return records
    if (record.get("created_at", 0), record.get("id", "")) >= (
        old.get("created_at", 0),
        old.get("id", ""),
    ):
        records[record["coord"]] = record
    return records


# --- visibility decisions --------------------------------------------------
# Word-mute decision (parent open question, t_db7541ea): NIP-51 says only
# "lowercase string", so gnostr keeps the semantics the shipped 10000 guard
# already has — the muted word is a lowercased SUBSTRING of event content.
# Token matching was rejected: it silently misses punctuation-attached spam
# ("buy!!! now") that substring matching catches, and the shipped guard is
# substring, so a subscribed set cannot behave differently from the user's
# own word mutes.


class ShieldMatch(NamedTuple):
    """Which rule hid an event, with provenance. `origin` is 'own' for the
    user's kind-10000 entry and 'set' for a subscribed kind-30029 set; the
    set fields (coord/author/d/title) are empty for own-list matches."""

    origin: str
    tag_type: str
    value: str
    coord: str = ""
    set_author: str = ""
    set_d: str = ""
    set_title: str = ""


# --- keyword-filter-v1: WordSnapshot (migration step 1, pre-warm) ----------
# normalize_text(word) per event per word is the dominant cost of a large
# mute list (bench: 1500 words = 10.17 ms/event on the phone; the words are
# constant between mute_ver bumps, so normalize them ONCE and reuse). The
# snapshot travels inside the state dict under the reserved key below —
# every other consumer (merge_mute_states, mute_list_build,
# Database.set_mute_state) reads only the MUTE_TAG_ORDER keys, so the
# snapshot can never leak into a published 10000 or the db JSON round-trip.

WORD_SNAPSHOT_KEY = "_word_snapshot"


class WordSnapshot(NamedTuple):
    """Pre-normalized word cache for the word rung (keyword-filter-v1 §5).

    `words` mirrors the source container verbatim (same elements, same
    iteration order); `norm_pairs` holds (word, normalize_text(word)) for
    the truthy words in that same order. Order preservation is load-bearing:
    the word rung returns the FIRST match and a freshly-parsed state's word
    container is a set whose iteration order the shipped loop already
    follows — sorting here would change which word is reported (V6)."""

    words: tuple
    norm_pairs: tuple


def word_snapshot(words) -> WordSnapshot:
    """Build the pre-normalized (word, normalize_text(word)) pairs once.

    Pure. Callers rebuild ONLY on a mute_ver bump (the FLX3 A contract:
    every own-list edit / overlay change bumps the version) and attach the
    result via state_with_word_snapshot()."""
    words = tuple(words or ())
    return WordSnapshot(words, tuple((w, normalize_text(w)) for w in words if w))


def state_with_word_snapshot(state):
    """`state` with a WordSnapshot attached (a shallow copy when it has
    words and no snapshot yet; the same dict otherwise). The word rung of
    mute_state_match consumes the snapshot when present and falls back to
    the shipped per-event normalize_text loop when absent — output is
    byte-identical either way (V6)."""
    state = state or {}
    if WORD_SNAPSHOT_KEY in state or not state.get("word"):
        return state
    out = dict(state)
    out[WORD_SNAPSHOT_KEY] = word_snapshot(state["word"])
    return out


def mute_state_match(state, ev):
    """(tag_type, value) of the first rule in `state` that hides `ev`, or
    None. Order is the frozen guard order: p > e(root) > t > word.

    `state` values may be sets (freshly parsed) or sorted lists (a record
    round-tripped through the db's JSON store) — every branch tolerates both
    (the `t` intersection re-sets explicitly; a set & list is a TypeError
    that would kill the feed filter).

    When the state carries a WordSnapshot (see state_with_word_snapshot)
    the word rung reuses its pre-normalized pairs instead of calling
    normalize_text per word per event — byte-identical output, the
    keyword-filter-v1 §5 pre-warm."""
    state = state or {}
    if ev.get("pubkey") in (state.get("p") or ()):
        return ("p", ev.get("pubkey"))
    root = next((t[1] for t in ev.get("tags") or [] if t and t[0] == "e"), None)
    if root and root in (state.get("e") or ()):
        return ("e", root)
    ev_hashtags = {
        t[1].lower() for t in ev.get("tags") or [] if t and t[0] == "t" and len(t) > 1
    }
    hit = ev_hashtags & {str(t).lower() for t in (state.get("t") or ())}
    if hit:
        return ("t", sorted(hit)[0])
    content = (ev.get("content") or "").lower()
    for word in state.get("word") or ():
        if word and word in content:
            return ("word", word)
    # spam-rungs-v1 rung 1: homoglyph-normalized second pass, reached ONLY
    # when the shipped lowercase substring pass above missed — strictly
    # additive, the locked substring decision is untouched. Catches "frеe"
    # (Cyrillic ie U+0435) evading a "free" mute. BOTH sides normalize: a
    # mute word typed with homoglyphs still catches plain content.
    snapshot = state.get(WORD_SNAPSHOT_KEY)
    if snapshot is not None:
        # keyword-filter-v1 §5 pre-warm: words were normalized once at
        # snapshot build; same filtered set, same order as the shipped loop
        # below, so the first reported word is identical (V6).
        if snapshot.norm_pairs:
            norm_content = normalize_text(ev.get("content") or "")
            for word, nword in snapshot.norm_pairs:
                if nword and nword in norm_content:
                    return ("word", word)
        return None
    words = [w for w in (state.get("word") or ()) if w]
    if words:
        norm_content = normalize_text(ev.get("content") or "")
        for word in words:
            nword = normalize_text(word)
            if nword and nword in norm_content:
                return ("word", word)
    return None


def mute_set_match(own_state, set_records, ev):
    """Community Shield visibility check (proposal P1): an event is hidden
    when the user's OWN 10000 state matches it, or when ANY subscribed,
    enabled 30029 set matches it. Returns the ShieldMatch (own wins, then
    sets in subscription order) so the UI can name the set and its author;
    None when nothing matches. `set_records` is an iterable of records from
    parse_shareable_mute_set (already filtered to enabled + capped).

    Mute Carrier Bridge (proposal P3): a record may carry `origin` (e.g.
    'friend' for a friend kind-10000 list, coord 'friend:<pubkey>'); the
    match reports that origin so the UI can attribute the hide. Own-list
    priority and record order are unchanged."""
    hit = mute_state_match(own_state, ev)
    if hit is not None:
        return ShieldMatch("own", hit[0], hit[1])
    for rec in set_records or ():
        hit = mute_state_match(rec.get("state"), ev)
        if hit is not None:
            return ShieldMatch(
                rec.get("origin") or "set",
                hit[0],
                hit[1],
                rec.get("coord", ""),
                rec.get("author", ""),
                rec.get("d", ""),
                rec.get("title", ""),
            )
    return None


def mute_effective(own_state, set_records):
    """mute_effective = 10000 ∪ ⋃(enabled 30029 sets) — the union form, for
    callers that only need yes/no. Prefer mute_set_match for provenance."""
    return merge_mute_states([own_state] + [r.get("state") for r in set_records or ()])


# --- memory bound (Librem 5): a subscribed set is one small replaceable
# event, but a user can subscribe to many. Total overlay tags are capped;
# sets past the cap are not applied and the UI reports 'N sets active'.
MAX_OVERLAY_TAGS = 10000


def overlay_sets(set_records, disabled_coords=(), cap=MAX_OVERLAY_TAGS):
    """Apply per-set enable toggles and the tag cap. Returns
    (active_records, dropped_count, total_tags). Sets keep subscription
    order; a set that would cross the cap is dropped whole (never partially
    applied) so a curator's set is either in effect or not."""
    active, total, dropped = [], 0, 0
    disabled = set(disabled_coords or ())
    for rec in set_records or ():
        if not rec or rec.get("coord") in disabled:
            continue
        size = sum(len(rec.get("state", {}).get(k, ())) for k in MUTE_TAG_ORDER)
        if total + size > cap:
            dropped += 1
            continue
        total += size
        active.append(rec)
    return active, dropped, total


def resolve_sets_req(coords, authors_per_req=50, limit=200):
    """REQ filters that resolve '30029:<author>:<d>' coordinates from the
    DEFAULT RELAY POOL only (v1 decision: no author outbox/10002 chase —
    the 11-30 evidence shows outbox fetch adds latency without reach).
    Chunked by author so no single REQ carries a huge '#d' list; each filter
    is a plain NIP-01 REQ dict."""
    parsed = []
    for coord in coords or ():
        hit = parse_mute_set_coord(coord)
        if hit is not None:
            parsed.append(hit)
    authors = []
    for author, _d in parsed:
        if author not in authors:
            authors.append(author)
    step = max(1, authors_per_req)
    out = []
    for i in range(0, len(authors), step):
        chunk = authors[i : i + step]
        chunk_set = set(chunk)
        d_tags = sorted({d for author, d in parsed if author in chunk_set})
        out.append(
            {
                "kinds": [KIND_SHAREABLE_MUTE_SETS],
                "authors": chunk,
                "#d": d_tags,
                "limit": limit,
            }
        )
    return out


# ---------------------------------------------------------------------------
# NIPW Mute Carrier Bridge (proposal P3, spec nipw-mute-carrier-bridge-v1):
# a followed friend's PUBLIC kind-10000 mute list as a second carrier.
# kind-10000 is NOT addressable, so a 10026 cannot a-tag it — the bridge is a
# separate follow-only snapshot REQ per friend, and each friend list becomes
# an additional list_id 'friend:<pubkey>' handed to the pinned filter ABI
# (apply_mute_filter / mute_set_match) so house priority order (own list
# first) and the total-cap guard (overlay_sets) apply unchanged.
# Pure functions — the client/db own fetch + persistence.
# ---------------------------------------------------------------------------

FRIEND_LIST_ID_PREFIX = "friend:"


def friend_list_id(pubkey):
    """Bridge list_id for a friend's kind-10000 list: 'friend:<pubkey-hex>'.
    '' for anything that is not 64-hex (never a silent partial id)."""
    pk = str(pubkey or "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", pk):
        return ""
    return FRIEND_LIST_ID_PREFIX + pk


def friend_bridge_reqs(follow_hexes, self_pubkey=None):
    """REQ filters for the bridge: one follow-only snapshot REQ per friend,
    each exactly the pinned shape {"kinds":[10000],"authors":[<friend>],
    "limit":1}. One REQ per friend (not one REQ with all authors): 'limit'
    is global in NIP-01, so a multi-author filter with limit 1 would deliver
    a single friend's list; kind-10000 is replaceable, so the per-author REQ
    is the correct latest-list snapshot. Non-hex entries and self are
    dropped; order preserved, deduped."""
    seen = set()
    out = []
    for pk in follow_hexes or ():
        pk = str(pk or "").lower()
        if not re.fullmatch(r"[0-9a-f]{64}", pk):
            continue
        if self_pubkey and pk == str(self_pubkey).lower():
            continue
        if pk in seen:
            continue
        seen.add(pk)
        out.append({"kinds": [KIND_MUTES], "authors": [pk], "limit": 1})
    return out


def parse_friend_mute_list(ev):
    """Friend kind-10000 event -> overlay record keyed by list_id
    'friend:<pubkey>', shaped like parse_shareable_mute_set so it flows
    through overlay_sets / mute_set_match unchanged. PUBLIC tags only:
    parse_mute_event reads tags, and a friend's private entries are
    NIP-44-encrypted in content — unreadable by design, never an error.
    None for non-10000 events or non-hex authors."""
    if not ev or ev.get("kind") != KIND_MUTES:
        return None
    list_id = friend_list_id(ev.get("pubkey"))
    if not list_id:
        return None
    return {
        "list_id": list_id,
        "origin": "friend",
        "coord": list_id,
        "author": ev["pubkey"].lower(),
        "d": "",
        "title": "",
        "id": ev.get("id", ""),
        "created_at": int(ev.get("created_at") or 0),
        "state": parse_mute_event(ev),
    }


def hidden_reason_label(match, petname=""):
    """Hidden-reason attribution label (pinned copy, proposal P3):
    \"hidden by word '...' from @petname's mute list\" for a friend-list
    match. Own-list matches keep the plain form; subscribed sets name the
    set. '' when nothing matched. The friend copy says 'mute list' — set
    terminology is forbidden for the bridge: kind-10000 sharing is outside
    the NIP-51 subscribed-set machinery and must not be taught as a spec
    pattern."""
    if match is None:
        return ""
    rule = f"{match.tag_type} '{match.value}'"
    if match.origin == "friend":
        who = petname or match.set_author[:8]
        return f"hidden by {rule} from @{who}'s mute list"
    if match.origin == "set":
        return f"hidden by {rule} from set '{match.set_title or match.set_d}'"
    return f"hidden by {rule}"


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


def event_from_feed_row(row):
    """FeedModel row (sqlite row from `SELECT e.*`, tags as JSON TEXT) -> the
    event dict shape mute_state_match consumes.

    Tolerant by design: a row missing a column or a malformed tags column
    matches as if it had no tags — the Community Shield filter must never
    raise inside FeedModel's hidden-set loop.
    """
    if row is None:
        row = {}

    def _get(key, default):
        try:
            value = row[key]
        except Exception:
            return default
        return default if value is None else value

    tags = _get("tags", [])
    if isinstance(tags, (bytes, bytearray)):
        tags = tags.decode("utf-8", "replace")
    if isinstance(tags, str):
        try:
            tags = json.loads(tags)
        except Exception:
            tags = []
    return {
        "id": _get("id", ""),
        "pubkey": _get("pubkey", ""),
        "kind": _get("kind", 0),
        "created_at": _get("created_at", 0),
        "content": _get("content", ""),
        "tags": [t for t in (tags or []) if isinstance(t, list)],
    }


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
