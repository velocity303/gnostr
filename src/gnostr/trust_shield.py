# src/gnostr/trust_shield.py
"""trust-shield-v1 — WoT spam collapse protocol core (spec trust-shield-v1).

Pure protocol logic, NO GTK: rank-event validation (R1-R7), staleness,
policy decisions, relay-hint validation, kind-10040 discovery parsing and
REQ construction. The client owns the fetch orchestration; the UI owns
rendering. Golden acceptance floor: tests/test_trust_shield.py against
tests/fixtures/trust_shield_test_vectors.json.

Everything here is inert unless GSettings `trust-shield` is true (default
false) — flag-off must be byte-for-byte the pre-feature behavior.
"""

import re
from collections import deque
from urllib.parse import urlsplit

from gnostr.zaps.request import verify_event_sig

RANK_KIND = 30382  # NIP-85 rank event (addressable, d-tag = subject pubkey)
DISCOVERY_KIND = 10040  # NIP-85 rank-provider discovery
RANK_TAG = "30382:rank"  # kind-10040 tag naming a rank provider

_HEX64 = re.compile(r"^[0-9a-f]{64}$")

# decision outcomes
NORMAL = "normal"
COLLAPSE = "collapse"

# bot-guard-v1: reply-timing rung parameters (Amethyst v1.22.0 reference:
# 5 s default, 0..60 s user window)
BOT_GUARD_DEFAULT_WINDOW_S = 5
BOT_GUARD_WINDOW_MAX = 60


def parse_rank_event(ev, provider_pk):
    """Validate one kind-30382 rank event against spec rules R1-R5.

    Returns {"subject", "rank", "created_at", "event_id", "extra_tags"} or
    None (drop the EVENT, never the subject — R7: an absent subject is
    'no rank', which is NOT rank 0).

    R1 kind == 30382 and signer == the configured provider pubkey.
    R2 gnostr's own id-recompute + schnorr gate (verify_event_sig) — the
       spec's NIP-85 'signed by provider' wording, enforced locally.
    R3 exactly one d tag, 64-char lowercase hex (the subject).
    R4 exactly one rank tag, integer 0..100.
    R5 created_at present (kept as rank_updated).
    """
    try:
        if ev.get("kind") != RANK_KIND or ev.get("pubkey") != provider_pk:
            return None  # R1
        tags = ev.get("tags") or []
        created_at = ev.get("created_at")
    except AttributeError:
        return None
    if not isinstance(created_at, int):
        return None  # R5
    if not verify_event_sig(ev):
        return None  # R2
    ds = [
        t[1]
        for t in tags
        if isinstance(t, (list, tuple)) and len(t) >= 2 and t[0] == "d"
    ]
    if len(ds) != 1 or not _HEX64.match(ds[0]):
        return None  # R3
    rs = [
        t[1]
        for t in tags
        if isinstance(t, (list, tuple)) and len(t) >= 2 and t[0] == "rank"
    ]
    if len(rs) != 1:
        return None  # R4
    try:
        rank = int(rs[0])
    except (TypeError, ValueError):
        return None
    if not 0 <= rank <= 100:
        return None  # R4
    return {
        "subject": ds[0],
        "rank": rank,
        "created_at": created_at,
        "event_id": ev.get("id"),
        "extra_tags": [
            t
            for t in tags
            if isinstance(t, (list, tuple)) and t and t[0] not in ("d", "rank")
        ],
    }


def select_rank(rows):
    """R6: highest rank_updated wins; ties broken by lexicographically
    largest event id (determinism). `rows` = dicts with rank,
    rank_updated, event_id. Returns int rank or None."""
    best = None
    for r in rows:
        key = (r["rank_updated"], r.get("event_id") or "")
        if best is None or key > best[0]:
            best = (key, r["rank"])
    return best[1] if best else None


def is_stale(rank_updated, max_age_days, now):
    """§2 staleness: a row older than max-age-days is refetch-eligible;
    until the refetch lands the stale rank keeps deciding (no flicker)."""
    return now - rank_updated > max_age_days * 86400


# curation-packs P1 §8.4: NostrClient in-memory TTL, positives AND negatives.
RANK_TTL_S = 3600


