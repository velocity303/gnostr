"""Feed source abstraction for the infinite-scroll feeds.

Workstream: infinite scroll (phase 1). FeedModel already owns the
keyset cursor state machine (top_key/cursor/exhausted, load_first /
load_older / load_newer) — what it lacked was a pluggable *query*: it
hard-coded ``database.get_feed_following``. A FeedSource binds a feed
kind ('following' | 'global' | 'me') to one page-fetching callable so
all three feeds share the model's pagination, eviction and live-prepend
contracts.

Contract every source honors (mirrors get_feed_following, pinned by
tests/test_feed_pagination.py): keyset on (created_at, id), never
OFFSET; a page shorter than ``limit`` means the DB is exhausted.
"""
from __future__ import annotations


class FeedSource:
    """One feed kind's DB page query behind a uniform interface."""

    def __init__(self, kind, page_fn, accepts=None):
        self.kind = kind
        # page_fn(limit, before=None, after=None) -> list[event rows],
        # newest first.
        self._page_fn = page_fn
        # accepts(row) -> bool: does a LIVE event belong to this feed?
        # (subscriptions are broader than some feeds — 'me' receives
        # every kind-1 event on the global sub.)
        self._accepts = accepts or (lambda row: row.get("kind") == 1)

    def page(self, limit, before=None, after=None):
        return self._page_fn(limit, before=before, after=after)

    def accepts(self, row):
        return self._accepts(row)


def backfill_filter(kind, owner_pubkey, cursor, page_size, db):
    """NIP-01 REQ filter asking relays for history older than the window
    tail (``until`` = tail created_at), or None when there is nothing to
    ask for (no cursor, or a following feed with no contacts). Mirrors
    each feed kind's live-subscription shape so relays see one consistent
    query pattern per feed.
    """
    if cursor is None:
        return None
    base = {"kinds": [1], "until": cursor[0], "limit": page_size}
    if kind == "articles":
        # NIPW P1 longform: the opt-in article section backfills its own
        # 30023 history — never the kind-1 base (agentic-flood posture).
        return {"kinds": [30023], "until": cursor[0], "limit": page_size}
    if kind == "goals":
        # NIPW1123-P3 zap-goals: the opt-in goals section backfills its own
        # 9041 history — never the kind-1 base (same posture as articles).
        return {"kinds": [9041], "until": cursor[0], "limit": page_size}
    if kind == "global":
        return base
    if kind == "me":
        return dict(base, authors=[owner_pubkey]) if owner_pubkey else None
    contacts = db.get_following_list(owner_pubkey)[:300] if db is not None else []
    if not contacts:
        return None
    return dict(base, authors=contacts)


def _shield_hide_muted():
    """§9.1 mute hard-exclusion switch, read at page time (a toggle takes
    effect on the next page/rebind, no source rebuild needed).

    keyword-filter-v1 §8: while the session reveal chip is on this returns
    'reveal-word' — database._mute_sql relaxes ONLY word hits; pubkey/
    word-domain/hashtag hits stay hard-excluded."""
    try:
        from ..shield_settings import get_word_reveal, shield_get

        if not shield_get("feed-hide-muted"):
            return False
        return "reveal-word" if get_word_reveal() else True
    except Exception:
        return True


def _shield_hide_machine():
    """FEED-FILTER live-gate switch, read at arrival time (same tri-state
    as database._machine_note_sql: feed-hide-machine GSettings, hard
    fallback ON). Read per live event so a toggle flip takes effect on the
    next heartbeat without a source rebuild."""
    try:
        from ..shield_settings import shield_get

        return bool(shield_get("feed-hide-machine"))
    except Exception:
        return True


