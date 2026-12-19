# GNOSTR-REQBUDGET v1 — per-relay concurrent-subscription budget + NOTICE surfacing

- spec_id: `gnostr-req-budget-v1`
- status: SPEC (implementation is a follow-up code-cat card; this file defines the contract)
- base: `origin/main@4a0c89c`
- owner: miku (researcher) · implementer: code-cat
- sibling boundary: `docs/specs/relay-roles-v2.md` §5 owns the **publish-path** OK/CLOSED
  error-quieting (QUIET5, t_c34bce09). This spec owns the **subscription-path** REQ/NOTICE
  seam. The two meet only at the shared 10-minute per-relay surfacing throttle (§6).

## 0. Claim (falsifiable)

A per-connection concurrent-subscription budget of `NIP-11 max_subscriptions − 2`,
enforced at the single REQ-send choke point with class-priority admission
(feed > DM > group > search > rank), eliminates `too many concurrent REQs` rejections
on relay.primal.net (213× in `/tmp/err2.txt`, 2026-12-19) without reducing
feed/DM/group subscription availability. Falsification: any session where a
feed/DM/group sub is dropped or starved by the budget, or any primal NOTICE of
`too many concurrent REQs` reaches the socket after this spec is implemented.

## 1. Evidence (measured 2026-12-19, probes in this card's workspace)

### 1.1 NIP-11 declaration (curl, `Accept: application/nostr+json`)

`wss://relay.primal.net` → strfry 1.1.3:

```json
"limitation": { "max_limit": 500, "max_message_length": 1000000, "max_subscriptions": 20 }
```

`supported_nips: [1,2,4,9,11,28,40,45,70]` — **no NIP-42**, so no AUTH-elevated
subscription ceiling exists on primal; the declared number is the wall.

### 1.2 Empirical ceiling (probe 1, `probe_concurrent_reqs.py`)

One WebSocket, N REQs (`{"kinds":[1],"limit":1}`) spaced 50 ms (below the 18/s
token bucket — tests concurrency, not rate), all held open, 5 s listen:

| N sent | NOTICE `too many concurrent REQs` | EOSEs | CLOSED |
|---|---|---|---|
| 20 | 0 | 20 | 0 |
| 21 | 1 | 21 | 0 |
| 25 | 5 | 25 | 0 |

Ceiling = **exactly 20 per connection**, matching the NIP-11 declaration exactly.
N=21 → 1 NOTICE reproduced 4/4 runs.

### 1.3 The limit is per-connection, not per-IP (probe 3)

Two simultaneous connections, 15 REQs each (30 total from one IP): **0 NOTICEs**.
gnostr holds one connection per relay, so a per-connection budget == a per-relay budget.

### 1.4 EOSE is NOT an admission signal (probe 2, `probe_live_admission.py`)

21 REQs → 21 EOSEs, then one signed kind-1 event published: **exactly 20
subscriptions echoed it** (reproduced 2/2 runs). The over-limit sub receives EOSE
for its sub_id but is not kept open — it never streams live events. A client that
treats EOSE as success cannot detect the drop; only the NOTICE (best-effort; one
run collected 0 NOTICEs while the drop still happened) and the local budget can.

### 1.5 Current code state (main@4a0c89c)

- `client.py:81` `REQ_RATE_LIMIT = 18` token bucket paces REQ **rate** only
  (worker `process_queue`, refill ~line 400). No cap on **concurrent open** subs.
- `relay_sentinel.py:37` `MAX_SUBSCRIPTIONS_DEFAULT = 100` — the undeclared-relay
  planning fallback; `plan_chunks` (line ~536) caps one logical query's chunks at
  the declared value, but nothing caps the **sum** of all concurrent subs
  (feed + DM + group + search chunks + rank batches) on a relay.
- `active_sub_ids` (per `RelayConnection`) already tracks every open sub_id
  including chunk suffixes — the occupancy counter needs no new state.
- Two REQ send paths exist: direct (`NostrRelay.subscribe` when connected) and
  queued (`_enqueue` → `process_queue` worker, used by reconnect replay of
  `live_subs` and snapshot subs). Both funnel into `relay_send_req_chunks`.
- NOTICE handling is print-only (`client.py:518`) except NIP-42 challenges;
  `_closed_notified` (line 794) surfaces CLOSED `rate-limited:` once per connection.
- Reconnect replay (`on_open`, line ~559) re-enqueues the whole `live_subs` map
  at once — rate-shaped by the bucket, but unconstrained in concurrency.

## 2. Budget policy

All constants live next to `REQ_RATE_LIMIT` in `client.py`:

