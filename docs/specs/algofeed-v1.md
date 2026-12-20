# GNOSTR-ALGOFED v1 — algorithmic ranking for the Global feed ("Community Pulse")

Spec-only deliverable (card t_acd34412). Evidence measured on main@f57fdb6.
Approved design decisions (James, 2026-12-20) are specified here, not reopened.
One deviation is forced by arithmetic and is flagged explicitly in 5.2 (CAP_SATS).

## 0. Claim (falsifiable)

Ranking the Global feed entirely from locally stored events — a post_stats
table updated incrementally at the existing ingestion choke points plus one
pure-SQL decay sweep — delivers four selectable orderings (Community Pulse,
Most Liked, Trusted Circle, Global-filtered) with zero additional REQ
subscriptions, zero relay load, instant offline switching, and page reads
that are a single indexed SQL ORDER BY. If any algorithm needs data the
client does not already store, the claim is false; section 8 shows all four
algorithms close over events/zaps/following/profiles only.

## 1. Evidence (measured 2026-12-20, main@f57fdb6)

* Ingestion choke point: `database.py:save_events` (line 358) — every relay
  event lands here in one batched transaction; the verify worker stamps
  `_mute_flag`/`_mute_reason`/`_mute_ver` on kind-1 events BEFORE insert
  (`client.py:_attach_mute_verdicts`, line 4568; FLX3 A pattern).
* Verified zap receipts: `zaps/receipt.py:process_9735` (line 126) is called
  off-thread from `client.py:_process_zap_receipt` (line 3090) through the
  `_zap_seen` dedupe queue, and persists via `database.py:save_zap` (line
  472) — INSERT OR IGNORE on event_id PRIMARY KEY and on bolt11 (rule 6).
  The zaps row carries `sender`, `recipient`, `target_event`, `msat`.
* Reactions/reposts (kind 7/6) flow through `save_events` like everything
  else; live display counters use `client.py` `_live_engagement` (line
  4791) and `database.py:engagement_tallies_for_events` (line 540). That
  tally is a tags-LIKE full scan — the FLX3 anti-pattern; it stays the
  display source and must NOT be used for ranking.
* Global feed read path: `ui/feed_view.py:start_model_feed` (line 692) ->
  `FeedModel` -> `service/feed_pagination.py:make_source("global", ...)` ->
  `database.py:get_feed_global` (line 1320) -> `get_feed_kind(1, ...)` —
  chronological keyset pagination on (created_at, id).
* `service/feed_model.py` cursors are `(created_at, id)` tuples built from
  row fields (`_tail_cursor`, `is_live` compares created_at). The ranked
  source must not change FeedModel (section 7.3).
* Mute gating on the global feed is the `feed-hide-muted` GSettings toggle
  (default true) applied via `main.py:shield_feed_filter` (line 2098); the
  verdict itself is the stored `events.mute_flag` column (0/NULL = visible).
* Follow set: `following(owner_pubkey, followed_pubkey, UNIQUE(...))`
  (database.py:145), written by `save_contacts` from kind-3 ingest
  (`client.py:4165,4189,4946`).
* Bot flag: `profiles.bot` set from the kind-0 JSON `bot` key
  (`database.py:753`). Self-declared; coverage is partial (open question 17.2).
* Settings pattern: `data/tech.livingonlinux.gnostr.gschema.xml` +
  `shield_settings.py` key map (`shield_get`/`shield_set`), already used for
  `feed-hide-muted`; settings UI group "Global feed filters" in
  `dialogs.py` (line ~1355) with the `feed_filter_changed` rebind signal.
* Off-thread bounded-worker pattern to reuse: `client.py:_mute_recheck_loop`
  (line 4614) — daemon thread, chunked passes, DB lock yields to feed reads.