class RankTTLCache:
    """§8.4 (curation-packs): in-memory rank cache keyed by
    (provider, subject). Positives (rank int) and negatives (None =
    'provider answered: no rank for X') both live ttl_s (1 h). Negatives
    are load-bearing: the §8 trigger is 'author has no fresh cache entry',
    so without them every render of an unrated author re-fires a batch
    REQ. Entries expire lazily on read — no timer, no thread. GTK-free by
    construction (pure dict), so tier-1 tests drive it directly."""

    def __init__(self, ttl_s=RANK_TTL_S):
        self.ttl_s = ttl_s
        self._entries = {}  # (provider, subject) -> (rank_or_None, expires_at)

    def get(self, provider, subject, now):
        """Return (hit, rank). hit=False means 'no fresh entry' — the
        caller falls back to the DB / fetch path."""
        entry = self._entries.get((provider, subject))
        if entry is None:
            return False, None
        rank, expires_at = entry
        if now >= expires_at:
            del self._entries[(provider, subject)]
            return False, None
        return True, rank

    def put(self, provider, subject, rank, now):
        """rank=None stores a negative ('provider has no rank for X')."""
        self._entries[(provider, subject)] = (rank, now + self.ttl_s)

    def clear(self):
        self._entries.clear()


def clamp_bot_window(window_s):
    """nipw-bot-guard-v1: clamp the reply window to 0..60 s —
    max(0, min(60, w)). A non-numeric value falls back to the 5 s default."""
    try:
        w = int(window_s)
    except (TypeError, ValueError):
        w = BOT_GUARD_DEFAULT_WINDOW_S
    return max(0, min(BOT_GUARD_WINDOW_MAX, w))


def parent_event_id(reply_event):
    """Direct parent of a reply via the house e-tag convention (root-first,
    parent-last, NIP-10 positional): the LAST e-tag wins — same chain the
    thread tree uses. Returns the parent event id, or None when the event
    carries no e-tag (a root post is not a reply)."""
    try:
        tags = reply_event.get("tags") or []
    except AttributeError:
        return None
    parent = None
    for t in tags:
        if isinstance(t, (list, tuple)) and len(t) >= 2 and t[0] == "e":
            parent = t[1]
    return parent


def bot_candidate(reply_event, parent_created_at, window_s, followed):
    """nipw-bot-guard-v1: True when a kind-1 reply from an UNFOLLOWED
    author lands within window_s (clamped 0..60) of its resolvable
    parent. Everything else is never a candidate: follows, kinds 4/44
    (DMs), non-replies (kind != 1), an unresolvable parent
    (parent_created_at None — cost-safe default), a reply older than its
    parent (negative delta), or a delta beyond the window. Pure — the
    caller resolves the parent timestamp via the e-tag chain + DB."""
    if followed:
        return False
    try:
        if reply_event.get("kind") != 1:
            return False  # kinds 4/44 and non-replies are never gated
        created_at = reply_event.get("created_at")
    except AttributeError:
        return False
    if parent_event_id(reply_event) is None:
        return False  # no e-tag = root post, not a reply: never gated
    if not isinstance(created_at, int) or not isinstance(parent_created_at, int):
        return False  # parent unresolvable -> NOT gated (v2 vector case 5)
    delta = created_at - parent_created_at
    return 0 <= delta <= clamp_bot_window(window_s)


class TrustShieldPolicy:
    """§3.3 decision ladder, pure. E1 self, E2 follows, bot-guard rung
    (nipw-bot-guard-v1), E3 no-rank, E4 rank >= threshold -> normal;
    otherwise collapse."""

    def __init__(self, threshold, follows, self_pk):
        self.threshold = threshold
        self.follows = follows
        self.self_pk = self_pk

    def decide(self, author_pk, rank, bot_guarded=False):
        if author_pk == self.self_pk:
            return NORMAL  # E1
        if author_pk in self.follows:
            return NORMAL  # E2
        if bot_guarded:
            # bot-guard rung (nipw-bot-guard-v1): AFTER E2 (follows) and
            # BEFORE the rank-None rung, so unknown-rank bot spam still
            # collapses. bot_guarded is only ever True while the
            # 'trust-shield-bot-guard' flag is on — flag-off keeps the
            # ladder byte-for-byte identical.
            return COLLAPSE
        if rank is None:
            return NORMAL  # E3 (absent != 0)
        if rank >= self.threshold:
            return NORMAL  # E4
        return COLLAPSE


def normalize_relay_hint(hint):
    """§1.2: validate a kind-10040 relay hint. ws:// or wss:// scheme, a
    parseable hostname containing a dot (rejects 'ws://tapestry/relay'),
    one trailing '/' stripped. Returns the normalized URL or None (the
    hint is then simply absent)."""
    if not isinstance(hint, str):
        return None
    hint = hint.strip()
    try:
        parts = urlsplit(hint)
        host = parts.hostname or ""
    except ValueError:
        return None
    if parts.scheme not in ("ws", "wss") or "." not in host:
        return None
    if not parts.netloc:
        return None
    out = hint.rstrip("/")
    return out or None