```
SUB_BUDGET_MARGIN    = 2    # headroom for CLOSE-latency races (see 2.4)
SUB_BUDGET_FLOOR     = 4    # never starve the mandatory classes
SUB_BUDGET_UNDECLARED = 16  # conservative: below the only measured relay (20)
```

**2.1** `sub_budget(url) -> int`:

```
declared = relay_sentinel.cached_capability(url).limits.get("max_subscriptions")
budget   = max(SUB_BUDGET_FLOOR, declared - SUB_BUDGET_MARGIN)   # declared present
budget   = SUB_BUDGET_UNDECLARED                                  # undeclared
```

primal: `20 − 2 = 18`. The budget is read at admission time (cache may refresh
between admissions); no network call on the hot path (sentinel rule).

**2.2 Occupancy.** `occupancy(relay) = len(relay.active_sub_ids)` — chunk suffixes
count individually (they are what the relay counts); base ids never coexist with
their chunk ids in the set (chunking replaces the base REQ).

**2.3 Slot lifetime.** A slot is held from the moment the REQ (or each chunk REQ)
is written to the socket until the first of:
- `CLOSED` received for that sub_id (existing `handle_sub_closed` already discards
  from `active_sub_ids` — the counter needs no extra release hook);
- client-initiated `CLOSE` (release at send time; the margin covers the race where
  the relay has not yet processed the CLOSE);
- connection teardown (`active_sub_ids` clears with the socket; replay re-acquires).

**2.4 Why margin 2.** CLOSE processing is asynchronous: after a swap/navigation the
relay may still count the closed sub for a few hundred ms. Two measured probes
(N=20 clean, N=21 rejected) show the wall is exact, so margin only needs to cover
CLOSE latency, not relay slack. Margin also absorbs the strfry idle-sweep race.

**2.5 Enforcement point.** One admission function, called by **both** send paths:

```
budget_admit(relay, base_sub_id, cls, n_chunks) -> admitted | queued | dropped
```

- queued path: inside `process_queue._worker`, after the token-bucket wait,
  before `relay_send_req_chunks` (rate and concurrency gates in series; order:
  auth gate → token bucket → budget).
- direct path: inside `NostrRelay.subscribe` when connected, before the direct
  `relay_send_req_chunks` call. If not admitted, the sub is enqueued (the worker
  applies the same gate), so the direct path never bypasses the budget.

Chunked plans are **all-or-nothing**: `plan_chunks` runs first; admission requires
`free ≥ n_chunks`; otherwise the whole base queues as one unit. Half-admitted
chunked queries are forbidden (partial results are silent data corruption).

## 3. Priority classes + admission when full

Class = integer, lower wins. Assigned by the caller at subscribe time
(default `CLS_FEED` for the exclusive slot; explicit at each call site):

| cls | class | examples (call sites on main@4a0c89c) | queue TTL |
|---|---|---|---|
| 0 | feed | `sub_following`, rotating feed queries (exclusive slot) | none (park, §5) |
| 1 | dm | `dm_sub`, NIP-17/NIP-17 inbox subs | none (park, §5) |
| 2 | group | group page `gmeta/gmemset/gtl/gmem` (`subscribe_on_relay`, exclusive=False) | none (park, §5) |
| 3 | search | search-ux-v1 enrichment REQs, chunked snapshots | 60 s |
| 4 | rank | NIP-85 rank/trust batches (`trust_shield.rank_req_filters` fan), curation-packs REQs | 120 s |

**3.1 Admission rules** (evaluated per connection, at `budget_admit`):

1. `occupancy + n_chunks ≤ budget` → admit.
2. Full and `cls ≤ 2` (mandatory class): evict admitted subs, newest first,
   class 4 then class 3 (LIFO within class), until space; evicted snapshot subs
   are cancelled (CLOSE sent, collector dropped, caller gets the existing
   subscribe-failed/empty-result path). If nothing evictable → park at queue
   head with 30 s bounded wait; on timeout **drop** (never send into a known-full
   relay — §1.4 proves the drop would be silent) and surface via §6.
3. Full and `cls ≥ 3`: enqueue by (cls, FIFO). TTL from §3 table starts at
  enqueue; expiry → drop + surface via §6.
4. Starvation bound: within a class, strict FIFO; a queued cls-3/4 item can only
   be pre-empted by eviction (rule 2), which is itself bounded by its TTL. A
   queued item is never starved by equal-or-lower class.

**3.2 exclusive swap unchanged.** The exclusive single-sub slot (feed rotation)
CLOSEs its predecessor before REQ'ing, so it always frees ≥1 slot first; it is
class 0 and never queues behind anything. `subscribe_on_relay(exclusive=False)`
(group/search/rank fan-out) is the main consumer of the budget — unchanged API.

