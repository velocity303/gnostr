# FEEDSMOOTH v1 — in-place feed updates without viewport jumps + prioritized metrics polling

- spec_id: `gnostr-feed-smoothness-v1`
- author: miku (researcher)
- base: main @ 90b8ed7 (line refs verified against this commit)
- depends on: `algofeed-v1.md` (post_stats, §7.4 live policy — superseded below),
  `req-budget-v1.md` (REQBUDGET classes — extended below)
- task: kanban t_e159a3c2

```json
{
  "spec_id": "gnostr-feed-smoothness-v1",
  "domain": "nostr",
  "claim": "All viewport jumps in the feed come from three rebuild paths (refresh, full-box _sync_window, uncompensated flush_new); all three are fixable with surgical mutation + adjustment compensation, and zap-starved scores are fixed by adding kind 9735 to the #e-scoped engagement REQ (relays honor #e on 9735 — verified live 2026-12-20) plus a REQBUDGET metrics class.",
  "citations": ["NIP-01 §Events/REQ", "NIP-57 §Zap Receipts", "docs/specs/algofeed-v1.md §7.4", "docs/specs/req-budget-v1.md §budget classes"],
  "code_contract": {
    "api_or_abi": "see §2-§8 (FeedView.refresh_in_place, FeedView._sync_window diff mode, FeedModel.flush_new_at_score, NostrRelay.request_once(cls=), Client.request_engagement_backfill kinds [6,7,9735], CLS_METRICS/CLS_BACKFILL renumber)",
    "test_vectors": ["§9 V1-V5 (deterministic; V3 REQ JSON + live probe evidence)"],
    "standardness_vs_consensus": "NIP-01 filters are kind-agnostic: #e on 9735 is spec-legal, not spec-mandated. Live probe 2026-12-20 (workspace zap_e_probe_results.json): relay.damus.io, nos.lol, relay.primal.net, nostr.wine, relay.snort.social ALL returned #e-matched 9735 receipts (14-27 per 11-16 harvested ids). Consensus: yes on majors; unknown tail relays may return nothing (benign: metrics stay likes-only, same as today)."
  },
  "open_questions": [
    "If an implementation test shows a relay CLOSEDing #e-on-9735 filters, fall back to a parallel zap REQ (kinds:[9735] only) — same ids, same class; report which relay.",
    "Compensation timing primitive (Gtk.FrameClock tick vs GLib.idle_add) is implementer's choice; acceptance is the pixel-delta assertion V2/V4, not the mechanism.",
    "J4 score-0 sink: a brand-new 0-score post flushes below all scored cards in ranked feeds. If product rejects, the sanctioned alternative is top-buffer-sorted-by-score (task text allows it); pick one, do not mix."
  ]
}
```

## 0. Goal & non-goals

GOAL. (a) Refreshing or receiving new cards never moves the viewport.
(b) Engagement metrics (likes/reposts/zaps) for a visible window converge
within one round trip of the window becoming visible, so algofeed scores
are trustworthy within seconds.

NON-GOALS. No re-sorting of loaded cards. No change to the pill-buffer
design, the chunked hydration budget (VID-FLX1-FREEZE / FLX2 B+C), or the
backfill courtesy rules beyond what §7 states. Do not regress any of them.

## 1. Invariants (normative)

- I1. A feed mutation that does not change the model's visible id list
  performs ZERO `posts_box.remove()` / `posts_box.append()` calls.
- I2. After any insert above the viewport, the GtkAdjustment value is
  increased by exactly the allocated height of the inserted-above widgets
  (delta of visible content position ≤ 1 px). Inserts below the viewport
  never touch the adjustment.
- I3. The refresh button never scrolls and never rebuilds the model.
- I4. Loaded cards never reorder. Ever. Score updates re-render the card's
  score badge in place; position is frozen until the window is rebuilt
  (tab re-entry / feed switch / next page load).
