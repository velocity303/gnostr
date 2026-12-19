"""GNOSTR-REP: portable reputation reader (Miku proposal P3, approved 2026-12-17).

READER ONLY — no writes, no publishing (card scope). The wire pattern is the
addressable "reputation lives beside the subject" model pioneered by Mostro:

  * Mostro rating events (kind 38384, MostroP2P/mostro src/nip33.rs
    new_rating_event + mostro-core src/rating.rs): published by the service
    key, addressable `d` = pubkey of the USER BEING RATED, content empty,
    aggregate snapshot tags `total_reviews`, `total_rating`, `last_rating`,
    `max_rate`, `min_rate` (rating range 1..5, mostro-core MIN/MAX_RATING).
    All feedback about a pubkey is therefore findable with one `#d` filter —
    portable with the user, not with the service. NOTE: the digest's NIP-88
    cite was wrong; NIP-88 is Polls.

  * gnostr-native endorsements (kind 38386, gnostr-app-specific — chosen in
    the unclaimed slot beside Mostro's family: NIP-69 orders use 38383,
    Mostro rating 38384, Mostro info 38385; all four are addressable
    30000-39999 and 38386 is absent from the NIPs registry). Signed by the
    endorsing user, `d` = subject pubkey, optional `rating` tag (1..5),
    optional `t` tag type label ('traded', 'verified', ...), content free
    text. A later writer card will publish these; this reader already parses
    them.

Ingest posture: house event verifier (id recompute + BIP-340 via
zaps.request.verify_event_sig — same gate as 9735 receipts, 39000 group
metadata and 39089 packs). An unverified or malformed event is dropped
silently: indistinguishable from absent.

Aggregation: one entry per source (latest event per signer wins — Mostro
snapshots are replaceable, native endorsements are per-rater), overall avg
is review-count weighted. Source attribution is preserved so the UI can name
where each rating came from; the trust_shield ladder decides which sources
count (client.trust_shield_decide on the SOURCE pubkey — see profile_view).
"""

import re

_HEX64 = re.compile(r"\A[0-9a-f]{64}\Z")

# Wire kinds. Literal ints in client.py's ingest branch (tier-1 ast-extract
# rule: _handle_event is compiled without module imports).
MOSTRO_RATING_KIND = 38384
ENDORSE_KIND = 38386
FEEDBACK_KINDS = (MOSTRO_RATING_KIND, ENDORSE_KIND)

MIN_RATING = 1
MAX_RATING = 5

# Hard cap on stored endorsement text (UI shows ellipsized; relay abuse
# guard — Mostro snapshots carry empty content, endorsements are short
# human notes by design).
MAX_COMMENT_LEN = 280
MAX_TYPE_LEN = 32


def _tag_values(tags, key):
    return [t[1] for t in tags if isinstance(t, list) and len(t) > 1 and t[0] == key]


def _int_tag(tags, key):
    """First int value of tag `key`, or None. bool is rejected (isinstance
    True passes int checks — an accidental bool tag is malformed here)."""
    for v in _tag_values(tags, key):
        if isinstance(v, str) and v.lstrip("-").isdigit():
            try:
                return int(v)
            except ValueError:
                return None
    return None


def _float_tag(tags, key):
    for v in _tag_values(tags, key):
        try:
            return float(v)
        except (TypeError, ValueError):
            continue
    return None