**3.3 Ephemeral one-shots are cheap.** Snapshot subs auto-CLOSE at EOSE
(`client.py:~486`), so search/rank REQs hold slots for seconds, not minutes.
The budget's job is to keep their *burst* under the wall, not to ration them.

## 4. Reconnect burst shaping

**4.1** `on_open` replay keeps using `_enqueue` + `process_queue` (no new path).
The budget gate in the worker (§2.5) turns the replay burst into a drain: REQs
go out at ≤18/s and ≤budget open.

**4.2 Replay ordering.** `live_subs` replay is sorted by class priority (0→4),
FIFO within class, before enqueueing. Mandatory subs re-open first after a flap.

**4.3 Overflow = parked, not dropped.** If `len(live_subs) > budget` (structurally
possible: feed + DM + groups + opt-in sections on a 20-sub relay), the first
`budget` (by §4.2 order) are admitted; the rest are **parked**: kept in
`live_subs`, marked `budget_parked`, NOT sent, and admitted opportunistically
when a slot frees (navigation CLOSE, idle sweep, page close). Parked subs are
counted into the §6 surfacing. This is honest degradation: the relay's wall is
hard (§1.2), so a session that exceeds it must shed load visibly, not silently.

**4.4 No artificial stagger needed.** Rate is already bucket-shaped and
concurrency is now gated; adding extra sleep would only slow mandatory subs.

## 5. Interaction rules with existing machinery

| Mechanism | Disposition |
|---|---|
| Token bucket `REQ_RATE_LIMIT=18` | unchanged — rate gate; budget adds the concurrency gate after it |
| `exclusive` single-sub swap | unchanged (§3.2) |
| NIP-42 auth gate (`_auth_gate_wait`) | unchanged, evaluated before budget |
| `handle_sub_closed` | unchanged; its `active_sub_ids.discard` is the slot-release path |
| `plan_chunks` / `MAX_SUBSCRIPTIONS_DEFAULT=100` | unchanged for per-query chunk planning; budget uses its own §2.1 numbers for whole-session admission (the two defaults intentionally differ: 100 chunks may be *planned* on an undeclared relay but only 16 may be *open*) |
| idle-park / wake | unchanged; parked subs (§4.3) are a per-connection in-memory state, not persisted |

## 6. NOTICE surfacing (subscription-path seam)

