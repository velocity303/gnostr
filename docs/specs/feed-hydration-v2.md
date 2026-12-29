# FEEDHYDRATE v2 (FINAL) — graceful batched hydration, zero viewport shift

- spec_id: `gnostr-feed-hydration-v2`
- status: **FINAL** — merges the two parent lanes:
  - HYDRATE-SPEC (miku, t_6d2b5a49, branch `docs/feed-hydration-v2-spec` @ bd839c5) — main-thread UI/ingest scheduling (H1–H5)
  - HYDRATE-NATIVE (tux, t_c90ad71e, `hydrate-native-v1.md`, branch @ 983a075) — native/off-main acceleration, on-device measured
  Per-candidate adopt / defer / reject decisions with rationale: **§8**.
- author: miku (researcher) · final card: t_ff6698c5
- base: main @ ef3fde80 (line refs re-verified against this commit; the branch draft cited 113abee)
- depends on: `feed-smoothness-v1.md` (UX-STABILITY anchor/gate machinery — implemented; extended here),
  `algofeed-v1.md` / `engfeed-v1` (post_stats, ranked sources), `req-budget-v1.md`, FEED-BACKOFF (client.py)
- evidence appendix: `hydrate-native-v1.md` (all native numbers + `bench/hydrate_native/` scripts and raw JSON)

**HARD ACCEPTANCE BAR (unchanged, user-set): zero main-loop lag > 250 ms during a
500-event ingest burst on FuriPhone (measured via the existing `[PERF]`/`[STALL]`
probes), and zero visible position shift of the anchored post.**

```json
{
  "spec_id": "gnostr-feed-hydration-v2",
  "domain": "nostr",
  "claim": "The remaining FuriPhone main-loop stalls come from four main-thread offenders (per-widget tags-LIKE tally scans in PostWidget.__init__, synchronous ranked page queries on scroll, full-box _sync_window rebuild per page, unpaced burst arrivals) plus one dominant query cost (the tags-LIKE scan itself, measured 1,114 ms/widget on-device). The fix is page-level seed prefetch onto a normalized event_targets index (3,100× on the hot query), a single feed-query worker, diff-mode sync, dribbled flushes, and paced arrivals — with two native accelerations adopted on independent tracks: ctypes libsecp256k1 verify (14×, shrinks the burst GIL-contention window 14×) and orjson hot paths. No new language toolchain; asyncio transport, GtkListView, coincurve, Rust/PyO3 SQLite and batched executemany are deferred or rejected with measurements.",
  "citations": [
    "docs/specs/feed-smoothness-v1.md I1-I5, §3 (J2 diff mode — unimplemented)",
    "docs/specs/algofeed-v1.md §7.1 (get_feed_pulse), engfeed-v1 (get_feed_engagement)",
    "docs/specs/req-budget-v1.md (budget classes)",
    "docs/specs/hydrate-native-v1.md (all on-device measurements; bench/hydrate_native/)",
    "client.py FEED-BACKOFF (_rate_backoff_until park/replay, REQ_FANOUT_RATE smoother, client.py:94)",
    "BIP-340 §Verification (ctypes fast path), NIP-01 §IDs (canonical serialization separators)",
    "database.py:828 engagement_tallies_for_events (OR-LIKE scan at :859-861, SCAN events per EXPLAIN)",
    "post_widget.py:322/:362 per-widget call sites; feed_model.py:115 load_older (source.page :123); feed_view.py:833 _sync_window (full-box rebuild :887-929)"
  ],
  "code_contract": {
    "api_or_abi": "§2-§6: Database.user_reactions_for_events(ids, pubkey); FeedSeeds bundle {tallies, zap_totals, liked, zapped}; make_post_widget(eid, event=, profiles=, seeds=); PostWidget(..., seed_reaction=, seed_zapped=); FeedModel.fetch_page()/apply_page(rows) split; FeedQueryWorker (one daemon thread, rank_sweep pattern); FeedView._sync_window diff mode; FeedView dribble flush (DRIBBLE_K/DRIBBLE_TICK_MS); relay rate-backoff replay through the fan-out smoother; coalesced arrival pump (ARRIVAL_PUMP_BATCH). §8 adopted native contracts: event_targets(event_id, target_id, kind, pubkey, created_at, content) + idx_event_targets_target(target_id, kind) maintained transactionally in save_events, engagement_tallies_for_events selects from it (Python bucketing unchanged); verify.py _native_verify(pubkey_xonly_hex32, msg32, sig64) -> bool via ctypes libsecp256k1 (context singleton, xonly output buffer >= 64 bytes, restype/argtypes mandatory, ecdsa batch_verify fallback); orjson on hot paths only (relay-frame loads, NIP-01 canonical dumps, REQ frames) with byte-identity test.",
    "test_vectors": [
      "§7 V1-V7 (V2/V4/V5/V6 deterministic headless; V1 device probe-grep; V3 pixel-delta)",
      "N-A (W1 gate): bench_db Q1-equivalent < 50 ms per 30-card burst on librem5",
      "N-B (N1 gate): BIP-340 official test-vectors.csv index 0 — pubkey F9308A019258C31049344F85F89D5229B531C845836F99B08601F113BCE036F9, msg 0000000000000000000000000000000000000000000000000000000000000000, sig E907831F80848D1069A5371B402410364BDF1C5F8307B0084C55F1CE2DCA821525F66A4A85EA8B71E482A74F382D2CE5EBEEE8FDB2172F477DF4900D310536C0 → _native_verify True; same triplet with sig[0]^=1 → False (both already executed on FuriPhone via the bench ctypes path); bench_crypto D-path >= 2,000 ev/s on librem5",
      "N-C (N2 gate): for every corpus event, orjson.dumps(canonical_dict, sort_keys=True) == json.dumps(..., separators=(',',':'), sort_keys=True).encode() (2048/2048 verified on-device)",
      "event_targets netting: insert {kind7 e->T by A@t1, kind7 e->T by A@t2 (content='-'), kind6 e->T by B}; assert tallies(T) == {likes:0, reposts:1, replies:0} (like/unlike netting preserved)"
    ],
    "standardness_vs_consensus": "No protocol semantics change — client UI/ingest layer plus a local derived index. event_targets is local-only (no interop surface); the ctypes verify path changes nothing on the wire (BIP-340 semantics identical); orjson canonical dumps are byte-identical to the NIP-01 §IDs preimage form. The only relay-visible requirements remain already-live-verified consensus (feed-smoothness-v1 §6: majors honor #e on 9735)."
  },
  "open_questions": []
}
```

