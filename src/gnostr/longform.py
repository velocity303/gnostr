"""NIPW P1 long-form data layer (spec nipw2026-11-longform-v1) — kind-30023
articles, kind-1111 comments, kind-31234 draft wraps.

GTK-free, network-free parsing + REQ-filter builders + client-side matching.
The client wires these into opt-in section fetches (never the main kind-1
feed — agentic-flood posture); the follow-on UI card consumes ArticleCard /
CommentInfo / DraftEntry rows.

Probe audit 2026-11-23 (live `nak` REQ sweep, 4 relays: nos.lol,
relay.snort.social, nostr.wine, relay.primal.net — raw evidence stored with
the P1 card) answers the spec's three open questions and corrects two
filter choices the spec could not know before the audit:

1. #K filter support: relays accept the literal key "K" in a REQ filter but
   resolve it against the *kind slot* of K tags (khatru semantics); a
   #K:[64-hex event id] returns 0 events on 4/4 relays. Live 1111 comments
   carry K holding the parent KIND ("30023"), not the article id. Primary
   comment REQ therefore uses #E:[article_id] + #A:[article_address] — both
   live-verified 4/4 — instead of the spec's #K:[article_id].
2. `authors` matches the event AUTHOR, not the comment target: 46/46
   comments returned by authors=[pubkey...] were authored by the queried
   pubkeys. The spec-literal fallback authors=[article author] therefore
   recovers only the author's own replies; the fallback REQ carries that
   filter AND a broad recent-1111 filter in the same REQ so the spec's
   client-side K-tag matching can actually recover comments *targeting*
   the article on a relay with broken tag filtering.
3. Image policy: 100% of sampled live 30023 covers were https URLs (0
   http/relative/other) — the https-only policy (drop cover otherwise)
   cannot regress a real feed.
4. Legacy 30024 drafts: 7 live on nos.lol (other users'), 0 on our own
   test account; they are plaintext, unwrapped drafts. Own drafts in the
   wild are 31234 wraps, so v1 reads only 31234 — 30024 is defined for
   documentation but not queried (spec's "not worth reading" leaning,
   confirmed).

NIP-22/NIP-26 case discipline (spec requirement): uppercase K/E/A/P are
ROOT pointers (the article), lowercase k/e/a/p are PARENT pointers (the
immediately preceding comment). Both are kept distinct in CommentInfo;
article matching considers every candidate binding value of both sets.

Compose builders (spec lfcompose-v1 §4): slugify + build_draft_wrap +
build_article_template produce the UNSIGNED templates the compose UI signs
via the signed-then-gated boundary (client.save_draft / publish_article own
signing). build_draft_wrap NIP-44-encrypts the inner draft to SELF with the
same conversation key parse_draft_event reads back — write path and read
path are pinned byte-exact by the spec's V1–V6 vectors.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from . import nip44, nostr_utils

# --- kinds ---------------------------------------------------------------

KIND_COMMENT = 1111  # NIP-22 article comments
KIND_ARTICLE = 30023  # long-form articles (addressable, replaceable on d)
KIND_DRAFT_LEGACY = 30024  # old plaintext drafts — documented, NOT queried
KIND_DRAFT_WRAP = 31234  # NIP-37 private draft wraps

# --- fetch budgets --------------------------------------------------------

ARTICLE_FEED_LIMIT = 30  # opt-in section: 30 cards first (spec)
COMMENT_FETCH_LIMIT = 100  # per relay per phase
COMMENT_FALLBACK_LIMIT = 200  # broad recent-1111 half of the fallback REQ
DRAFT_FETCH_LIMIT = 100  # {"kinds":[31234],"authors":[self],"limit":100}

_HEX64 = re.compile(r"^[0-9a-f]{64}$")


# --- articles ---------------------------------------------------------------


@dataclass
class ArticleCard:
    """A parsed kind-30023 article. `d` is REQUIRED (NIP-33 coordinate —
    without it the event is not addressable and is dropped). title/image/
    summary are optional; image honors the https-only policy."""

    id: str
    pubkey: str
    d: str
    title: str | None
    image: str | None  # https-only cover; anything else dropped
    summary: str | None
    markdown: str
    published_at: int | None  # ["published_at", unix]; None -> created_at
    created_at: int

    @property
    def address(self) -> str:
        return f"{KIND_ARTICLE}:{self.pubkey}:{self.d}"


def parse_article_event(ev) -> ArticleCard | None:
    """Parse a kind-30023 event into an ArticleCard. Returns None for a
    non-article, a d-less event (not addressable), or a malformed one —
    never raises on live junk."""
    try:
        if not isinstance(ev, dict) or ev.get("kind") != KIND_ARTICLE:
            return None
        tags = ev.get("tags") or []
        d = _tag_value(tags, "d")
        if not d:
            return None
        pubkey = str(ev.get("pubkey") or "")
        if not _HEX64.match(pubkey):
            return None
        eid = str(ev.get("id") or "")
        if not _HEX64.match(eid):
            eid = nostr_utils.compute_event_id(ev)
        image = _tag_value(tags, "image")
        if not image.startswith("https://"):
            image = None  # https-only policy (probe: live covers 100% https)
        published_at = _tag_int(tags, "published_at")
        created_at = int(ev.get("created_at") or 0)
        content = ev.get("content")
        return ArticleCard(
            id=eid,
            pubkey=pubkey,
            d=d,
            title=_tag_value(tags, "title") or None,
            image=image,
            summary=_tag_value(tags, "summary") or None,
            markdown=content if isinstance(content, str) else "",
            published_at=published_at,
            created_at=created_at,
        )
    except (KeyError, TypeError, ValueError):
        return None


def article_address(ev) -> str | None:
    """The NIP-33 address (30023:pubkey:d) of a raw 30023 event, or None."""
    try:
        if not isinstance(ev, dict) or ev.get("kind") != KIND_ARTICLE:
            return None
        d = _tag_value(ev.get("tags") or [], "d")
        if not d:
            return None
        return f"{KIND_ARTICLE}:{ev['pubkey']}:{d}"
    except (KeyError, TypeError):
        return None


# --- nlog cross-references (NLOG-BLOGPOST) ----------------------------------
#
# nlog (a Nostr blog CLI) writes references to kind-30023 articles into
# kind-1 notes as:
#
#     nlogpost:<d-tag>:<title>
#
# The d-tag is the article's d-tag (nlog uses the publish timestamp) and the
# title is wrapped in nlog's [[[[...]]]] title markers. The reference carries
# no author pubkey — nlog publishes the article and the referencing note
# under the same key — so the renderer resolves the coordinate against the
# NOTE's author (see renderer._add_nlogpost_card).
NLOGPOST_RE = re.compile(r"nlogpost:(\d+):(\[\[\[\[.+?\]\]\]\]|[^\n]+)")


def parse_nlogpost(text):
    """Find nlog article references in note text.

    Returns a list of (start, end, d_tag, title) tuples ordered by position.
    ``title`` has nlog's [[[[...]]]] wrapper stripped when present; a
    reference whose title is empty after stripping is NOT a match, so the
    caller leaves the raw text alone (graceful degradation).
    """
    out = []
    for m in NLOGPOST_RE.finditer(text or ""):
        title = m.group(2).strip()
        if title.startswith("[[[[") and title.endswith("]]]]"):
            title = title[4:-4].strip()
        if title:
            out.append((m.start(), m.end(), m.group(1), title))
    return out


def article_feed_filter(limit: int = ARTICLE_FEED_LIMIT) -> dict:
    """Opt-in article-section subscription filter (spec: 30 first). The
    caller opens this as its OWN live REQ — the main kind-1 feed is never
    broadened to 30023 (agentic-flood posture)."""
    return {"kinds": [KIND_ARTICLE], "limit": limit}


def dedupe_articles(cards):
    """Edit-replacement for article LISTS: newest-only per (pubkey, d)
    collision (get_event_by_a is the point-query twin of this rule).
    `published_at` wins over `created_at` for recency (an edit that fixes
    published_at must still rank by it); newest-first output."""
    out = {}

    def rank(c):
        return (c.published_at or c.created_at, c.id)

    for c in cards:
        key = (c.pubkey, c.d)
        cur = out.get(key)
        if cur is None or rank(c) > rank(cur):
            out[key] = c
    return sorted(out.values(), key=rank, reverse=True)


# --- comments (NIP-22) ------------------------------------------------------


@dataclass
class CommentInfo:
    """A parsed kind-1111 comment with ROOT and PARENT pointers kept in
    their native case (uppercase = root/article, lowercase = immediate
    parent). `target_refs` is the union of every candidate binding value
    (uppercase E/A/K values + lowercase e/a values) — article matching is
    `target_refs ∩ {article_id, address} != ∅`, which is the spec's
    client-side fallback filter expressed once."""

    id: str
    pubkey: str
    created_at: int
    content: str
    # Uppercase root pointers (NIP-26 style)
    root_id: str | None = None  # uppercase E, or 64-hex uppercase K (vector form)
    root_address: str | None = None  # uppercase A, or addr-valued uppercase K (live form)
    root_kind: str | None = None  # uppercase K holding the parent kind (live form)
    root_pubkey: str | None = None  # uppercase P
    # Lowercase parent pointers (NIP-22)
    parent_id: str | None = None  # lowercase e (comment id, or article id on top-level)
    parent_address: str | None = None  # lowercase a (on top-level comments under an article)
    parent_kind: str | None = None  # lowercase k
    parent_pubkey: str | None = None  # lowercase p
    target_refs: frozenset = field(default_factory=frozenset)


def parse_comment_event(ev) -> CommentInfo | None:
    """Parse a kind-1111 event. Returns None for non-comments and
    malformed events — never raises on live junk."""
    try:
        if not isinstance(ev, dict) or ev.get("kind") != KIND_COMMENT:
            return None
        pubkey = str(ev.get("pubkey") or "")
        if not _HEX64.match(pubkey):
            return None
        tags = ev.get("tags") or []
        root_id = _tag_value(tags, "E") or None
        root_address = _tag_value(tags, "A") or None
        root_kind = None
        k_val = _tag_value(tags, "K")
        if k_val:
            if _HEX64.match(k_val):
                root_id = root_id or k_val  # spec-vector form: K holds the id
            elif ":" in k_val:
                root_address = root_address or k_val  # live form: K holds the addr
            else:
                root_kind = k_val  # live form: K holds the parent KIND
        parent_id = _tag_value(tags, "e") or None
        parent_address = _tag_value(tags, "a") or None
        refs = {
            v
            for v in (
                root_id,
                root_address,
                k_val,
                parent_id,
                parent_address,
                _tag_value(tags, "E"),
                _tag_value(tags, "A"),
            )
            if v
        }
        return CommentInfo(
            id=ev.get("id") or "",
            pubkey=pubkey,
            created_at=int(ev.get("created_at") or 0),
            content=ev.get("content") if isinstance(ev.get("content"), str) else "",
            root_id=root_id,
            root_address=root_address,
            root_kind=root_kind,
            root_pubkey=_tag_value(tags, "P") or None,
            parent_id=parent_id,
            parent_address=parent_address,
            parent_kind=_tag_value(tags, "k") or None,
            parent_pubkey=_tag_value(tags, "p") or None,
            target_refs=frozenset(refs),
        )
    except (KeyError, TypeError, ValueError):
        return None


def comment_matches(comment, article_id: str, address: str | None = None) -> bool:
    """True when a CommentInfo (or raw 1111 event) binds to the article by
    id (E/K/e tags) or address (A/a tags). Accepts raw events for the cheap
    hot path in _handle_event."""
    if isinstance(comment, CommentInfo):
        refs = comment.target_refs
    else:
        info = parse_comment_event(comment)
        if info is None:
            return False
        refs = info.target_refs
    keys = {article_id}
    if address:
        keys.add(address)
    return bool(refs & keys)


def comments_for_article(events, article_id: str, address: str | None = None):
    """Client-side K-tag filter (spec fallback, used in BOTH phases): parse,
    keep comments bound to the article, dedup by id, newest first."""
    out = {}
    for ev in events:
        info = ev if isinstance(ev, CommentInfo) else parse_comment_event(ev)
        if info is None or not info.id:
            continue
        if comment_matches(info, article_id, address):
            out[info.id] = info
    return sorted(out.values(), key=lambda c: (c.created_at, c.id), reverse=True)


def build_comment_event(pubkey, article, content, created_at=None):
    """Unsigned kind-1111 template for a top-level comment on an article
    (NIP-22). `article` is an ArticleCard or a raw 30023 event dict.

    Tags: lowercase parent pointers (a top-level comment's parent IS the
    article) + the uppercase root pointers E/A/K/P — the live-probed khatru
    shape (2026-11-23: relays index #E/#A on those tags; #K matches the
    parent KIND slot, never an event id). This makes the post round-trip
    findable by comments_primary_filters + comment_matches.

    House unsigned-template pattern (groups.build_join_event convention):
    no id/sig — the downstream signer fills both, and
    compute_event_id(template) == id(signed), so an optimistic UI row keyed
    on the template id dedups against the relay echo. Returns None when the
    pubkey or article is malformed (a comment must bind a real addressable
    article — no address, no post).
    """
    try:
        if isinstance(article, dict):
            article_id = str(article.get("id") or "")
            address = article_address(article)
            author_pk = str(article.get("pubkey") or "")
        else:
            article_id = str(getattr(article, "id", "") or "")
            address = getattr(article, "address", None)
            author_pk = str(getattr(article, "pubkey", "") or "")
        if not _HEX64.match(article_id) or not _HEX64.match(str(pubkey or "")):
            return None
        if not address or not author_pk:
            return None
        return nostr_utils.build_event(
            str(pubkey),
            KIND_COMMENT,
            str(content),
            [
                ["e", article_id],
                ["a", address],
                ["k", str(KIND_ARTICLE)],
                ["p", author_pk],
                ["E", article_id],
                ["A", address],
                ["K", str(KIND_ARTICLE)],
                ["P", author_pk],
            ],
            created_at=created_at,
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def comments_primary_filters(
    article_id: str, address: str | None, limit: int = COMMENT_FETCH_LIMIT
):
    """One REQ, two filters: #E:[article_id] and #A:[address]. Live-verified
    4/4 relays 2026-11-23. (The spec's #K:[article_id] was probe-killed:
    khatru relays resolve #K against the K-tag KIND slot, never an event id
    — 0 results 4/4; see module docstring.)"""
    filters = [{"kinds": [KIND_COMMENT], "#E": [article_id], "limit": limit}]
    if address:
        filters.append({"kinds": [KIND_COMMENT], "#A": [address], "limit": limit})
    return filters


def comments_fallback_filters(
    article_pubkey: str, limit: int = COMMENT_FETCH_LIMIT
):
    """Fallback REQ for relays with broken tag filtering (spec's client-side
    K-tag filtering is the recovery): authors=[article author] recovers the
    author's own replies (spec-literal), and the broad recent-1111 filter
    rides the same REQ so comments *targeting* the article are recoverable
    client-side (authors matches the event author — proven 46/46 in the
    probe, so spec-literal alone cannot find third-party comments)."""
    return [
        {"kinds": [KIND_COMMENT], "authors": [article_pubkey], "limit": limit},
        {"kinds": [KIND_COMMENT], "limit": COMMENT_FALLBACK_LIMIT},
    ]


# --- drafts (NIP-37) --------------------------------------------------------


@dataclass
class DraftEntry:
    """A draft row: kind-31234 wrap (NIP-37), or a legacy kind-30024 plaintext
    draft (legacy=True) if one ever reaches the reader. `nevent_id` is the id
    of the wrapped draft event (decrypted when a key is available, decoded
    from a nevent pointer otherwise, None when undecryptable). target_kind
    comes from the wrap's k tag; d prefers the inner draft's d, falling back
    to the wrap's d.

    C4 (card t_deee2a81) adds the display/publish payload: title (inner/legacy
    draft title tag), content (decrypted or plaintext body; "" when the wrap
    is an undecryptable nevent/opaque blob), word_count for the list row, and
    extra_tags (inner draft tags minus d/title — carried through so publish
    rebuilds the article with the draft's own t/… tags intact)."""

    wrap_id: str
    nevent_id: str | None
    target_kind: int | None
    d: str | None
    created_at: int
    title: str | None = None
    content: str = ""
    word_count: int = 0
    legacy: bool = False
    extra_tags: list = field(default_factory=list)


def drafts_filter(self_pubkey: str, limit: int = DRAFT_FETCH_LIMIT) -> dict:
    """C4 (card t_deee2a81): kinds include legacy 30024 alongside 31234 —
    relays that actually carry the user's old plaintext drafts answer with
    them and the list labels those rows 'legacy' (the 2026-11-23 probe found
    none on the user's relays, so in practice this returns 31234 wraps)."""
    return {"kinds": [KIND_DRAFT_WRAP, KIND_DRAFT_LEGACY],
            "authors": [self_pubkey], "limit": limit}


def author_articles_filter(pubkey: str, limit: int = ARTICLE_FEED_LIMIT) -> dict:
    """One-shot author REQ: every kind-30023 from ONE author (My Posts /
    profile Articles). Same shape as article_feed_filter plus the authors
    pin — opened as its own one-shot, never on the live section sub."""
    return {"kinds": [KIND_ARTICLE], "authors": [pubkey], "limit": limit}


def tracked_articles_filter(pubkeys: list, limit: int = ARTICLE_FEED_LIMIT) -> dict:
    """Merged-feed REQ for the curated tracked-author list (authors = the
    user's tracked pubkeys). Callers must refuse the empty list upstream —
    an empty `authors` would widen to the whole network."""
    return {"kinds": [KIND_ARTICLE], "authors": list(pubkeys), "limit": limit}


def parse_draft_event(ev, privkey_hex=None, self_pubkey_hex=None) -> DraftEntry | None:
    """Parse a kind-31234 draft wrap (or a legacy kind-30024 plaintext draft,
    flagged legacy=True — parse-side support only; the REQ still queries
    31234 only per the 2026-11-23 probe, which found no self-authored 30024).
    NIP-37: an empty content on a WRAP is the deleted-draft signal (dropped);
    an expired `expiration` tag is dropped. With `privkey_hex` (own key) the
    wrap content is NIP-44 decrypted with the self↔self conversation key —
    wrapper pubkey == author == self — and the inner draft's title/body/tags
    populate the row for the drafts list + publish rebuild."""
    try:
        if not isinstance(ev, dict) or ev.get("kind") not in (
            KIND_DRAFT_WRAP, KIND_DRAFT_LEGACY
        ):
            return None
        legacy = ev.get("kind") == KIND_DRAFT_LEGACY
        tags = ev.get("tags") or []
        expiration = _tag_int(tags, "expiration")
        if expiration is not None and expiration < int(time_now()):
            return None
        content = ev.get("content")
        if content == "" or content is None:
            if not legacy:
                return None  # NIP-37: empty wrap content == deleted draft
        d = _tag_value(tags, "d") or None
        k_val = _tag_value(tags, "k")
        target_kind = int(k_val) if k_val and k_val.isdigit() else None
        wrap_id = ev.get("id") or ""
        created_at = int(ev.get("created_at") or 0)
        nevent_id = None
        title = None
        body = ""
        word_count = 0
        extra_tags = []
        if legacy:
            # C4: legacy plaintext draft — it is its own draft event.
            nevent_id = wrap_id
            target_kind = KIND_DRAFT_LEGACY
            title = _tag_value(tags, "title") or None
            body = content if isinstance(content, str) else ""
            word_count = len(body.split())
            extra_tags = [list(t) for t in tags
                          if isinstance(t, (list, tuple)) and len(t) >= 2
                          and t[0] not in ("d", "title", "expiration")]
        elif isinstance(content, str) and content.startswith("nevent1"):
            decoded = nostr_utils.decode_nevent_full(content)
            if decoded:
                nevent_id = decoded[0]
        elif isinstance(content, str) and privkey_hex:
            author = ev.get("pubkey") or self_pubkey_hex or ""
            try:
                conv = nip44.get_conversation_key(
                    bytes.fromhex(privkey_hex), bytes.fromhex(author)
                )
                draft = json.loads(nip44.decrypt(content, conv))
                if isinstance(draft, dict):
                    inner_id = draft.get("id")
                    if _HEX64.match(inner_id or ""):
                        nevent_id = inner_id
                    else:
                        nevent_id = nostr_utils.compute_event_id(draft)
                    inner_d = _tag_value(draft.get("tags") or [], "d")
                    if inner_d:
                        d = inner_d
                    if target_kind is None:
                        inner_k = draft.get("kind")
                        if isinstance(inner_k, int):
                            target_kind = inner_k
                    title = _tag_value(draft.get("tags") or [], "title") or None
                    inner_body = draft.get("content")
                    body = inner_body if isinstance(inner_body, str) else ""
                    word_count = len(body.split())
                    extra_tags = [list(t) for t in (draft.get("tags") or [])
                                  if isinstance(t, (list, tuple)) and len(t) >= 2
                                  and t[0] not in ("d", "title")]
            except Exception:
                pass  # undecryptable content: row still listed (d + kind known)
        return DraftEntry(
            wrap_id=wrap_id,
            nevent_id=nevent_id,
            target_kind=target_kind,
            d=d,
            created_at=created_at,
            title=title,
            content=body,
            word_count=word_count,
            legacy=legacy,
            extra_tags=extra_tags,
        )
    except (KeyError, TypeError, ValueError):
        return None


def draft_d(entry: DraftEntry) -> str:
    """The NIP-33 `d` a published-from-draft article must carry: the draft's
    own d when known, else a deterministic placeholder derived from the wrap
    id (stable across republish attempts of the same draft)."""
    return entry.d or f"draft-{(entry.wrap_id or '')[:8]}"


def draft_t_tags(entry: DraftEntry) -> list:
    """The draft's t-tag values (S5 Edit prefill, spec §5.2: the editor's
    Tags row is the comma-joined list of these)."""
    return [
        str(t[1])
        for t in (entry.extra_tags or [])
        if isinstance(t, (list, tuple)) and len(t) >= 2 and t[0] == "t"
    ]


def build_article_from_draft(entry: DraftEntry, self_pubkey: str) -> dict | None:
    """Unsigned kind-30023 template rebuilt from a draft (C4 publish flow):
    title/content ride straight through, d comes from draft_d(), the draft's
    own extra tags (t/…) are preserved, published_at is stamped now. None for
    a draft whose body we cannot read (undecryptable/nevent-only) or without
    a pubkey. NEVER signs — client.publish_draft_article owns signing (house
    signed-then-gated boundary)."""
    if not isinstance(entry, DraftEntry) or not self_pubkey:
        return None
    if not entry.content:
        return None
    created = int(time_now())
    tags = [["d", draft_d(entry)]]
    if entry.title:
        tags.append(["title", entry.title])
    tags.append(["published_at", str(created)])
    tags += [list(t) for t in (entry.extra_tags or [])
             if isinstance(t, (list, tuple)) and len(t) >= 2
             and t[0] not in ("d", "title", "published_at", "expiration")]
    return {
        "pubkey": self_pubkey,
        "kind": KIND_ARTICLE,
        "created_at": created,
        "tags": tags,
        "content": entry.content,
    }


# --- compose builders (spec lfcompose-v1 §4) --------------------------------


def slugify(title: str) -> str:
    """d-tag-safe slug from a title (spec lfcompose-v1 §4, vector V5):
    lowercase, runs of non-[a-z0-9] collapse to single hyphens, trimmed,
    capped at 64 chars. Non-ASCII titles are not d-tag-safe and yield
    "untitled" (same fallback as an empty/blank title) — the editor lets the
    user override the auto-slug (§5.1)."""
    s = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    return (s[:64].rstrip("-")) or "untitled"


def build_draft_wrap(title, slug, body, t_tags, self_pubkey, self_privkey):
    """Unsigned kind-31234 draft wrap (spec lfcompose-v1 §3.1): the inner
    NIP-37 draft (an unsigned 30023 template, V2 pins its exact compact
    JSON) is NIP-44 encrypted to SELF — self↔self conversation key, the
    identical derivation parse_draft_event uses to read it back (§2.1: our
    read path is NIP-44-only, so drafts are written NIP-44). Returns None
    when self_privkey is empty (§2.2 Bunker gate: remote signers never hand
    us keys) or body is empty (§3.1: the parser reads empty wrap content as
    the NIP-37 deleted-draft signal — never save one). Malformed key
    material also yields None (caller toasts; §2.5 content is never lost).
    NEVER signs — client.save_draft owns signing (signed-then-gated
    boundary, same as build_article_from_draft)."""
    if not self_privkey or not self_pubkey or not body:
        return None
    now = int(time_now())
    inner_tags = [["d", slug]]
    if title:  # empty title omitted (house style, cf. build_article_from_draft)
        inner_tags.append(["title", title])
    inner_tags += [["t", t] for t in (t_tags or []) if t]
    inner = {
        "kind": KIND_ARTICLE,
        "created_at": now,
        "pubkey": self_pubkey,
        "tags": inner_tags,
        "content": body,
    }
    try:
        conv = nip44.get_conversation_key(
            bytes.fromhex(self_privkey), bytes.fromhex(self_pubkey)
        )
        ct = nip44.encrypt(
            json.dumps(inner, separators=(",", ":"), ensure_ascii=False), conv
        )
    except Exception:
        return None
    return {
        "pubkey": self_pubkey,
        "kind": KIND_DRAFT_WRAP,
        "created_at": now,
        "tags": [["p", self_pubkey], ["k", str(KIND_ARTICLE)], ["d", slug]],
        "content": ct,
    }


def build_article_template(title, slug, body, t_tags, self_pubkey, image=""):
    """Unsigned kind-30023 article template for direct compose (spec
    lfcompose-v1 §3.2) — the twin of build_article_from_draft with the same
    tag order (d, title, published_at(now), t tags, optional image). The
    spec keeps the two builders side-by-side; do not refactor the draft path.
    NEVER signs."""
    created = int(time_now())
    tags = [["d", slug]]
    if title:
        tags.append(["title", title])
    tags.append(["published_at", str(created)])
    tags += [["t", t] for t in (t_tags or []) if t]
    if image:
        tags.append(["image", image])
    return {
        "pubkey": self_pubkey,
        "kind": KIND_ARTICLE,
        "created_at": created,
        "tags": tags,
        "content": body,
    }


def build_draft_deletion(wrap_id: str, self_pubkey: str = "") -> dict | None:
    """Unsigned kind-5 deletion event targeting a draft wrap (C4: the delete
    action AND the post-publish supersede step). longform.py semantics: the
    wrap leaves every read path — relays drop kind-5 targets, and our parse
    side would also drop an emptied republish (NIP-37 deleted-draft signal).
    None for a missing wrap id. NEVER signs."""
    if not wrap_id or not _HEX64.match(wrap_id):
        return None
    ev = {
        "kind": 5,
        "created_at": int(time_now()),
        "content": "",
        "tags": [["e", wrap_id]],
    }
    if self_pubkey:
        ev["pubkey"] = self_pubkey
    return ev


def draft_card(entry: DraftEntry, self_pubkey: str) -> ArticleCard:
    """View-model: the C1 reader rendered in draft mode shows the draft's
    own body, not a relay-stored article. The card is synthetic (id = wrap
    id, d = draft_d) so the reader's existing renderer needs no special
    casing for shape; main.py passes draft=True for the banner/composer
    gating instead."""
    return ArticleCard(
        id=entry.wrap_id,
        pubkey=self_pubkey,
        d=draft_d(entry),
        title=entry.title,
        image=None,
        summary=None,
        markdown=entry.content,
        published_at=None,
        created_at=entry.created_at,
    )


# --- sub ids (client fan-in keys; NIP-01 legal, <= 64 chars) ---------------


def article_sub_id() -> str:
    return "longform_articles"


def comments_sub_id(article_id: str, fallback: bool = False) -> str:
    return f"longform_{'cf' if fallback else 'c'}_{article_id[:16]}"


def drafts_sub_id() -> str:
    return "longform_drafts"


def author_articles_sub_id(pubkey: str) -> str:
    return f"longform_auth_{pubkey[:16]}"


def tracked_articles_sub_id() -> str:
    return "longform_tracked"


# --- shared tag helpers ------------------------------------------------------


def _tag_value(tags, key) -> str:
    for t in tags:
        if isinstance(t, (list, tuple)) and len(t) >= 2 and t[0] == key:
            return str(t[1])
    return ""


def _tag_int(tags, key) -> int | None:
    v = _tag_value(tags, key)
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def time_now() -> int:
    import time

    return int(time.time())