def _global_accepts(row):
    """FEED-FILTER live membership for every Global-family feed (plain,
    pulse, filtered, liked, circle): kind-1 minus machine notes while the
    hide-machine toggle is ON. The page queries already exclude flagged
    rows via _machine_note_sql; without this gate a zone_presence heartbeat
    arriving while the user watches the feed would prepend live and only
    vanish on the next page load/rebind. The hydrated row carries the flag
    (database._rows_to_events); legacy NULL rows lack the key and read
    human, exactly like the queries' COALESCE. The 'me' feed keeps its own
    accepts and is never gated - author intent there is the user's own."""
    if row.get("kind") != 1:
        return False
    if row.get("machine_note") and _shield_hide_machine():
        return False
    return True


class PulseFeedSource(FeedSource):
    """Community Pulse (algofeed-v1 §7.1): kind-1 posts ordered by the
    stored post_stats.score, keyset on (score, created_at, id) resolved
    through the tail's stored row at page time. Scoring happens ONLY in
    the write path and the decay sweep — never at render (§13). Live
    prepending is unchanged (§7.4): a fresh post has score 0 and the
    sweep promotes it on the next rebind, exactly like today's global.

    FeedModel hydrates widgets from ids (the DB is the source of truth),
    so the `_rank_*` fields read by the page query are cached here per
    event; main.py's why-label reads this cache — no extra query at
    render time."""

    def __init__(self, db):
        self.rank_meta = {}

        def _fetch(limit, before=None, after=None):
            rows = db.get_feed_pulse(
                limit=limit,
                before=before,
                after=after,
                hide_muted=_shield_hide_muted(),
            )
            for ev in rows:
                self.rank_meta[ev["id"]] = {
                    k: v for k, v in ev.items() if k.startswith("_rank_")
                }
            return rows

        super().__init__("global", _fetch, accepts=_global_accepts)


class EngagementFeedSource(FeedSource):
    """Engagement-max (engfeed-v1): kind-1 posts ordered by the stored
    post_stats.eng_score (replies×3 + reposts×2 + reactions +
    zap_weighted, log2-compressed, v1 decay), keyset on
    (eng_score, created_at, id) exactly like PulseFeedSource. Scoring
    happens only in the sweep and the zap write path — never at render.
    rank_meta caches the _rank_* fields for the why-label, including
    _rank_replies."""

    def __init__(self, db):
        self.rank_meta = {}

        def _fetch(limit, before=None, after=None):
            rows = db.get_feed_engagement(
                limit=limit,
                before=before,
                after=after,
                hide_muted=_shield_hide_muted(),
            )
            for ev in rows:
                self.rank_meta[ev["id"]] = {
                    k: v for k, v in ev.items() if k.startswith("_rank_")
                }
            return rows

        super().__init__("global", _fetch, accepts=_global_accepts)


class FilteredFeedSource(FeedSource):
    """Global-filtered (algofeed-v1 §5.5): chronological like the plain
    global feed minus the spam heuristic (bot-flagged authors, and
    authors with no follows and no received zaps)."""

    def __init__(self, db):
        super().__init__(
            "global",
            lambda limit, before=None, after=None: db.get_feed_filtered(
                limit=limit,
                before=before,
                after=after,
                hide_muted=_shield_hide_muted(),
            ),
            accepts=_global_accepts,
        )


class LikedFeedSource(FeedSource):
    """Most Liked (algofeed-v1 §5.3): kind-1 posts ordered by the stored
    post_stats.reactions (reposts NOT counted), keyset on
    (reactions, created_at, id) resolved through the tail's stored row at
    page time. Same rank_meta cache contract as PulseFeedSource - the
    why-label reads it at render time."""

    def __init__(self, db):
        self.rank_meta = {}

        def _fetch(limit, before=None, after=None):
            rows = db.get_feed_liked(
                limit=limit,
                before=before,
                after=after,
                hide_muted=_shield_hide_muted(),
            )
            for ev in rows:
                self.rank_meta[ev["id"]] = {
                    k: v for k, v in ev.items() if k.startswith("_rank_")
                }
            return rows

        super().__init__("global", _fetch, accepts=_global_accepts)