def parse_feedback_event(event, verify=True):
    """Validate + normalize one feedback event into a DB row dict, or None.

    None means 'drop silently' (house posture): wrong kind, missing/dirty
    `d` subject tag, out-of-range rating numbers, or a failing house
    verifier. `verify=False` exists for test fixtures only — the ingest
    path always verifies (a lying relay cannot forge reputation by copying
    pubkey fields).
    """
    if not isinstance(event, dict):
        return None
    kind = event.get("kind")
    if kind not in FEEDBACK_KINDS:
        return None

    source = event.get("pubkey")
    eid = event.get("id")
    created_at = event.get("created_at")
    if not (isinstance(source, str) and _HEX64.match(source)):
        return None
    if not (isinstance(eid, str) and _HEX64.match(eid)):
        return None
    if (
        not isinstance(created_at, int)
        or isinstance(created_at, bool)
        or created_at <= 0
    ):
        return None

    d_values = _tag_values(event.get("tags") or [], "d")
    if len(d_values) != 1:
        # Addressable reputation: exactly one d tag = subject pubkey. A
        # missing or duplicated d is malformed (mostro-core sets d via
        # create_event's identifier argument exactly once).
        return None
    subject = d_values[0]
    if not (isinstance(subject, str) and _HEX64.match(subject)):
        return None

    if verify:
        from .zaps.request import verify_event_sig

        if not verify_event_sig(event):
            return None

    tags = event.get("tags") or []
    if kind == MOSTRO_RATING_KIND:
        # Snapshot vector (rating.rs to_tags): total_reviews int >= 0;
        # total_rating float in [MIN, MAX] whenever reviews > 0.
        reviews = _int_tag(tags, "total_reviews")
        if reviews is None or reviews < 0:
            return None
        avg = _float_tag(tags, "total_rating")
        if reviews > 0 and avg is None:
            return None
        if avg is not None and not (MIN_RATING <= avg <= MAX_RATING):
            return None
        last = _int_tag(tags, "last_rating")
        if last is not None and not (MIN_RATING <= last <= MAX_RATING):
            return None
        return {
            "event_id": eid,
            "subject": subject,
            "source": source,
            "kind": kind,
            "reviews": reviews,
            "avg": avg,
            "last_rating": last,
            "created_at": created_at,
            "comment": "",
            "etype": "",
        }

    # ENDORSE_KIND — per-rater endorsement.
    rating = _int_tag(tags, "rating")
    if rating is not None and not (MIN_RATING <= rating <= MAX_RATING):
        return None
    types = _tag_values(tags, "t")
    etype = types[0][:MAX_TYPE_LEN] if types and isinstance(types[0], str) else ""
    content = event.get("content")
    if content is None:
        content = ""
    if not isinstance(content, str):
        return None
    return {
        "event_id": eid,
        "subject": subject,
        "source": source,
        "kind": kind,
        "reviews": 1,
        "avg": float(rating) if rating is not None else None,
        "last_rating": rating,
        "created_at": created_at,
        "comment": content[:MAX_COMMENT_LEN],
        "etype": etype,
    }


def aggregate(rows):
    """Combine normalized rows into {count, avg, sources}.

    Latest event per source wins (Mostro snapshot replaceability; native
    per-rater endorsements update in place). Overall avg is weighted by
    each source's review count; sources whose avg is unknown (unrated
    endorsements) contribute to count but not to the weighted mean.
    sources: [{source, reviews, avg, kind, created_at}] newest-weighted
    order (reviews desc, then created_at desc) for the attribution list.
    """
    latest = {}
    for r in rows or []:
        cur = latest.get(r["source"])
        if cur is None or (r["created_at"], r["event_id"]) > (
            cur["created_at"],
            cur["event_id"],
        ):
            latest[r["source"]] = r
    sources = sorted(
        latest.values(), key=lambda r: (-r["reviews"], -r["created_at"], r["event_id"])
    )
    weighted_num = 0.0
    weighted_den = 0
    count = 0
    for r in sources:
        count += r["reviews"]
        if r["avg"] is not None and r["reviews"] > 0:
            weighted_num += r["avg"] * r["reviews"]
            weighted_den += r["reviews"]
    avg = weighted_num / weighted_den if weighted_den else None
    return {"count": count, "avg": avg, "sources": sources}


def chip_label(agg):
    """One-line chip text for the profile row (plain technical text — no
    vocab key needed; '★ n.n · m' is mode-neutral on friendly and
    technical alike)."""
    if not agg or not agg["sources"] or agg["count"] <= 0:
        return ""
    if agg["avg"] is not None:
        return f"★ {agg['avg']:.1f} · {agg['count']} rating" + (
            "s" if agg["count"] != 1 else ""
        )
    return f"{agg['count']} endorsement" + ("s" if agg["count"] != 1 else "")
