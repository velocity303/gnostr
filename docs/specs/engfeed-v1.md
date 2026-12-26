# engfeed-v1 — Engagement-Maximized Global Feed

Status: **implemented** (branch `feat/engfeed-v1`, 2026-12-26). Author:
Hermes (agent), 2026-12-25.
Driver: sticky-feed requirement — platforms that rank by engagement are
popular precisely because of it; gnostr should offer an opt-in
engagement-max feed rather than cede that gravity to Nostr-adjacent apps.

## 0. Implementation notes (deviations from this scope)

- **Base is ln, not log2.** The spec wrote `log2`, but algofeed-v1's
  shipped SQL is `log(2.718…, x)` — natural log (p1 tests pin
  `ln(501)`). `eng_score` follows the shipped convention for
  consistency; the ranking is base-invariant anyway (monotone rescale).
- **No incremental reply counter.** `reply_count` is derived in
  `rank_sweep` by a self-heal UPDATE over `parent_id` links (same
  idempotent philosophy as the `zap_weighted` self-heal), so historical
  replies need no backfill and ingest stays untouched. Self-replies and
  machine-stamped replies are excluded in the COUNT.
- `eng_score` is also recomputed inline in `save_zap` (same immediacy
  contract as `own_score`) and in the no-math-functions Python fallback.
- Selector: `engage` surfaces as **"Trending"** in the feed-ordering
  picker (first row); default remains `pulse` (opt-in per spec).
- Why-label shows `N replies, N likes, N sats` for engage-ranked posts.

## 1. Current state (algofeed-v1, shipped)

`post_stats` (database.py §algofeed-v1) already stores per-post
aggregates: `zap_count, zap_sats, zap_follow_count, zap_weighted,
reactions, reposts, parent_id`. The Community Pulse ranking orders by
`score`:

```
score = log2(1 + zap_weighted) · exp(-ln2 · age / 43200)   (7 d floor)
      + 0.25 · parent_own_score
```

**Gap:** `score` is zap-only. Reactions and reposts are *stored but never
scored*; replies are *not counted at all* (only linked via `parent_id`).
A post with 40 replies and no sats ranks below a post with one 50-sat zap.
The engagement-max feed must weight the full interaction set.

## 2. Proposal: `engage` ranking (opt-in, alongside `pulse`)

New ranking mode `engage` in the existing ranking selector
(`feed_pagination.make_source`, main.py ranking menu next to
pulse/liked/circle). Chronological Global and zap-Pulse are unchanged.

### 2.1 Score formula (engagement-max)

```
eng_score = log2(1 + 3·replies + 2·reposts + 1·reactions + zap_weighted)
          · exp(-ln2 · age / HALF_LIFE_S)                    HALF_LIFE_S = 43200
          → 0 when age > DECAY_FLOOR_S (604800, same 7 d floor)
```

Rationale for weights (tunable constants, spec-locked like algofeed-v1):
- **replies ×3** — the strongest stickiness signal (conversation); the
  user explicitly asked for "posts that are replied to" first.
- **reposts ×2** — amplification, cheaper to farm than replies.
- **reactions ×1** — cheapest signal, log-compressed with the rest.
- **zap_weighted ×1** — already capped (CAP_SATS=250) and follow-weighted
  (×2) in v1; reuse as-is, no re-derivation.
- log2 over the weighted sum: whale zaps and reply brigades both saturate
  gently (same anti-whale property v1 established).
- Same decay/half-life as v1 so Pulse and Engage feel kinesthetic.

### 2.2 Storage & recompute (all inside existing transactions)

- Migration: `ALTER TABLE post_stats ADD COLUMN reply_count INTEGER NOT
  NULL DEFAULT 0` + `eng_score REAL NOT NULL DEFAULT 0`; index
  `idx_post_stats_eng(eng_score DESC, created_at DESC)`.
- **reply_count**: incremented in `_save_events_post_stats` when a kind-1
  event resolves a `parent_id` (the existing parent-link path) —
  **excluding self-replies** (reply pubkey == parent author pubkey;
  anti self-engagement farming) and excluding machine-stamped replies.
- **eng_score**: recomputed at every existing score-recompute trigger —
  reaction/repost increment (~database.py:575), zap dedupe gate
  (save_zap), and the new reply increment. One UPDATE, same transaction,
  same CASE-floor shape as `score`.

### 2.3 Query

`get_feed_engagement(limit, before, after, hide_muted, hide_machine)` —
exact mirror of `get_feed_pulse`: keyset on
`(eng_score, created_at, event_id)`, `_RANK_TOP` first-page bound,
mute + machine hard-exclusions retained, `_rank_*` fields returned for
the why-label (extend with `_rank_replies`).

### 2.4 Live path (integrates with UX-STABILITY #239)

Engage is score-ordered, so live posts **cannot prepend** (a new post
scores 0). Contract: live rows still surface via the pill; the pill tap
re-pulls the ranked page (same mechanism Pulse uses today) instead of
prepending. The #239 metrics gate is complementary: buffered posts
surface only after engagement settles, so a post enters the engage page
with its counts — and therefore its score — already populated.

### 2.5 UI

- Ranking selector gains "Engage" (label: `🔥 Trending` candidate;
  final label is a James call).
- Why-label (§11 pattern) reuses `_rank_*`: "42 replies · 18 boosts ·
  31 likes · 2.1k sats".
- Persisted setting `feed-ranking` already exists for pulse; same key.

## 3. Anti-gaming posture (ragebait honesty)

Engagement ranking is exactly what ragebait farms; the feed stays opt-in
and keeps every existing gate: machine-note filter (hardened
bfd5575), mute hard-exclusion, zap CAP + follow-weight, self-reply
exclusion, 7-day decay floor so brigades expire. Deliberately NOT
included: notification bait, streaks, infinite auto-load on engage.

## 4. Work breakdown

1. DB: migration + reply increment + eng_score recompute (database.py)
   — tests: in-memory DB harness, formula pins via `_extract`.
2. Query: `get_feed_engagement` + keyset pagination — tests mirror
   test_pulse_* cases incl. machine/mute exclusion.
3. Pagination/UI: `make_source(ranking="engage")`, selector entry,
   why-label — tests mirror test_feed_pagination ranking cases.
4. Docs: algofeed-v1 spec gains a §cross-ref; AGENTS.md DOX entry.

Acceptance: a post with 40 replies/0 sats outranks a post with 1 small
zap and decays out after 7 d; self-replies never move a score; the
engage page is one SQL statement (planner takes idx_post_stats_eng);
full suite green.

Estimate: ~1 focused session (items 1–4), no new deps, no relay changes.