- I5. Every REQ counts against the NIP-11 `max_subscriptions - 2` budget
  (req-budget-v1) unless its class is in MANDATORY_CLASSES. Metrics REQs
  are NOT mandatory.

## 2. J1 — refresh re-queries in place (main.py:1054)

Today: `MainWindow.on_refresh_clicked` → `switch_feed(active_feed_type)`
→ model rebuild → `_sync_window(scroll_to_top=True)`. This is the
"moves to the top" complaint.

Contract:

- `FeedView.refresh_in_place()` — new method; `MainWindow.on_refresh_clicked`
  delegates to it when a model feed is active (discovery/raw views keep
  their current handlers).
- Mid-feed (`self._vadj.get_value() > NEAR_TOP_PX`):
  1. Do NOT touch the model, the box, or the adjustment.
  2. Issue ONE catch-up REQ: `request_once(f"refresh_{ms}", feed_filter |
     {"since": topmost_created_at, "limit": 100}, cls=CLS_FEED)` where
     `topmost_created_at` = created_at of `feed_model.top_key` row.
     Arrivals flow through the existing live-event path →
     `prepend_new` → `buffered_new` (pill). No direct model insert.
  3. Fire `request_engagement_backfill(visible_ids)` (§6/§7) to refresh
     metrics too.
  4. If `feed_model.new_ids` is non-empty at issue time, the pill already
     shows them; nothing else to do.
- At top (`value <= NEAR_TOP_PX`): same catch-up REQ, but arrivals flush
  directly via `flush_new()` (user is at the top; prepend there cannot
  jump — value is clamped at 0).
- The persistent live feed subscription stays open; refresh is additive.
  No CLOSE of the live sub.

Acceptance: V5.

## 3. J2 — diff-based `_sync_window` + insert-above compensation (feed_view.py:534)

Today: step 3 (feed_view.py:589-602) removes every non-sentinel child and
re-appends all ~100 widgets on EVERY sync; anchor restore is the
approximate `GLib.idle_add` path (feed_view.py:462) that visibly jumps.

Replace step 3 with a prefix/suffix diff:

```
box_ids  = [child.event_id for child in posts_box if child is not sentinel]
target   = [eid for eid in m.event_ids if eid in mw.event_widgets]
           # chunked hydration: widgets may lag the model; _hydrate_chunk
           # already inserts late-builds at model position (670-677)
# 1. removals: ids in box_ids not in target  -> box.remove(w)
# 2. common prefix/suffix of (box_ids', target) are left untouched
# 3. middle: for each target id missing from the box, insert_child_after
#    (nearest already-boxed predecessor) — the _hydrate_chunk pattern;
#    for each surviving middle id whose relative order changed, move it
#    with insert_child_after (rare: only refilter/reorder).
```