**6.1 Classification.** A NOTICE whose text matches (case-insensitive)
`too many concurrent` or `concurrent reqs` or `rate limit` is class
`sub_limit`. (primal's exact string: `ERROR: too many concurrent REQs`.)

**6.2 One visible outcome per relay per 10 min.** `sub_limit` events — relay
NOTICEs (§6.1), local budget drops (§3.1 rules 2–3 TTL expiry), and parked-sub
events (§4.3, first occurrence after each flap) — feed one per-relay throttle
window of 600 s. On the first event in a window:
- one toast: `Subscriptions limited on <relay> — some content may be missing`;
- emit the existing subscribe-failed client signal with reason `sub_limit`
  (reuses the `handle_sub_closed` → `_notify` seam);
- badge `Sub limit` on the relay row **if** relay-roles-v2 §3.2 badge rendering
  exists at implementation time; toast-only otherwise.

**6.3 Boundary with relay-roles-v2 §5 / QUIET5.** QUIET5 owns the publish-path
OK/CLOSED classification (`failure_copy.classify_rejection`) and its 10-min toast
throttle. This spec owns the subscription-path NOTICE classification above. They
share the window semantics (600 s per relay) and MAY share the timer helper;
they must not merge classification tables (different transports, different copy).
If QUIET5 lands first, reuse its throttle; otherwise implement locally with the
same window constant.

**6.4 Print behavior.** The debug `print(f"NOTICE …")` stays (dev builds); the
new signal is additive. The once-per-connection `_closed_notified` flag for CLOSED
`rate-limited:` is unchanged (different transport, same 600 s window semantics).

## 7. Test vectors

**V1 — primal probe (deterministic reproduction).**
```
curl -s -H 'Accept: application/nostr+json' https://relay.primal.net/ \
  | jq '.limitation.max_subscriptions'          # → 20
python3 probe_concurrent_reqs.py 20 21 25       # → notices 0 / 1 / 5, eoses == n, closed 0
python3 probe_two_connections.py               # 15+15 across 2 conns → total_notices 0
```
(probe scripts ship with the implementation card; sources in t_763055dd workspace.)

**V2 — silent-drop semantics.** 21 REQs `{"kinds":[1],"limit":1}` on one
connection; publish one signed kind-1 event after all EOSEs; assert exactly 20
echoes of the event id. Asserts: EOSE ≠ admission; budget must be client-side.

**V3 — budget arithmetic (unit-level, no network).** declared=20 → budget=18.
Sequence on one connection (occupancy after each step):
```
admit feed(1)            → 1
admit dm(1)              → 2
admit group(4)           → 6
admit search chunks(10)  → 16
admit rank(2)            → 18
admit search(1)          → QUEUED (full)
admit feed(1)            → evict newest rank → 18 (rank evicted, search still queued)
admit group(1)           → evict newest rank → 18 (rank evicted)
admit group(1)           → evict newest search-admitted → 18
fresh connection, only feed/dm/group admitted (occupancy 18),
admit feed(1)            → nothing evictable (all classes ≤ 2) → PARKED 30 s → drop+surface
```
**V4 — replay shaping.** live_subs = {feed:1, dm:1, group:4, search:8, rank:8}
(22 subs), budget 18. Admission order feed(1)→dm(1)→group(4)→search(8)→rank(4 of
8): admitted 18, **parked = 4 rank** (lowest class, last). Assert: 18 REQs sent,
4 parked, exactly one §6 surfacing event, replay REQ order matches class priority.

## 8. Machine-readable handoff

```json
{
  "spec_id": "gnostr-req-budget-v1",
  "domain": "nostr",
  "claim": "Per-connection budget = NIP-11 max_subscriptions − 2, enforced at the REQ-send choke point with class-priority admission (feed>DM>group>search>rank), eliminates primal 'too many concurrent REQs' rejections without reducing feed/DM/group availability.",
  "citations": [
    "NIP-01 §REQ/CLOSED/NOTICE (subscription lifetime, NOTICE free-text)",
    "NIP-11 §limitation.max_subscriptions",
    "BIP-340 (probe event signing, nostr_utils.sign_event)",
    "docs/specs/relay-roles-v2.md §5 (publish-path boundary, 600 s window)",
    "strfry 1.1.3 behavior: probes V1/V2 (this card, 2026-12-19)"
  ],
  "code_contract": {
    "api_or_abi": "client.py: SUB_BUDGET_MARGIN=2, SUB_BUDGET_FLOOR=4, SUB_BUDGET_UNDECLARED=16; sub_budget(url)->int via relay_sentinel.cached_capability(); budget_admit(relay, base_sub_id, cls, n_chunks)->'admitted'|'queued'|'dropped' called from NostrRelay.subscribe (direct path) and process_queue._worker (queued path) after token-bucket wait; CLS_FEED=0 CLS_DM=1 CLS_GROUP=2 CLS_SEARCH=3 CLS_RANK=4 assigned at subscribe call sites; TTL search=60s rank=120s; parked set per connection; NOTICE class 'sub_limit' → one toast + subscribe-failed(reason='sub_limit') per relay per 600 s",
    "test_vectors": ["V1 probe outputs: max_subscriptions==20; N=20/21/25 → notices 0/1/5; 2×15 two-connection → 0 notices", "V2: 21 REQs + 1 published kind-1 event → exactly 20 echoes", "V3 admission sequence (occupancy table, deterministic)", "V4 replay shaping (18 admitted / 4 parked / 1 surfacing)"],
    "standardness_vs_consensus": "NIP-01 does not define admission semantics for over-limit REQs; primal/strfry 1.1.3 answers with NOTICE free-text + silent non-subscription (EOSE still sent, no live stream) — measured, not specified. Other relays vary: khatru/semisol variants answer with CLOSED; the budget must be client-side regardless of NOTICE arrival."
  },
  "open_questions": [
    "Measure declared-vs-empirical max_subscriptions on the other configured relays (nostr.watch, relay.damus.io, nos.lol, purplepages) with the probe script before implementation merges; SUB_BUDGET_UNDECLARED=16 may be too conservative or too loose per relay.",
    "Does any relay advertise max_subscriptions in NIP-11 but enforce a different number empirically (primal matched exactly)? Re-run V1 per relay; budget trusts declared − margin until a mismatch is measured.",
    "strfry NOTICE arrival is best-effort (one probe run collected 0 NOTICEs while the drop still occurred) — confirm whether NOTICE suppression exists under load or was a collection-window artifact; §6 must not depend on NOTICE arrival either way.",
    "If real sessions exceed budget on declared relays (many group pages + sections), is filter-merging (multiple #p in one feed filter) the right follow-up card? Out of scope here.",
    "Badge 'Sub limit' rendering depends on relay-roles-v2 P2 landing order (§6.2); confirm with QUIET5 implementer which throttle helper exists first (§6.3)."
  ]
}
```