* Bundled SQLite is 3.53.1 with math functions enabled (verified:
  `SELECT log(2), exp(1)` works in the runtime python's sqlite3). The decay
  sweep is therefore pure SQL, no Python row loop.
* req-budget-v1 invariant (docs/specs/req-budget-v1.md): the Global feed is
  ONE subscription stream per relay. Nothing in this spec adds a REQ.

## 2. Architecture invariants

1. RANK LOCALLY, INGEST ONCE. No algorithm may open, widen, or re-issue a
   subscription. All ranking state derives from already-stored events.
2. Switching algorithms is a source rebind + `load_first()` — instant,
   offline, zero network.
3. No scoring on the main thread at render time (FLX3 binding rule). Feed
   page reads are one SQL statement with an indexed ORDER BY; no Python
   loop over candidates at render.
4. Score is a pure function of stored aggregates + wall clock. The sweep
   rewrites it; nothing else needs to know the formula.
5. Mute/trust gating runs BEFORE scoring as a hard SQL exclusion, never a
   score penalty (section 10.1).
6. Display counters (likes/zaps shown on cards) keep their existing source
   (`engagement_tallies_for_events` + live metrics). post_stats is
   ranking-only; the two may differ by small drift and that is documented,
   not a bug.

## 3. post_stats schema

New table in `database.py:init_db` (same CREATE TABLE IF NOT EXISTS block):

```sql
CREATE TABLE IF NOT EXISTS post_stats (
    event_id         TEXT PRIMARY KEY,   -- kind-1 event id
    created_at       INTEGER NOT NULL,   -- event time, denormalized for age
    zap_count        INTEGER NOT NULL DEFAULT 0,  -- distinct verified receipts
    zap_sats         INTEGER NOT NULL DEFAULT 0,  -- raw sum, labels only
    zap_follow_count INTEGER NOT NULL DEFAULT 0,  -- receipts from my follows
    zap_weighted     REAL  NOT NULL DEFAULT 0,    -- capped + follow-weighted
    reactions        INTEGER NOT NULL DEFAULT 0,  -- like-bucket minus dislike
    reposts          INTEGER NOT NULL DEFAULT 0,
    parent_id        TEXT,               -- first e-tag target (P2 inheritance)
    own_score        REAL  NOT NULL DEFAULT 0,    -- pulse score before inheritance
    score            REAL  NOT NULL DEFAULT 0,    -- final pulse sort key
    updated_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_post_stats_score ON post_stats(score DESC, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_post_stats_react ON post_stats(reactions DESC, created_at DESC);
```

Notes:
* One row per kind-1 event, created at ingest with zero aggregates (inner
  join in the ranked query then always hits; zero-score rows tie-break
  chronologically, which is what makes the empty-state fallback free).
* `own_score`/`score` split exists from day 1 so Phase 2 reply inheritance
  (section 9.4) needs no ALTER TABLE migration: Phase 1 keeps
  score = own_score (alpha = 0).
* `zap_weighted`, `zap_follow_count` are OWNER-relative (depend on the
  logged-in follow set). Account switch triggers a full sweep (6.3).
* `reactions` is a live approximation: +1 per kind-7 '+' targeting the post,
  -1 per '-'. It does NOT net per-author the way
  `engagement_tallies_for_events` does; ranking tolerates this (documented
  divergence, invariant 6).

## 4. Write paths (file:function)

All three paths run inside the existing `self.lock` of their caller — no new
locking, no new transactions.

### 4.1 database.py:save_events (existing, extended)

After the existing events executemany, same transaction:

1. For every kind-1 event in the batch:
   `INSERT OR IGNORE INTO post_stats(event_id, created_at, updated_at)
    VALUES (?,?,?)` (batched executemany).
2. For every kind-6/7 event: read the first e-tag target from the in-memory
   tags list (same `client.get_ref_id` convention: first `["e",...]` tag);
   accumulate a delta map target -> (+1 reactions | +1 reposts) and apply
   one batched `UPDATE post_stats SET reactions = reactions + ?,
   reposts = reposts + ?, updated_at = ? WHERE event_id = ?`. A target with
   no post_stats row (not yet ingested) is silently skipped; the sweep's
   self-heal (6.2 step a) does not recompute reactions, so such a missed
   delta is permanent-but-bounded — acceptable for ranking, and the
   backfill (12) covers pre-table history.

### 4.2 database.py:save_zap (existing, extended)

After the existing INSERT OR IGNORE, gated on `cur.rowcount > 0` (the dedupe
gate — a relay echo of the same 9735 must never double-count):

```sql
UPDATE post_stats SET
    zap_count        = zap_count + 1,
    zap_sats         = zap_sats + CAST(? AS INTEGER),      -- msat/1000 rounded
    zap_follow_count = zap_follow_count + (SELECT COUNT(*) FROM following
                        WHERE owner_pubkey = ? AND followed_pubkey = ?),  -- me, sender
    zap_weighted     = zap_weighted + MIN(? / 1000.0, 250.0)
                       * (CASE WHEN EXISTS(SELECT 1 FROM following
                          WHERE owner_pubkey = ? AND followed_pubkey = ?)
                          THEN 2.0 ELSE 1.0 END),
    updated_at       = ?
WHERE event_id = ?;   -- target_event; no row = target not ingested yet
```

Then recompute that row's own_score/score with the section 5 expression
(one single-row UPDATE). msat -> sats: `round(msat / 1000)` for the display
column; the weighted term keeps REAL precision.

### 4.3 client.py rank sweep (new, section 6)

The only other writer. No client.py call-site changes are needed for 4.1/4.2
— both hooks live inside the DB methods every path already funnels through
(relay ingest, backfill replay, zap-park replay, own-zap echo).

## 5. Scoring formulas and constants

### 5.1 Constants

| constant | value | rationale |
|---|---|---|
| HALF_LIFE_S | 43200 (12 h) | agreed; a post's pulse is set within a day |
| CAP_SATS | 250 | per-zap cap, see 5.2 |
| FOLLOW_WEIGHT | 2.0 | agreed: zaps from people you follow count double |
| DECAY_FLOOR_S | 604800 (7 d) | 14 half-lives; older posts score 0 and join the chronological tail |
| SWEEP_INTERVAL_S | 900 (15 min) | 15 min of decay error at 12 h half-life is 0.8 % — invisible |
| REPLY_ALPHA | 0.25 (P2) | a reply inherits a quarter of its parent |
| LN2 | 0.6931471805599453 | written literally in SQL for determinism |

### 5.2 Community Pulse (default, algorithm id `pulse`)

```
capped_i      = min(sats_i, CAP_SATS)
weighted      = SUM over receipts of capped_i * (FOLLOW_WEIGHT if sender is
                  in my following set else 1)
own_score     = ln(1 + weighted) * 0.5 ^ (age / HALF_LIFE_S)   if age <= DECAY_FLOOR_S
                0                                              otherwise
score         = own_score + REPLY_ALPHA * parent_own_score     (P2; alpha=0 in P1)
```

FORCED DEVIATION, flagged for the record: the agreed formula
`log(1 + sum_zap_sats)` does NOT satisfy the agreed property "five 100-sat
zaps beat one 10k zap" — ln(10001) = 9.2104 > ln(501) = 6.2166, the whale
wins. The 250-sat per-zap cap is the minimal constant that makes the agreed
property true: five 100-sat zaps score ln(501) = 6.2166 and beat a single
whale of any size, capped at ln(251) = 5.5255. Any cap < 500 satisfies the
property; 250 keeps a generous single zap worth 2.5x a 100-sat zap. If a
different cap is wanted it must stay < 500 or the agreed property breaks.

Properties (all tested in 14): breadth always beats a single whale (any 3+
distinct zaps >= 100 sats outrank one whale of any size); log compresses
amount (100x sats is only ~1.5x score); decay is exact powers of two at
half-life multiples; the floor keeps ancient posts out of the ranked head.

### 5.3 Most Liked (P2, id `liked`)

No score column needed — ORDER BY `reactions DESC, created_at DESC, id DESC`
using idx_post_stats_react, same keyset shape on (reactions, created_at, id).
Agreed shape "same over reaction counts"; modes are pick-one so no zap
combination exists, and reposts are NOT counted (documented).

### 5.4 Trusted Circle (P2, id `circle`)

Query-time bridge count, no post_stats dependency:

```sql
SELECT e.id, COUNT(DISTINCT mid.owner_pubkey) AS bridges
FROM events e
JOIN following mid ON mid.followed_pubkey = e.pubkey        -- mid follows author
WHERE e.kind = 1
  AND mid.owner_pubkey IN (SELECT followed_pubkey FROM following
                           WHERE owner_pubkey = :me)        -- I follow mid
  AND e.pubkey NOT IN (SELECT followed_pubkey FROM following
                       WHERE owner_pubkey = :me)            -- I do not follow author
  AND COALESCE(e.mute_flag, 0) = 0                          -- when hide-muted
GROUP BY e.id
ORDER BY bridges DESC, e.created_at DESC, e.id DESC
LIMIT :n;
```

Keyset: `(bridges, created_at, id)` carried like 7.3. No decay — the agreed
rule is pure bridge count with recency tie-break (open question 17.3).

### 5.5 Global, filtered (id `filtered`)

Chronological (identical to today's `get_feed_global` shape) minus spam
heuristic:

```sql
... AND COALESCE(p.bot, 0) = 0                              -- bot-flagged profiles
    AND ( EXISTS(SELECT 1 FROM following f WHERE f.owner_pubkey = e.pubkey)
       OR EXISTS(SELECT 1 FROM zaps z WHERE z.recipient = e.pubkey) )
ORDER BY e.created_at DESC, e.id DESC
```

Unknown profile (no profiles row) is NOT a bot — innocent until declared.
Zero follows AND zero received zaps is the cheap spam exclusion; an author
with any stored kind-3 contacts passes.

## 6. Decay sweep

### 6.1 Where it runs

`client.py`, new `rank_sweep_worker` reusing the `_mute_recheck_loop` shape
(4614): daemon thread, started on demand, exits when a pass returns nothing
that needs doing (here: it is periodic instead — a loop with
`time.sleep(SWEEP_INTERVAL_S)` guarded by a stop event, daemon=True so
shutdown is free). Every statement is a single SQL UPDATE under the existing
DB lock, so feed reads interleave; no Python loop over rows anywhere.

### 6.2 Statements (in order, one transaction)

```sql
-- (a) self-heal owner-relative zap aggregates from the zaps table
UPDATE post_stats SET zap_weighted = COALESCE((
  SELECT SUM(MIN(z.msat / 1000.0, 250.0) *
             CASE WHEN f.followed_pubkey IS NOT NULL THEN 2.0 ELSE 1.0 END)
  FROM zaps z LEFT JOIN following f
    ON f.followed_pubkey = z.sender AND f.owner_pubkey = :me
  WHERE z.target_event = post_stats.event_id), 0);

-- (b) score is a pure function of aggregates + clock
UPDATE post_stats SET
  own_score = CASE WHEN :now - created_at > 604800 THEN 0.0
    ELSE log(1.0 + zap_weighted)
         * exp(-0.6931471805599453 * (:now - created_at) / 43200.0) END,
  score = own_score,          -- P2: + 0.25 * COALESCE(parent own_score, 0)
  updated_at = :now;
```

`log`/`exp` are SQLite math functions (available in the bundled 3.53.1,
verified 1). If a future runtime lacks SQLITE_ENABLE_MATH_FUNCTIONS, the
sweep falls back to a chunked Python pass (same formulas, 500-row chunks,
0.05 s sleep between chunks — the mute-recheck chunking pattern); the read
path is unaffected either way.

### 6.3 Triggers

* startup, once backfill (12) completes;
* every SWEEP_INTERVAL_S while logged in;
* account switch / login (owner-relative aggregates);
* kind-3 follow-set change (`save_contacts` call sites call
  `client.request_rank_sweep()`, same idempotent-bump shape as
  `request_mute_recheck`).

No UI signal is emitted on sweep completion — the visible window is never
re-sorted under the user (7.4); the next page load sees fresh scores.

## 7. Read path

### 7.1 Ranked page query (pulse; liked/circle per 5.3/5.4)

```sql
SELECT e.id, e.pubkey, e.created_at, ps.score, ps.zap_count, ps.zap_sats,
       ps.zap_follow_count, ps.reactions, ps.reposts
FROM post_stats ps JOIN events e ON e.id = ps.event_id
WHERE e.kind = 1
  AND COALESCE(e.mute_flag, 0) = 0            -- only when feed-hide-muted (10.1)
  AND (ps.score < :cs
       OR (ps.score = :cs AND (e.created_at < :cc
            OR (e.created_at = :cc AND e.id < :ci))))
ORDER BY ps.score DESC, e.created_at DESC, e.id DESC
LIMIT :n;
```

The returned fields are attached to the event dicts as `_rank_*` (same
stamp pattern as `_mute_flag`) for the why-label (11). EXPLAIN QUERY PLAN
must show `USING INDEX idx_post_stats_score` (performance budget 13).

### 7.2 make_source extension

`feed_pagination.make_source(kind, db, owner, ranking=None)`. When
kind == "global" and ranking is one of pulse/liked/circle/filtered, return
the corresponding new source class (`PulseFeedSource`, `LikedFeedSource`,
`CircleFeedSource`, `FilteredFeedSource` — all in feed_pagination.py, same
`page(limit, before=None)` protocol). Default `ranking=None` keeps every
existing call site byte-identical (backward compatible).

### 7.3 Pagination over a mutable key

FeedModel cursors stay `(created_at, id)` — FeedModel is NOT touched. The
ranked source resolves the cursor's score at page time:
`SELECT score FROM post_stats WHERE event_id = :tail_id` (missing row ->
0). Keyset drift between pages (a post re-scored after page 1) can skip or
duplicate at most the rows that crossed the boundary mid-scroll; the feed
self-heals on next reload. Accepted for a ranked feed and documented here;
a frozen snapshot table is over-engineering at gnostr row counts.

### 7.4 Live events

Unchanged: new kind-1 events arrive with score 0, go through the existing
pill/prepend path (`prepend_new`, "N new posts"). The visible window is
never re-sorted under the user. A zapped post's score rises via 4.2 within
the session; it surfaces at the head on the next page load or tab re-entry.

## 8. Data sufficiency (claim closure)

pulse: zaps (sender, msat, target_event) + following + events. liked:
post_stats.reactions from kind-7 ingest. circle: following + events.
filtered: profiles.bot + following + zaps.recipient + events. All four
close over stored data; zero new subscriptions.

## 9. Anti-engagement-rot rules

### 9.1 Mute hard-exclusion

When `feed-hide-muted` is true (default), the ranked/filtered queries carry
`COALESCE(e.mute_flag, 0) = 0` — a muted author can never rank. The verdict
is the precomputed FLX3 stamp (verify worker + recheck loop), so exclusion
costs one column test, no runtime mute-set walk. When the user explicitly
turns the toggle off, muted posts re-enter the ranked feed (the toggle is
respected; open question 17.1). Trust-shield overlay tiers are already
inside the stamped mute_flag.

### 9.2 Transparency labels

Every ranked post shows one caption line (11). No hidden weighting: the
label states the exact signal that ranked the post.

### 9.3 No engagement bait escape

Scores derive from verified receipts (the 7-rule zap verifier) and stored
reactions; unverified zap events never touch post_stats (4.2 runs only
after process_9735 verification).

### 9.4 Reply inheritance (P2)

`parent_id` = first e-tag target, stamped at ingest (4.1). Sweep step (b)
P2 form: `score = own_score + 0.25 * COALESCE((SELECT pp.own_score FROM
post_stats pp WHERE pp.event_id = post_stats.parent_id), 0.0)`. Depth 1
only (parent's own score, never a parent-of-parent chain) — cycle-free by
construction, no recursion in SQL.

## 10. Settings persistence + UI

* gschema: new key `feed-ranking` type `s`, default `'pulse'`, summary
  "Global feed ranking algorithm", description naming that My Feed is
  unaffected. Values: `pulse`, `liked`, `circle`, `filtered`.
* `shield_settings.py`: add to the key map + defaults (same helper that
  serves `feed-hide-muted`; no new settings module).
* `dialogs.py`: Adw.ComboRow "Feed ranking" in the existing "Global feed
  filters" group, one model row per algorithm with a one-line subtitle:
  - Community Pulse (default) — "Rises with zaps from the community,
    doubled from people you follow; fades over half a day."
  - Most Liked (P2) — "Rises with reactions; fades over half a day."
  - Trusted Circle (P2) — "Authors your follows follow; you follow none of them."
  - Global, filtered — "Chronological, minus bot-flagged and empty accounts."
  Phase 1 ships the combo with the two implemented rows; Phase 2 adds the
  other two (schema already accepts all four values — no schema migration).
* Change handling: combo select -> `shield_set("feed-ranking", id)` ->
  emit the existing `feed_filter_changed` path -> `main.py` rebinds the
  global feed source with the new ranking and calls `load_first()`.
* Migration for existing users: none needed — GSettings default `pulse`
  applies on first read. The post_stats table is created empty and backfilled.

## 11. Why-labels (transparency line)

`ui/post_widget.py`: new `set_rank_why(text)` — a caption/dim-label in the
metrics row (same style as `lbl_reactions`). `main.py` feed render sets it
from the `_rank_*` fields when the active ranking is pulse/liked/circle:

* pulse: "5 zaps - 2 from people you follow"; zero-engagement: "Fresh - no
  zaps yet".
* liked: "3 likes"; zero: "Fresh - no reactions yet".
* circle: "2 of your follows follow this author".
* filtered: no label (it is a filter, not a ranking).

## 12. Backfill

`init_db` detects first creation (post_stats empty while events exist) and
flags a one-time backfill run on the sweep worker at startup (never on the
main thread — AGENTS.md startup rule):

```sql
INSERT OR IGNORE INTO post_stats(event_id, created_at, updated_at)
SELECT id, created_at, :now FROM events WHERE kind = 1;
-- then reactions/reposts per target from kind 6/7 tags (one bounded pass,
-- chunked 500 rows, the mute-recheck chunk shape), then sweep 6.2 (a)+(b).
```

Backfilled aggregates must equal live-path aggregates (test V9).

## 13. Performance budget

* Page read: one SQL statement; EXPLAIN QUERY PLAN shows
  `idx_post_stats_score` (or `idx_post_stats_react` for liked); no tags-LIKE
  scan on the read path.
* Sweep: each statement < 50 ms on 50k post_stats rows (dev machine); runs
  off the main thread; DB lock already yields between statements.
* save_events delta pass: O(batch) dict updates on in-memory tags, no extra
  queries beyond the two batched statements.
* No scoring, no tally, no decay math at render time — render reads
  precomputed columns only.

## 14. Test vectors (Tier-1)

Deterministic; all scores use the exact constants of 5.1. Fixture clock
`now = 1766400000`, all test events at `created_at = now - age`.

* **V1 whale cap.** Post A: five 100-sat receipts, unfollowed senders, age
  0 -> own_score = ln(501) = 6.2166061010848646. Post B: one 10000-sat
  receipt, unfollowed, age 0 -> own_score = ln(251) = 5.5254529391317835.
  Assert A ranks above B. Regression guard: assert uncapped ln(10001) =
  9.210440366976517 would have ranked B first (unit test on the formula).
* **V2 follow double-count.** One 100-sat receipt from a followed sender ->
  weighted 200 -> ln(201) = 5.303304908059076; unfollowed same zap ->
  ln(101) = 4.61512051684126. Assert followed ranks first and
  zap_follow_count = 1.
* **V3 mute hard-exclusion.** Muted author (mute_flag=1) with 10k sats never
  appears in any ranked page while feed-hide-muted=true; appears when the
  toggle is false (toggle respected, 9.1).
* **V4 decay monotonicity.** Same aggregates at ages 0/12h/24h/48h ->
  scores s, s/2, s/4, s/16 (48 h = 4 half-lives): assert ratios exactly
  1 : 0.5 : 0.25 : 0.0625 (exp form verified to 1e-12). Age 604801 s ->
  score 0.0.
* **V5 empty state.** DB with kind-1 events, zero zaps/reactions: ranked
  page equals chronological global page (same ids, same order) — the
  zero-score tie-break IS the chronological fallback.
* **V6 settings round-trip.** Set feed-ranking='filtered' -> GSettings
  read-back -> make_source returns FilteredFeedSource -> My Feed source
  unchanged (regression: following feed never ranked).
* **V7 receipt dedupe.** Same 9735 ingested twice (two relays): save_zap
  rowcount 0 on the echo -> zap_count stays 1, zap_sats counted once.
* **V8 pagination stability.** With the clock frozen and no writes between
  pages: page(50) + page(50, before=tail) are disjoint and their union
  equals a single 100-row query.
* **V9 backfill parity.** Seed events/zaps/reactions BEFORE post_stats
  exists, run backfill, compare aggregates row-for-row against the same
  data ingested live through 4.1/4.2.
* **V10 (P2) circle bridges.** I follow U1,U2; U1 and U2 both follow X; I do
  not follow X; X posts -> bridges=2, label "2 of your follows follow this
  author"; a followed author's post never appears in circle.
* **V11 (P2) reply inheritance.** Parent own_score 4.0, reply own_score 1.0
  -> reply score = 2.0 exactly (alpha 0.25); grandparent chain depth 1 only
  (grandchild inherits from parent's own_score, not parent's score).
* **V12 (P2) most-liked order.** reactions 3 vs 5 -> 5 first; tie on
  reactions -> newer first; keyset page-2 continues correctly.

## 15. Explicit non-goals

* No new REQ subscriptions, no filter widening, no new relays (req-budget-v1
  invariant).
* No server-side ranking, no external ranker API.
* No per-post tuning UI, no per-session switcher, no weight knobs — the
  dropdown is the entire control surface.
* No changes to My Feed / following feed (stays chronological, mute-gated).
* No replacement of display counters (engagement_tallies stays).
* No cross-device score sync; scores are local and derived.
* No bot detection beyond the declared profiles.bot flag + the cheap
  zero-follow/zero-zap heuristic (a bot-detection card is separate).

## 16. Phasing

**Phase 1** (card 1): post_stats + indexes; write paths 4.1/4.2; sweep 6
(incl. startup backfill 12); algorithms `pulse` + `filtered`; make_source
ranking param + Pulse/Filtered sources; settings key + combo (2 rows) +
rebind; why-labels for pulse; tests V1-V9.
**Phase 2** (card 2): `liked` + `circle` sources; parent_id stamping +
reply inheritance (REPLY_ALPHA live); combo rows for liked/circle; tests
V10-V12.

## 17. Open questions

1. feed-hide-muted=false currently re-admits muted posts to global; 9.1
   keeps that behavior for ranked modes. If "a muted author can never rank"
   is meant absolutely (overriding the user's own toggle), flip 9.1 to an
   unconditional exclusion — one-line change, needs James's call.
2. profiles.bot coverage is self-declared (kind-0 "bot" key) and thin; the
   filtered mode's spam catch leans on the zero-follow/zero-zap heuristic.
   If real-world filtered results look leaky, the fix is a bot-detection
   card (reply-timing signals already exist in trust_shield bot-guard), not
   a change here.
3. Trusted Circle has no decay per the agreed rule (pure bridge count,
   recency tie-break). If old circle posts dominate in practice, add decay
   with a much longer half-life (7 d) — needs James's call.
4. Keyset drift on mutable scores (7.3) is accepted; if user-visible skips
   appear at page boundaries, the escalation is a frozen snapshot per feed
   session — deliberately not built now.
5. CAP_SATS=250 is the minimal constant making the agreed whale property
   true (5.2). Any future retune must stay < 500 or the agreed property
   breaks; re-verify V1 on change.

## 18. Machine-readable handoff

```json
{
  "spec_id": "gnostr-algofeed-v1",
  "domain": "nostr",
  "claim": "Global-feed ranking fully local: post_stats (incremental writes at save_events/save_zap + pure-SQL decay sweep) powers four selectable orderings with zero new REQs, indexed single-statement page reads, and a chronological fallback for free via zero-score tie-break.",
  "citations": [
    "docs/specs/req-budget-v1.md (one-stream-per-relay invariant)",
    "docs/specs/zaps-payments-v1.md §1.4 (7-rule receipt verification gates post_stats writes)",
    "docs/specs/mute-ux-v1.md §4.3 + FLX3 A (precomputed mute verdicts, off-thread recheck pattern)",
    "NIP-01 (kind 1/6/7/3 semantics, e tags)",
    "NIP-57 (9735 receipt, msat)",
    "gnostr main@f57fdb6: database.py:358/472/540/1320, client.py:3090/4568/4614/4791, feed_pagination.py, feed_model.py, shield_settings.py, gschema"
  ],
  "code_contract": {
    "api_or_abi": "post_stats table per §3 (12 cols, idx_post_stats_score, idx_post_stats_react); database.save_events extended (kind-1 row insert + kind-6/7 first-e-tag deltas, same txn); database.save_zap extended (rowcount-gated aggregate increment + inline score); client.request_rank_sweep() + rank_sweep_worker (900 s daemon thread, statements §6.2); feed_pagination.make_source(kind, db, owner, ranking=None) with PulseFeedSource/LikedFeedSource/CircleFeedSource/FilteredFeedSource, page(limit, before=(created_at,id)) resolving cursor score by tail-id lookup; gschema key feed-ranking:s default 'pulse' via shield_settings; dialogs ComboRow in Global feed filters emitting feed_filter_changed; post_widget.set_rank_why(text); constants HALF_LIFE_S=43200 CAP_SATS=250 FOLLOW_WEIGHT=2.0 DECAY_FLOOR_S=604800 SWEEP_INTERVAL_S=900 REPLY_ALPHA=0.25(P2) LN2=0.6931471805599453",
    "test_vectors": [
      "V1: five 100-sat unfollowed zaps own_score=ln(501)=6.2166061010848646 beats one 10000-sat whale ln(251)=5.5254529391317835; uncapped ln(10001)=9.210440366976517 regression guard",
      "V2: followed 100-sat zap ln(201)=5.303304908059076 > unfollowed ln(101)=4.61512051684126",
      "V4: decay ratios exactly 1:0.5:0.25:0.0625 at 0/12/24/48 h; age 604801 s -> 0.0",
      "V5: zero-aggregate ranked page == chronological page (id list equality)",
      "V7: duplicate 9735 echo -> zap_count stays 1",
      "V11 (P2): parent own_score 4.0 + reply own_score 1.0 -> reply score 2.0 exactly",
      "V12 (P2): reactions 5 > 3; tie -> newer first"
    ],
    "standardness_vs_consensus": "Nostr has no standard for client-side feed ranking; every client invents its own (primal/Damus heuristics are closed). Everything this spec consumes is strictly standard (NIP-01 kinds/tags, NIP-57 receipts verified per zaps-payments-v1 §1.4); only the scoring is gnostr-local. No relay in the ecosystem computes or serves these scores — consensus exposure is zero by construction."
  },
  "open_questions": [
    "feed-hide-muted=false re-admits muted posts to ranked feeds (§9.1) — confirm the user toggle outranks the 'never rank' phrasing.",
    "profiles.bot self-declared coverage is thin (§17.2); if filtered leaks in practice, escalate to a bot-detection card, do not widen this spec.",
    "Trusted Circle ships without decay per agreed rule (§17.3); revisit with 7 d half-life if stale dominance appears.",
    "Keyset drift on mutable scores accepted (§7.3); frozen snapshot is the escalation if user-visible.",
    "CAP_SATS retune must stay < 500 or the agreed whale property breaks (§5.2, §17.5)."
  ]
}
```