- I1 test: unchanged model → prefix == full list → zero mutations.
- Sentinel stays last; it is never removed in the diff path (only the
  final `remove+append` pair of today's code is deleted).

Scroll compensation (new helper on FeedView):

```
_compensate_above(inserted_ids):
    if self._vadj.get_value() <= NEAR_TOP_PX: return   # at top: nothing to do
    anchor_y = value_before  # content that was at viewport top stays there
    on next layout settle (frame-clock tick / idle):
        h = sum(w.get_height() for w in inserted widgets whose model
                position is above the topmost-visible id)
        if h: self._vadj.set_value(value_before + h)   # under self._syncing
```

- "Above the viewport" is decided by model position vs the topmost-visible
  id captured BEFORE the mutation (reuse `_topmost_visible_id()`,
  feed_view.py:439).
- Heights are read after layout (widgets have no allocation pre-map);
  one frame of latency (~16 ms) is acceptable; the assertion is the
  post-settle delta (V2).
- `_restore_anchor` (idle_add topmost-id restore) is kept ONLY for the
  `scroll_to_top=False, anchor_id=...` re-pull path (`load_newer`), which
  now also routes through `_compensate_above` instead of re-anchoring.
  `scroll_to_top=True` keeps `_scroll_to_top()`.

Callers unchanged: paging, refilter, backfill-done all keep calling
`_sync_window`; they just stop paying for the rebuild.

## 4. J3 — flush_new scroll compensation (feed_view.py:790)

`flush_new` is already surgical (insert_child_after at head). Add:

- Capture `value_before` and `topmost_id` before `m.flush_new_at_top()`.
- After the batch insert (and after any `_hydrate_chunk` tail lands),
  call `_compensate_above(top)` (§3 helper).
- Pill-tap at top: `value <= NEAR_TOP_PX` → helper no-ops (I2).
- `_on_near_top` auto-flush (feed_view.py:405-406) and ranked flush (§5)
  get compensation for free via the same call.

## 5. J4 — ranked-feed flush policy (supersedes algofeed-v1 §7.4)

- I4 restated: loaded cards never reorder; a zapped post's score rises in
  place (badge re-render via the existing metrics-updated path); it
  surfaces at the head on the next page load / tab re-entry. Unchanged
  from algofeed-v1 §7.4.
- NEW: blind prepend is banned for ranked feeds. `FeedModel` gains:

```
flush_new_at_score(score_of):
    # score_of: callable row -> float (post_stats.score; missing row -> 0.0)
    # Insert the buffered new_ids (kept newest-first among themselves)
    # into event_ids at the first position whose score is strictly lower,
    # ties broken created_at DESC, id DESC (same comparator as §7.1 of
    # algofeed-v1). Returns the inserted ids.
```

- FeedView.flush_new picks the method by feed mode: ranked (Global
  pulse / liked / circle dropdown active) → `flush_new_at_score`;
  chronological → `flush_new_at_top` (unchanged).
- Consequence (accepted): a fresh 0-score post flushes below all scored
  loaded cards in ranked feeds (see open_questions #3).
- `prepend_new` (buffering) is unchanged — buffering is order-free.

## 6. M1 — zaps in the engagement backfill (client.py:3313)

Today: `request_engagement_backfill` REQs `kinds:[6,7]` #e-scoped. Kind
9735 receipts are only ever seen live when WE are the zap recipient
(`subscribe_zaps` REQ is #p-scoped, client.py:~3020), so
`post_stats.zap_sats` is likes-only for everything older than the session.

Contract:

```
{"kinds": [6, 7, 9735], "#e": ids[:64], "limit": 500}
```

- Evidence (2026-12-20, five major relays): #e on 9735 returns receipts
  (see header probe). No relay CLOSED the filter.
- Arriving 9735s go through the EXISTING zap validation pipeline before
  counting (NIP-57 receipt verification, zaps-payments-v1); unverified
  receipts must not inflate `zap_sats`. `zap_sats` is recomputed by the
  post_stats sweep from stored receipts (database.py:~1852), so
  double-arrival (live #p + backfill #e) is idempotent by receipt id —
  assert this in tests (V3b).
- `limit` stays 500; a 64-id window with heavy zapping can truncate —
  acceptable: the next visible-window tick (§7) re-queries and the sweep
  is monotonic.

## 7. M2 — REQBUDGET metrics class + throttle (client.py:107-112)

Renumber the class ladder (lower = admitted first):

```
CLS_FEED    = 0   # live feed subs                    (mandatory)
CLS_METRICS = 1   # engagement backfill + refresh     (counts against budget)
CLS_DM      = 2   #                                   (mandatory)
CLS_GROUP   = 3   #                                   (mandatory)
CLS_SEARCH  = 4
CLS_RANK    = 5
CLS_BACKFILL= 6   # generic history backfill (one-shot)
MANDATORY_CLASSES = frozenset({CLS_FEED, CLS_DM, CLS_GROUP})
```

- `CLS_MANDATORY_MAX = 2` (threshold) is replaced by the explicit set —
  it preserves today's mandatory set exactly while letting METRICS sit
  between FEED and DM without becoming mandatory (I5).
- `NostrRelay.request_once(sub_id, filters, cls=CLS_FEED)` — new kwarg,
  plumbed into `_live_cls[sub_id]` so `process_queue._worker` admits the
  one-shot at its true class. Today every one-shot defaults to 0
  (`_live_cls.get(sub_id, 0)`), i.e. history backfill currently squats
  the mandatory feed class; it moves to CLS_BACKFILL.
- `request_engagement_backfill` sends with `cls=CLS_METRICS`; the J1
  catch-up REQ uses `cls=CLS_FEED` (it is feed content).
- Budget honesty: one engagement REQ per window, ids capped at 64
  (`ENGAGEMENT_BACKFILL_IDS`, unchanged), admitted under
  `max_subscriptions - 2` like any non-mandatory class.

Throttle split (feed_view.py:353, client.py:3251):

- `FeedView.ENGAGEMENT_BACKFILL_INTERVAL: 30.0 → 10.0` (visible-window
  periodic tick).
- The client-side `request_backfill` courtesy gate (one in flight,
  `BACKFILL_MIN_INTERVAL = 2.0`) stays for HISTORY backfill; engagement
  REQs get their own in-flight slot so a pending history backfill cannot
  starve metrics (separate pending dict or key prefix — implementer's
  choice; assert no mutual starvation in V4).

## 8. M3 — immediate first fill

When widgets hydrate (both `_sync_window` step 1 and `_hydrate_chunk`),
collect ids whose engagement is zero/absent:

- One bulk `db.engagement_tallies_for_events(new_ids)`; zero/absent =
  no row or all tallies 0.
- Accumulate into `self._immediate_ids`; (re)arm a 500 ms one-shot timer.
  On fire: `request_engagement_backfill(self._immediate_ids[:64])`
  bypassing the 10 s periodic throttle (event-driven, coalesced — one
  REQ per burst), still `cls=CLS_METRICS`, still one in flight.
- Effect: a freshly scrolled-to window converges in one round trip
  instead of waiting for the next tick.

## 9. Test vectors / acceptance

- V1 (I1, J2): headless GTK; box with 10 widgets; call `_sync_window()`
  with unchanged model; instrumented box asserts remove/append call
  count == 0. Then append 1 model row: exactly 1 insert, 0 removes.
- V2 (I2, J3): 10 cards × fixed 100 px, value=250; `flush_new()` inserts
  2 cards above the anchor; after layout settle assert
  `abs(value - 450) <= 1`. Pill-tap-at-top variant: value stays 0.
- V3 (M1): REQ `["REQ","eng_v3",{"kinds":[6,7,9735],"#e":["<id-with-known-zaps>"],"limit":500}]`
  against the test relay; assert ≥1 kind-9735 event returned and
  `post_stats.zap_sats > 0` after one backfill cycle. Live evidence on
  mainnet relays already collected (header).
  V3b: deliver the same receipt twice (live #p + backfill #e); assert
  `zap_sats` counted once.
- V4 (M2): budget=2 harness (req-budget test harness); queue
  [backfill(CLS_BACKFILL), metrics(CLS_METRICS), search(CLS_SEARCH)];
  assert admission order metrics → search → backfill and no
  max_subscriptions violation. Starvation check: pending history backfill
  does not block an engagement REQ.
- V5 (I3, J1): mid-feed (value=V) refresh with 3 arrivals on the test
  relay: after settle, `abs(value - V) <= 1`, pill label == "3 new
  posts", model length unchanged.
- FLX1 evidence run (192.168.5.167): 50-event live burst while scrolled
  mid-feed; zero stall-watchdog dumps in the session log.

## 10. Implementation waves (suggested)

1. W1 = §6 + §7 + §8 (client-side metrics; no UI risk) — testable alone.
2. W2 = §3 + §4 (diff sync + compensation).
3. W3 = §2 + §5 (refresh + ranked flush) — depends on W2 helper.
4. W4 = FLX1 evidence run + V-series green.