class CircleFeedSource(FeedSource):
    """Trusted Circle (algofeed-v1 §5.4): posts by follows-of-follows the
    owner does not follow, ranked by bridge count, no decay (agreed rule,
    §17.3). Keyset on (bridges, created_at, id) resolved at page time.
    Same rank_meta cache contract as PulseFeedSource."""

    def __init__(self, db, owner_pubkey):
        self.rank_meta = {}

        def _fetch(limit, before=None, after=None):
            rows = db.get_feed_circle(
                owner_pubkey,
                limit=limit,
                before=before,
                after=after,
                hide_muted=_shield_hide_muted(),
            )
            for ev in rows:
                self.rank_meta[ev["id"]] = {
                    k: v for k, v in ev.items() if k.startswith("_rank_")
                }
            return rows

        super().__init__("global", _fetch, accepts=_global_accepts)


def make_source(kind, db, owner_pubkey, ranking=None):
    """Build the FeedSource for a feed kind.

    kind: 'following' | 'global' | 'me'. Unknown kinds fall back to
    'following' (the historical default).

    ranking (algofeed-v1 §7.2, backward-compatible): only meaningful
    with kind='global' — 'pulse' returns the Community Pulse source,
    'liked' the Most Liked source (§5.3), 'circle' the Trusted Circle
    source (§5.4), 'filtered' the spam-filtered chronological source.
    None / unknown values keep the plain chronological global source,
    so every existing caller and every mid-roll GSettings value degrades
    to today's behavior.

    Only the cursor the call actually needs is forwarded, so Database
    stand-ins that implement just one direction keep working.
    """
    def _following(limit, before=None, after=None):
        if after is not None:
            return db.get_feed_following(owner_pubkey, limit=limit, after=after)
        return db.get_feed_following(owner_pubkey, limit=limit, before=before)

    def _global(limit, before=None, after=None, pubkey=None):
        kwargs = {"limit": limit}
        if after is not None:
            kwargs["after"] = after
        else:
            kwargs["before"] = before
        if pubkey is not None:
            kwargs["pubkey"] = pubkey
        return db.get_feed_global(**kwargs)

    def _kind_page(kind):
        def _page(limit, before=None, after=None):
            kwargs = {"limit": limit}
            if after is not None:
                kwargs["after"] = after
            else:
                kwargs["before"] = before
            return db.get_feed_kind(kind, **kwargs)

        return _page

    if kind == "global":
        if ranking == "pulse":
            return PulseFeedSource(db)
        if ranking == "engage":
            return EngagementFeedSource(db)
        if ranking == "liked":
            return LikedFeedSource(db)
        if ranking == "circle":
            return CircleFeedSource(db, owner_pubkey)
        if ranking == "filtered":
            return FilteredFeedSource(db)
        return FeedSource(
            "global",
            lambda limit, before=None, after=None: _global(
                limit, before=before, after=after
            ),
            accepts=_global_accepts,
        )
    if kind == "articles":
        # NIPW P1 longform (nipw2026-11-longform-v1): the opt-in article
        # section shares the FeedModel pagination; live 30023 arrivals
        # belong to this feed only (kind-1 posts never leak in).
        return FeedSource(
            "articles",
            _kind_page(30023),
            accepts=lambda row: row.get("kind") == 30023,
        )
    if kind == "goals":
        # NIPW1123-P3 zap-goals (nipw2026-11-zap-goals-v1): the opt-in
        # goals section shares the FeedModel pagination; live 9041 arrivals
        # belong to this feed only (kind-1 posts never leak in).
        return FeedSource(
            "goals",
            _kind_page(9041),
            accepts=lambda row: row.get("kind") == 9041,
        )
    if kind == "me":
        return FeedSource(
            "me",
            lambda limit, before=None, after=None: _global(
                limit, before=before, after=after, pubkey=owner_pubkey
            ),
            accepts=lambda row: row.get("kind") == 1
            and row.get("pubkey") == owner_pubkey,
        )
    return FeedSource("following", _following)