def parse_discovery_entries(ev):
    """kind-10040 -> list of (provider_pk, relay_hint_or_None). Only the
    exact tag '30382:rank' counts (§1.2); other tags are ignored. The
    optional third element is the answer-relay hint (validated)."""
    out = []
    try:
        tags = ev.get("tags") or []
    except AttributeError:
        return out
    for t in tags:
        if not isinstance(t, (list, tuple)) or len(t) < 2:
            continue
        if t[0] != RANK_TAG:
            continue
        provider = t[1]
        if not _HEX64.match(provider or ""):
            continue
        hint = normalize_relay_hint(t[2]) if len(t) >= 3 else None
        out.append((provider, hint))
    return out


def rank_candidates(subject_entries):
    """Aggregate discovery entries into provider candidates (§1.2 step 3).

    `subject_entries`: {subject_pk: [(provider_pk, relay_or_None), ...]}.
    Returns a list sorted by number of distinct subjects listing the
    provider (desc, then provider pk for determinism), each:
    {"provider", "listed_by": set, "relay": most-common-valid-hint|None}.
    """
    providers = {}
    for subject, entries in subject_entries.items():
        seen = set()
        for provider, relay in entries:
            if provider in seen:
                continue  # one listing per subject per provider
            seen.add(provider)
            slot = providers.setdefault(
                provider, {"provider": provider, "listed_by": set(), "relays": {}}
            )
            slot["listed_by"].add(subject)
            if relay:
                slot["relays"][relay] = slot["relays"].get(relay, 0) + 1
    out = sorted(
        providers.values(), key=lambda p: (-len(p["listed_by"]), p["provider"])
    )
    for p in out:
        ranked = sorted(p["relays"].items(), key=lambda kv: (-kv[1], kv[0]))
        p["relay"] = ranked[0][0] if ranked else None
    return out


def rank_req_filters(provider, subjects):
    """§4 REQ filter for a rank batch: authors=[provider], kinds=[30382],
    #d = subjects (max 50 per batch — caller chunks). Byte-shape is
    pinned by the golden expected_rank_fetch_req_example."""
    return {"authors": [provider], "kinds": [RANK_KIND], "#d": list(subjects)[:50]}


# --- nipw2026-1210-spam-rungs-v1: cross-account duplicate rung -------------
# Rolling-window duplicate detector: identical normalized content from
# >= DUPLICATE_AUTHOR_THRESHOLD distinct NON-FOLLOWED authors inside the
# last DUPLICATE_WINDOW_MAX_EVENTS feed observations collapses every event
# carrying that digest. Verdict posture: COLLAPSE (not hide) — same as a
# low rank. Window STATE lives with the caller (the client feeds it
# rendered feed events); everything here stays pure / GTK-free.
# Window size is open question (a) of the spec: event-count now, revisit
# with a time bound after a week of live feed replay.

DUPLICATE = "duplicate"  # rung name (renders as COLLAPSE posture)
DUPLICATE_WINDOW_MAX_EVENTS = 500
DUPLICATE_AUTHOR_THRESHOLD = 3


class DuplicateWindow:
    """Bounded rolling window of (digest, author) observations.
    distinct_authors returns the authors with >= 1 observation still inside
    the window; entries are reference-counted so re-observing one pair
    never evicts another author's copy."""

    def __init__(self, max_events=DUPLICATE_WINDOW_MAX_EVENTS):
        self.max_events = max_events
        self._events = deque()
        self._counts = {}  # digest -> {author: in-window count}

    def observe(self, digest, author_pk):
        self._events.append((digest, author_pk))
        slot = self._counts.setdefault(digest, {})
        slot[author_pk] = slot.get(author_pk, 0) + 1
        while len(self._events) > self.max_events:
            old_digest, old_author = self._events.popleft()
            slot = self._counts.get(old_digest)
            if slot is not None:
                slot[old_author] -= 1
                if slot[old_author] <= 0:
                    del slot[old_author]
                if not slot:
                    del self._counts[old_digest]

    def distinct_authors(self, digest):
        return set(self._counts.get(digest, ()))


def duplicate_candidate(unfollowed_authors, threshold=DUPLICATE_AUTHOR_THRESHOLD):
    """Pure rung predicate: True when >= threshold distinct NON-FOLLOWED
    authors carry one digest inside the window. Followed authors are
    excluded by the caller — E2 already returns NORMAL for follows, so a
    followed author never reaches the rung with their own event and can
    never count toward collapsing someone else's blast."""
    return unfollowed_authors >= threshold