All questions from both parent lanes are resolved into decisions or deterministic
implementation gates — audit trail in §11. Per the cross-bot contract §4, code-cat
may start: zero open questions, every adopted candidate carries a test vector.

## 0. Goal & non-goals

GOAL. A 500-event ingest burst (relay catch-up, rate-backoff replay, engagement
fan-out settle) never blocks the GLib main loop for more than 250 ms in a single
callback, and never moves the post the reader is looking at.

NON-GOALS. No transport rewrite (asyncio consolidation: DEFERRED, §8 #5), no
widget-list replacement (GtkListView: DEFERRED, §8 #12), no change to the pill
buffer semantics, the METRICS_GATE_MS settle contract, the backfill courtesy
rules, or req-budget-v1 admission. Do not regress VID-FLX1-FREEZE / FLX2 B+C
chunked hydration — this spec hardens it, not replaces it. Native acceleration is
in scope only via the adopted candidates (§8 #1–#4); anything else tux measured
and rejected stays rejected unless new measurements contradict the data.

## 1. Evidence

### 1.1 Device logs (FuriPhone, `~/Briefcase/output.txt`)

- Log A (2026-12-26): 138 `🎬[PERF] main-loop lag` lines, 80 of them > 250 ms,
  max **8463 ms**; 4 `🎬[STALL] main loop silent` dumps (3 s / 8 s); 140
  `rate-limit backoff` lines (buzz.livingonlinux.tech quota storm — parked REQs
  replay in bursts = the "all at once" arrival).
  - Stall dump A (log ~1222-1237): MAIN inside `_on_near_bottom` → `_sync_window`
    → `make_post_widget` → `PostWidget.__init__` →
    `db.engagement_tallies_for_events([event_id])` (`cur.execute`).
  - Stall dump B (log ~1586-1593): MAIN inside `_on_near_bottom` → `load_older`
    (feed_model.py:115) → `source.page` (:123) → `db.get_feed_pulse`.
- Log B (2026-12-28, HYDRATE-NATIVE): 140 STALL lines, lag up to **22,121 ms**,
  99 distinct `Thread-N` names. All four STALL dumps show
  `on_auto_refresh → check_connections → close_if_idle → ws.close() → recv_frame`
  — a blocking socket read on the GTK main thread. **Already fixed on main**
  (FREEZE-LEGION, client.py:1099 `ws.close(timeout=0)`); the log predates the
  fix. It remains the canonical exhibit for *why* main-thread blocking I/O is the
  stall class to hunt (§8 #4).

### 1.2 On-device measurements (HYDRATE-NATIVE, `bench/hydrate_native/`, FLX1-shaped DB)

| Measurement | Value |
| --- | --- |
| Q1 `engagement_tallies_for_events([one_id])` ×30 (per-widget pattern) | **1,113.9 ms/call → 33,416 ms burst** |
| Q2 same query batched to `IN(...30)` OR-LIKE | 29,042 ms — batching alone does **not** help |
| Q3 normalized `event_targets`, single ×30 | **0.359 ms/call → 10.8 ms burst** |
| Q4 `event_targets` batched ×30 | **6.9 ms burst** |
| Q5 `get_feed_pulse` ×10 pages | 4.87 ms/page — **clean post-#243**, not an offender |
| Schnorr verify: production `batch_verify` (ecdsa) | 152–167 ev/s (12.3 s per 2,048 burst) |
| Schnorr verify: ctypes libsecp256k1 | **2,347 ev/s** (0.87 s per burst); GIL tick p95 unchanged, contention window shrinks 14× |
| orjson vs stdlib json | 2.1× frame loads / 4.0× canonical dumps / 10.3× REQ frames |

### 1.3 Offender table (line refs re-verified against main @ ef3fde80)

| offender | where | cost |
|---|---|---|
| `engagement_tallies_for_events([eid])` per widget | post_widget.py:322 (fallback — `make_post_widget` never passes `seed_tallies`) | full `SCAN events` via `tags LIKE '%id%'` (database.py:859-861) **per widget**; measured 1,114 ms/call |
| `user_reaction(eid, me)` per widget | post_widget.py:362 | same LIKE-scan shape, per widget |
| `zap_totals_for_events([eid])` / `user_zapped_event` per widget | post_widget.py:301/382 | indexed, cheap — batch anyway for uniformity |
| `get_feed_pulse` / `get_feed_engagement` on scroll | feed_model.py:115 `load_older` via `_on_near_bottom` | query itself is 4.9 ms/page (fine) — the offense is *where* it runs: under `db.lock`, on main |
| full-box rebuild in `_sync_window` step 3 | feed_view.py:887-929 (remove all + re-append ~window widgets) | O(window) reparent + relayout **per page**; feed-smoothness-v1 §3 J2 diff mode never landed |
| unpaced arrivals | rate-backoff replay + `request_engagement_backfill` settle | hundreds of events land in one dispatch; flush surfaces the whole buffer at once |

Why each fix is what it is: H1 removes the per-widget call (one page-level call),
W1/§8#1 makes that call 3,100× cheaper, H2 moves it off-main without starving
`db.lock`, H4/H5 smooth what's left.

## 2. H1 — page-level seed prefetch (PostWidget constructor hits zero DB)

Hard invariant **I1**: `PostWidget.__init__` (and `TrustStubWidget` /
`CWStubWidget`) performs **zero** `Database` calls when constructed from a feed
hydration path. All display data arrives via constructor seeds.

### 2.1 New batched Database methods

```python
Database.user_reactions_for_events(event_ids, pubkey) -> dict[str, str]
# {event_id: '+'|'-'} — the latest kind-7 content of `pubkey` per target.
# ONE query: SELECT tags, content, created_at FROM events
#            WHERE kind = 7 AND pubkey = ?
# (own reactions are bounded by own activity — no LIKE clause needed;
#  parse the first e-tag in Python, latest created_at wins per target).
```

`engagement_tallies_for_events(ids)` and `zap_totals_for_events(ids)` already
accept lists — they become the ONLY call sites, invoked once per page (§2.3).
With W1 landed (§8 #1), `engagement_tallies_for_events` selects from
`event_targets` (Q4: 6.9 ms for 30 cards) instead of the OR-LIKE scan; its
signature and Python-side bucketing (per-author like/unlike netting, emoji
buckets) are unchanged.

### 2.2 FeedSeeds bundle + widget params

```python
# ui/feed_view.py (or a small dataclass in ui/post_widget.py)
FeedSeeds = dict with keys:
  "tallies":    {eid: {"likes":n,"reposts":n,"replies":n[,"reactions":{emoji:n}]}}
  "zap_totals": {eid: msat}
  "liked":      set[eid]   # my reaction content == '+'
  "zapped":     set[eid]

MainWindow.make_post_widget(eid, event=None, profiles=None, seeds=None)
# seeds=None keeps today's behavior for non-feed callers (thread hero,
# profile grid — profile open already batches via GNOSTR-FLX3 D).

PostWidget(..., seed_reaction=None, seed_zapped=None)
# seed_reaction: None = unknown (fallback per-widget query, legacy callers);
#   '+'/'-'/"" = authoritative ("" = never reacted) → NO user_reaction call.
# seed_zapped: bool → NO user_zapped_event call. None = fallback.
```

`make_post_widget` maps `seeds` → the existing `seed_tallies` /
`seed_zap_totals` params plus the two new ones. Emoji chips ride the same
tallies map (`reactions` key) — no extra query.

### 2.3 Where seeds are built

`_sync_window`, `_hydrate_chunk`, `_do_flush` each currently prefetch
`events` + `profiles` per batch. Change: build seeds **once per page** for the
full `missing` (or `fresh`) id list — one `engagement_tallies_for_events`, one
`zap_totals_for_events`, one `user_reactions_for_events` — and thread the bundle
through the chunk state (captured at sync time; staleness is bounded and
self-healing: live `metrics-updated` rides on top, same contract as the
DB-SEEDED-METRICS base). When H2 lands, seed building moves to the worker
(§3) — the call count stays one per page either way.

Cost math (FuriPhone, FLX1-shaped 54k-event DB): the OR-LIKE scan is ≈1,114 ms
per call — per-widget (6-widget sync batch = up to 12 scans inside one scroll
callback, dump A) it is the dominant stall. With event_targets (§8 #1) the
page-level seed build is ~7 ms total, which is what makes H1 cheap enough to
ship first and H2's lock-hold short enough to be safe (§3).

## 3. H2 — off-main page queries (mirror the rank_sweep worker)

Split `FeedModel.load_older` (and `load_newer`, `load_first`) into:

```python
FeedModel.fetch_page(direction) -> list[rows]   # pure: source.page(...) — thread-safe
FeedModel.apply_page(direction, rows) -> added_ids  # state machine mutation — MAIN ONLY
```

`FeedQueryWorker` (new, `service/feed_query.py`): one daemon thread + a
`queue.Queue`, same shape as `_rank_sweep_loop` (client.py:5192):

```python
worker.submit(job_id, source, direction, cursor) -> job_id
# job runs: rows = source.page(limit, before/after=cursor)
#           seeds = build_page_seeds(db, ids, me)   # §2.3 moves here
# result delivered via GLib.idle_add(on_done, job_id, rows, seeds)
```

- One in-flight job per FeedView (the existing `_loading_older` guard already
  provides re-entrancy; a submit while busy is dropped, the bottom-auto loop
  re-fires).
- `Database` methods take `self.lock` per call — worker reads are safe; the
  model itself is never touched off-main (GTK-free but main-thread-owned).
  `PulseFeedSource.rank_meta` population moves to the main-thread apply.
  **Lock-hold rule (normative, from §8 #1):** no off-main job may hold `db.lock`
  long enough to starve a main-thread call — this is why W1 (event_targets)
  precedes W3: a 29 s batched LIKE scan off-main would block main-thread DB
  calls exactly as hard as on-main. With event_targets every page job's lock
  hold is single-digit ms.
- `_on_near_bottom` becomes: capture cursor → submit → return. The apply
  callback runs `apply_page` + `_sync_window(anchor_id=_topmost_visible_id())`
  exactly as today, so the anchor compensation path is unchanged.
- `load_first` also goes through the worker (welcome-screen GNOSTR-MAINSTALL
  class fix completes): feed shows a **spinner** until first apply (decided,
  §11 Q2 — skeleton deferred; product can revisit without spec impact).
- Backfill (`backfill-done`) re-triggers a submit instead of a sync load.

## 4. H3 — hydration budget hardening

1. The **synchronous first batch** in `_sync_window`/`_do_flush` (6 widgets
   today) is unbudgeted — with H1 seeds it is DB-free, but widget construction
   itself is ~5-15 ms each on the phone. Wrap it in the same budget loop as
   `_hydrate_chunk`: build until `TICK_BUDGET_S / 2` elapses or the batch is
   done; remainder goes to idle chunks (existing machinery).
2. `_hydrate_chunk` insertion is O(n²) (`ids.index(eid)` per widget): precompute
   `{eid: position}` once per tick.
3. The adaptive batch measurement must include insertion + `_apply_anchor`
   (currently measures construction only) so a slow relayout shrinks the batch.

## 5. H4 — arrival smoothing: dribbled flush + diff-mode sync

### 5.1 Dribble (extends the gate, does not replace it)

`_do_flush` surfaces at most `DRIBBLE_K = 4` posts per tick; the rest stream in
on `DRIBBLE_TICK_MS = 250` ms timeouts, K at a time, reusing the existing
`_pending_anchor` re-apply (feed_view.py:993-1001) so the anchored post never
moves while the dribble runs. Rules:

- The METRICS_GATE_MS settle stays FIRST (posts still appear fully populated);
  dribble applies at the surface step, not the buffer step.
- Pill label decrements with the remaining buffer; tapping the pill (explicit
  intent, `scroll_to_top=True`) flushes everything immediately — dribble is
  only for the passive/anchor path.
- Ranked feeds: dribbled posts keep the current flush position contract
  (feed-smoothness-v1 §5 J4 unchanged); no re-sort of loaded cards (I5).
- Normative shape (values are tuning knobs, §11 Q3): ≤ K widgets per tick,
  ticks ≥ 200 ms apart, full buffer surfaced within `ceil(N/K) × 250 ms + 500 ms`.

### 5.2 Diff-mode `_sync_window` (lands feed-smoothness-v1 §3 J2, unimplemented)

Replace step 3's remove-all/re-append (feed_view.py:887-929) with: removals for
dropped ids; common prefix/suffix of (box order, target order) untouched; middle
mutated with `insert_child_after` (the `_hydrate_chunk` pattern). **Fallback to
full rebuild when the changed-middle set exceeds 50 % of the window** (refilter
toggle) — normative; the implementer proves GNOSTR-CURATE-P1 refilter
(raw/filtered toggle reorders the same ids) stays green with the existing
refilter tests (§11 Q4). This kills the O(window) reparent per page and makes
the anchor delta exact (only inserted-above heights count — smoothness-v1 I2).

### 5.3 Ranked re-sort stability

The engage/pulse feeds never re-sort loaded ids (keyset pages are consistent
with the tail's stored score; rank_sweep only moves future pages) — with §5.2
the viewport no longer reflows on page-in. If a live re-sort is adopted later,
the anchor contract extends unchanged: re-sort must run through diff-mode sync
with the anchor captured first.

## 6. H5 — ingest backpressure & thread hygiene

1. **Rate-backoff replay pacing**: when `_rate_backoff_until` expires, parked
   REQs currently re-enqueue at once — route the replay through the existing
   `REQ_FANOUT_RATE` smoother (client.py:94) so the release is ≤ 8 REQ/s/relay,
   same shape as the reconnect replay (`_replay_enqueue`).
2. **Engagement REQ coalescing**: `_maybe_engagement_backfill` re-fires for
   overlapping windows on every sync. Add a per-id TTL memo (ids requested in
   the last `ENG_REQ_TTL_S = 600` s are dropped from the next REQ); the
   courtesy single-flight already bounds concurrency. Parked-during-backoff
   coalescing (last-wins per sub_id) already exists — keep.
3. **Arrival pump**: a burst of N relay events currently schedules per-event
   main-thread dispatch. Coalesce: the ws thread appends to a client-level
   deque and signals once; the main-thread pump drains ≤ `ARRIVAL_PUMP_BATCH =
   50` events per idle callback (save + `event-received` per event inside the
   pump). 500-event burst = 10 pump callbacks, not 500 idle sources. The
   pill/`buffered_new` path is already O(1) per call — unchanged. The pump is
   required **independently of N1**: idle-source flooding is orthogonal to
   verify speed (§8 #2 note).
4. **Thread hygiene** (retained — asyncio consolidation DEFERRED, §8 #5):
   before replacing `self.ws` in `start()`, call `ws.close()` on the old app
   and keep a weak ref to its run_forever thread; on `on_close`,
   `join(timeout=5)` the tracked threads off-main (idle hop) so half-dead
   sockets cannot accumulate readers. Log a warning when total live ws threads
   exceed `2 × connected relays + 2`. If a shared-loop transport lands in a
   future lane, this item is superseded and V7 becomes a no-op.

## 7. Acceptance criteria & test vectors

Hard bar (user): **zero main-loop lag > 250 ms during a 500-event ingest burst
on FuriPhone; zero visible position shift of the anchored post.** This bar
transfers unchanged to every wave and to every adopted native candidate.

- **V1 (device, normative).** FuriPhone flatpak, `start_loop_lag_probe` active.
  Scripted burst: `python3 tools/feed_burst.py --events 500` (new test tool:
  inserts 500 kind-1 events + engagement for a test pubkey into the DB and
  fires a feed rebind + flush; no relays needed). With `--verify`, the corpus
  is first run through the production verify path (`batch_verify`, or the N1
  native path when present) so the GIL-contention window overlaps the flush —
  V1 then measures the combined cost N1 relieves. Assert on the run log:
  `grep '🎬\[PERF\] main-loop lag'` → zero lines with value > 250; zero
  `🎬[STALL] main loop silent` lines. Baselines for contrast: log A (138 lag
  lines, 80 > 250 ms, max 8463 ms), log B (max 22,121 ms).
- **V2 (unit, deterministic).** Instrumented Database wrapper counting calls.
  `_sync_window` over 50 missing ids → `engagement_tallies_for_events` called
  exactly 1× (page-level), `user_reaction` 0×, `user_zapped_event` 0×.
  `PostWidget(..., seeds fully populated)` constructed against a mock db that
  raises on ANY method → constructs clean (I1).
- **V3 (anchor, pixel-delta).** Headless Gtk harness: scroll to value v,
  anchor widget W straddling top edge; flush 20 buffered posts. Assert
  `adjustment.value_new - adjustment.value_old == Σ height(inserted-above) ± 1 px`
  and W's `compute_bounds()` y unchanged (smoothness-v1 V2 extended to the
  dribbled path: assert after the LAST dribble tick and after each tick).
- **V4 (off-main).** Wrap `get_feed_pulse`/`get_feed_engagement` to record
  `threading.current_thread().name` → never `MainThread` during scroll paging;
  the apply callback runs on main (assert via `GLib.mark_*` or thread name).
  Additionally assert max observed `db.lock` hold by a page job < 100 ms
  (lock-hold rule, §3).
- **V5 (dribble).** Flush 50 buffered posts: ≤ 4 widgets surfaced per tick,
  ticks ≥ 200 ms apart (timer slack), all surfaced within
  `ceil(50/4) × 250 ms + 500 ms`; pill tap mid-dribble flushes remainder
  immediately.
- **V6 (replay pacing).** Unit: park 20 REQs under a 1 s backoff deadline;
  after expiry, releases observed ≤ `REQ_FANOUT_RATE` per simulated second.
- **V7 (threads).** Simulated relay flap ×10 (close+restart with fake sockets):
  live ws-thread count returns to baseline ± 2; no monotonic growth across
  flaps. (Active because §8 #5 is deferred.)

Native-track gates (from HYDRATE-NATIVE §7, adopted verbatim):

- **N-A (W1 gate).** On-device `bench_db.py` Q1-equivalent < 50 ms per 30-card
  burst; event_targets netting vector (§ JSON block) green; backfill runs once
  on upgrade (measured 2.2 s for 10,012 rows on-device).
- **N-B (N1 gate).** `bench_crypto.py` D-path ≥ 2,000 ev/s on librem5; BIP-340
  vector accept + tamper-reject green; ecdsa `batch_verify` fallback still green
  when the `.so` is absent; pin `batch_verify` return semantics in a test
  before any caller relies on them (§11 Q6).
- **N-C (N2 gate).** orjson byte-identity test in CI (2,048/2,048); pre-flight:
  re-run `bench_json.py` inside the flatpak SDK (Python 3.14) to confirm the
  delta survives 3.14's faster stdlib json before finalizing swap scope (§11 Q7).

## 8. Native-lane merge decisions (adopt / defer / reject)

Decisions on every candidate from both lanes, per the §8 merge rules of the
branch draft. Measurements cited are on-device (FuriPhone aarch64,
`bench/hydrate_native/`); full record in `hydrate-native-v1.md`.

| # | candidate | source | decision | rationale |
|---|---|---|---|---|
| 1 | `event_targets` normalized tally index (pure SQL) | tux R1 | **ADOPT — W1 foundation** | 1,114 ms/widget → 0.36 ms (3,100×); batched LIKE still 29 s (Q2), so the branch-draft §8 conditional ("fast path mandatory if batched LIKE > 50 ms") fires. Also a **prerequisite for H2**: off-main jobs share `db.lock`; a multi-second scan off-main starves main-thread DB calls as hard as on-main. Schema: `event_targets(event_id, target_id, kind, pubkey, created_at, content)` for kinds 1/6/7, `idx_event_targets_target(target_id, kind)`, maintained transactionally in `save_events`; Python bucketing unchanged. Migration + one-time backfill; zero packaging impact. |
| 2 | ctypes shim over `libsecp256k1` (BIP-340 verify) | tux R2 | **ADOPT — parallel track N1** | 14× verify throughput (167 → 2,347 ev/s); shrinks the burst GIL-contention window 14× (12.3 s → 0.87 s per 2,048 events) — the verify thread is a sustained GIL hog during exactly the V1 measurement window, and ctypes releases the GIL inside every `secp256k1_*` call. Keep ecdsa `batch_verify` as fallback when the `.so` is absent. Normative implementation constraints (measured pitfalls): xonly output buffer **≥ 64 bytes** (Debian 0.2.0-git writes 64; 32-byte buffer = heap corruption); `restype`/`argtypes` mandatory on aarch64; exactly one libsecp256k1 in the process (`RTLD_LOCAL`). Flatpak module `libsecp256k1` (upstream tarball, `--enable-module-schnorrsig`); runtime does not ship the `.so` (verified absent in org.gnome.Platform//51). BIP-340 vector test (N-B) mandatory. |
| 3 | orjson on hot paths | tux R3 | **ADOPT — parallel track N2 (opportunistic)** | 2.1× frame loads / 4.0× canonical dumps / 10.3× REQ frames; ~120 ms saved per 2,048-frame burst — small vs #1/#2 but nearly free. cp314 manylinux aarch64 wheel exists (3.13.0); manifest already has the per-arch-wheel pattern (Pillow). Byte-identity test (N-C) mandatory; scope gate: re-bench under 3.14 first (§11 Q7). |
| 4 | main-thread blocking-I/O audit | tux R4 | **ADOPT — folded into W1 review** | The 22 s stall class (log B) is already fixed (FREEZE-LEGION, client.py:1099); the sibling audit (`queue.get()` without timeout, lud16/zap invoice fetches, DNS on main) is cheap grep + targeted timeouts. |
| 5 | asyncio relay consolidation | tux R5 | **DEFER** | Full transport rewrite touching every relay behavior with hard-won guards (chunking, EOSE, parking, Tor). Thread churn (99 threads) is real but not a dominant measured stall cost. Consequence: **H5.4 thread hygiene is retained** (the branch-draft "subsumes H5.4" condition did not fire) and **V7 stays active**. Revisit if thread count itself shows up in a stall dump. |
| 6 | post_stats tallies fast path | miku open question 1 | **REJECT — superseded by #1** | `post_stats.reactions` double-counts a same-author like+re-like (delta path) and has no emoji buckets; `event_targets` preserves the exact Python bucketing at 0.36 ms/call. The branch-draft open question is closed. |
| 7 | coincurve | tux §3 | **REJECT** | 21.0.0 exposes no BIP-340 API (dir() on-device); no cp314 wheel (GNOME 51 runtime is 3.14); vendored libsecp256k1 interposes ctypes symbols (reproduced segfault). Dead end twice over. |
| 8 | Rust/PyO3 SQLite extension | tux §3 | **REJECT** | Post-#243 every shipped query is ≤ 52 ms except the LIKE scan, which is a schema problem #1 fixes 3,100× in pure SQL. A native SQL layer buys ~0 ms and adds a build chain. |
| 9 | batched `executemany` / pre-compiled tallies | tux §3 | **REJECT** | Q2 measured: batching the LIKE query to 30 ids still costs 29 s — the scan is the cost, not the call overhead. |
| 10 | PyPy / Cython-ized verify | tux §3 | **REJECT** | ctypes gets 14× with zero build-chain cost; Cython adds a compile step to a pip-install flatpak for less speedup than #2. |
| 11 | wholesale stdlib-json replacement | tux §3 | **REJECT (hot paths only)** | orjson where it's hot (#3) is enough; `json` remains for config/settings paths. |
| 12 | GtkListView / native list virtualization | miku §8 conflict watch | **DEFER** | §5.2 diff-mode is the incremental path; a native list is the end-state. If adopted later, the V1/V3 acceptance bar transfers unchanged and re-sort must still run through diff-mode-style anchored updates (§5.3). |

## 9. Implementation waves (each independently shippable, each gated by V1)

Renumbered from the branch draft (old W1→new W2, old W2→new W3, old W3→new W4,
old W4→new W5) to insert the SQL foundation first — tux's "DO FIRST" ordering,
justified by the lock-hold rule (§3).

1. **W1 — SQL foundation** (tux PR-A + R4): `event_targets` table + migration +
   one-time backfill + `engagement_tallies_for_events` swap + blocking-I/O
   audit. Gate: N-A + V1. Even before H1 lands, this alone collapses the
   per-widget LIKE-scan cost (dump A class shrinks 3,100× at the query level).
2. **W2 = H1** (seeds + `user_reactions_for_events`): kills dump A class
   outright (constructor hits zero DB). Gate: V2 + V1.
3. **W3 = H2** (feed query worker): kills dump B class. Gate: V4 + V1.
4. **W4 = H3 + H4** (budget hardening, dribble, diff-mode sync): kills the
   arrival-jank and page-in reflow. Gate: V3 + V5 + V1.
5. **W5 = H5** (replay pacing, coalescing, arrival pump, thread hygiene):
   kills the burst source and the thread creep. Gate: V6 + V7 + V1.
6. **N1 — ctypes verify** (tux PR-B): independent of W2–W5; can land any time
   after W1. Gate: N-B.
7. **N2 — orjson** (tux PR-C): independent; can land any time. Gate: N-C.

## 10. Verification commands (repo conventions)

- `pytest tests/test_feed_view.py tests/test_feed_model.py tests/test_post_widget.py`
  (extend with V2/V4/V5/V6 harnesses)
- `black --check . && isort --check-only . && flake8` (max-line-length 120)
- Device: V1 burst + `grep` assertions on the flatpak run log
- Native gates: `bench/hydrate_native/bench_db.py` (N-A), `bench_crypto.py`
  (N-B), `bench_json.py` (N-C pre-flight, inside flatpak SDK for 3.14)

## 11. Resolved open questions (audit trail)

Every open question from both parent lanes, and where it went:

| # | question (source) | resolution |
|---|---|---|
| Q1 | Tallies fast path: post_stats vs LIKE scan? (miku draft OQ1) | **RESOLVED → adopt event_targets, reject post_stats** (§8 #1, #6). The §8 conditional fired: batched LIKE measured 29 s ≫ 50 ms. |
| Q2 | load_first spinner vs skeleton (miku draft OQ2) | **DECIDED: spinner** (§3). Skeleton deferred; product may revisit without spec impact. |
| Q3 | DRIBBLE_K / DRIBBLE_TICK_MS values (miku draft OQ3) | **Closed as tuning knobs**: normative shape in §5.1 (≤ K/tick, ticks ≥ 200 ms, full surface within ceil(N/K)×250+500 ms); starting values 4/250 ms tuned on-device under V5. |
| Q4 | Diff-mode must not regress CURATE-P1 refilter (miku draft OQ4) | **Converted to normative requirement + test** (§5.2): full-rebuild fallback when changed-middle > 50 % of window; existing refilter tests must stay green. |
| Q5 | libsecp256k1 ≥ 0.4 xonly write size? (tux OQ1) | **Resolved by mitigation** (§8 #2): always allocate ≥ 64 bytes (harmless superset on every ABI); N-B vector test guards regressions. |
| Q6 | `batch_verify` returns batch count, not event count (tux OQ2) | **Implementation gate in N1** (§7 N-B): pin the semantics in a test before any caller relies on them. |
| Q7 | orjson delta under Python 3.14 (tux OQ3) | **Pre-flight gate in N2** (§7 N-C): re-run `bench_json.py` in the flatpak SDK before finalizing swap scope. |
