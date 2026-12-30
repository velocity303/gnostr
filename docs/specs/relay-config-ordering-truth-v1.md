# gnostr relay-config-ordering-truth-v1 — unified relay ordering + sync truth semantics

Status: DRAFT spec (GNOSTR-RELAYCFG, t_8bdd81f1). No app code changes in this
document; each card in §7 is one code-cat card (~1h each).

Verified against `origin/main @ 6a3480a` (includes relay roles v1/v2,
RELAY-GLOBAL-FIX, RELAY-AUTOSYNC, multi-account-switching §B/§D, and the
outbox retry machinery).

```json
{
  "spec_id": "relay-config-ordering-truth-v1",
  "domain": "nostr",
  "claim": "Ordering is fixed by a per-account unified order list over the merged effective view (containers keep membership; order lives in one list), and sync truth is fixed by making relay_autosync.reconcile the ONLY own-10002 ingest path, adding a monotonic publish clock for 10002/10050, and treating 'replaced: have newer event' as a dead-bytes signal (drop + reconcile) instead of a retryable error.",
  "citations": ["NIP-01 §Replaceable Events (kind<10000, (pubkey,kind,created_at) replacement)", "NIP-65 §Outbox model (kind 10002, r-tags, no ordering semantics)", "NIP-17 (kind 10050 DM relays)"],
  "code_contract": {
    "api_or_abi": "client: _effective_relay_entries() applies per-account config key relay_order:[url]; move_relay_entry(url,delta) swaps in the merged view and materializes relay_order; relay_entries.relay10002_tags unchanged (follows effective order). failure_copy.classify_rejection gains bucket 'replaced'. client: per-account relay_list_ts floor -> created_at=max(now,last+1) for kinds 10002/10050. §D pull: fetch_user_relays(replace=True) replaced by newest-across-relays collect + _autosync_reconcile.",
    "test_vectors": ["V1-V6 in §6"],
    "standardness_vs_consensus": "NIP-65 defines NO ordering semantics for r-tags — published order is advisory-only and MUST NOT be read back as authoritative (reconcile ignores tag order). Per-relay LWW + tombstones is a gnostr-local merge policy, not a protocol rule; other clients will whole-list-replace."
  },
  "open_questions": [
    "Exact rejection strings per relay impl: nostr-rs-relay 'replaced: have newer event' (observed, blade17); strfry uses 'rejected: event is too old or was already deleted' — code-cat to confirm both substrings against relay sources before finalizing classify_rejection patterns (R1).",
    "§D pull EOSE window: 5 s acceptable on mobile? Fallback = use newest-so-far at window close (spec assumes yes; revisit if login feels slow).",
    "relay_order published as a side effect of 10002 tag order (free, advisory) — confirm code-cat adds no new event kind for order."
  ]
}
```

## 0. Motivation (James, 2026-12-30)

1. **Ordering UX.** Global relays always sit at the BOTTOM of the relay list;
   users cannot rank a global relay above account-local relays. "More
   flexibility around the relay list order."
2. **Sync truth.** Relay settings sync between devices is unreliable: the app
   pulls lists from public sources BUT also **resurrected OLD relays**
   configured a while back. "Confidence that the current settings are the
   absolute truth in what relays are configured will be very important."

Live evidence: blade17 outbox rows for kind-10002/10050, `attempts: 3`,
`last_error: 'replaced: have newer event (all 3 relays rejected)'` — the
replacement path for relay-list events is already fighting relays.

## 1. Current state (verified line-by-line against main @ 6a3480a)

**Ordering.**

- `client._effective_relay_entries` (client.py:2659) merges the account
  bucket `relay_entries` (per-account config) with the device-level
  `global_relay_entries` by **concatenation**: account entries in container
  order, then global entries appended after (account entry wins a url
  collision). Global is therefore structurally always last.
- `client.move_relay_entry(url, delta)` (client.py:3169) resolves the owning
  container via `_entry_store(url)` and swaps **within that container** — a
  global entry can only move inside the global block, never across an account
  entry. This is the exact wall James hit.
- The UI affordance is already right: every row (globals included) carries
  44px up/down/remove suffix buttons (dialogs.py:651-664). The model, not the
  widget, is the limitation.
- Order already feeds real usage: `connect_all` iterates
  `enabled_urls(effective)` in order; `relay10002_tags(effective)` publishes
  r-tags in effective order; `dm_relay_defaults` picks the first write-role
  entries. Order is preference, never a correctness gate.

**Truth / sync.** Four independent defects compose into "old relays come
back":

- **D1 — §D pull is a blind, first-arrival replace.** `set_keys` arms
  `_relay_pull_pending` (client.py:3451); the first relay CONNECTED edge
  (client.py:7791-7795) calls `fetch_user_relays(replace=True)`, which REQs
  `{kinds:[10002],authors:[me],limit:1}` to every read relay
  (client.py:3216-3227). The **first** own-10002 event that arrives consumes
  the `_import_replace` flag and replaces the account bucket wholesale via
  `replace_from_profile` (relay_entries.py:228) — **no created_at check, no
  tombstone check**. Relays answer REQs with arbitrary subsets; a lagging
  relay (one that never received the newest list — e.g. because the publish
  was rejected there as `replaced`, see D3) answers with an OLD event and the
  local config rolls back to it. This is the resurrection.
- **D2 — opportunistic own-10002 merge is ungated.** Any own-10002 arriving
  on a live sub with no pending flag hits `_merge_relays` additively
  (client.py:6152-6154) — a stale event on the wire re-adds deleted relays
  with no clock gate.
- **D3 — the outbox re-fires permanently-dead replaceable bytes.** A
  replaceable-kind publish rejected `OK … false: "replaced: have newer
  event"` classifies as **generic** (failure_copy.py:100-113 has no pattern
  for it), so the 15 s sweep auto-retries the **same signed bytes**
  (client.py:4704-4757) up to `AUTO_RETRY_MAX_ATTEMPTS=3` — exactly the
  blade17 evidence. For a replaceable event, re-firing identical bytes can
  never succeed: the relay holds a newer `created_at` and will reject it
  forever. Manual "Retry now" re-fires the same dead bytes too.
- **D4 — partial acceptance is never reconciled.** The first OK finalizes and
  deletes the outbox row (client.py:4894, `_unqueue_accepted_publish`) even
  when other write relays rejected. The wire then diverges per relay, and the
  next §D pull from a lagging relay triggers D1.
- **D5 — no monotonic publish clock.** `publish_relay_list` stamps
  `created_at = int(time.time())` (client.py:3260; same for 10050 at 7767).
  Two edits in the same second, or two devices with equal clocks, produce tied
  `created_at`; NIP-01 replaceable handling keeps first-seen → permanent
  divergence neither side can overwrite. The `max(now, last+1)` floor pattern
  already exists for kinds 3/10000 (`_list_clock_ts`) but not for 10002/10050.

What is already right: `relay_autosync.reconcile` (relay_autosync.py) is a
correct per-url LWW merge with tombstones, wire-projection-only comparison
(`_WIRE_ROLES = ("read","write")`, dm folded into write), global/sync
preservation, and conflict surfacing. The bug is that it is **not the only
ingest path** — D1/D2 bypass it entirely.

## 2. Ordering model (unified effective order)

**Storage.** New per-account config key `relay_order: [url, …]` — a list of
relay urls giving the user's rank over the **merged effective view**.
Membership stays exactly where it is today (account bucket + device-level
global list; global semantics unchanged: survives account switch, shared
across accounts). Order is per-account: two accounts on one device may rank
their relays differently.

**Effective view.** `_effective_relay_entries()` = merged entries sorted by
position in `relay_order`; any url absent from `relay_order` sorts after all
listed urls, in today's implicit order (account container order, then global
container order). An empty/missing `relay_order` reproduces current behavior
exactly — backward compatible, no migration.

**Reorder.** `move_relay_entry(url, delta)` operates on the merged ordered
view: swap `url` with its adjacent entry in the view, then write the full
effective url order back into `relay_order` (materialized on first move).
Cross-container moves become possible: a global can be ranked above any
account relay. Same-container moves keep working (they just rewrite the same
list). Debounced publish still fires (RELAY-GLOBAL-FIX rule: a move can flip
which shadow-copied entry wins, so always re-publish, debounced).

**Wire.** `relay10002_tags(effective)` already follows effective order, so
published r-tag order follows the unified ranking **for free**. NIP-65
defines no ordering semantics — other clients may ignore it. Order is
therefore **advisory on the wire**: `reconcile` never compares or applies
order (unchanged: it is url/roles-keyed). A device learns order only as a
side effect of `replace_from_profile` (manual Import) — acceptable; local
reorder always stamps newer.

**Usage impact.** Display order = effective order (settings list).
Connection order = `enabled_urls(effective)` order (unchanged code path, now
unified). Write fan-out unchanged (every write relay receives the event;
order never gates delivery). Tie-breaks that pick "first N" (`dm_relay_defaults`,
retry candidate order) follow the unified ranking — top of the list = most
preferred.

**Affordance.** Keep the existing up/down buttons (house GTK4 idiom, 44 px
targets, mobile-first on Librem 5). Add: `up` insensitive on the first row,
`down` insensitive on the last. **No drag-and-drop** — `AdwPreferencesRow`
drag-reorder is not a house idiom and is touch-hostile at this row density.

## 3. Global vs account-local merge

- Membership: unchanged. Two containers, dedupe by url, account entry wins a
  collision (the global copy is hidden from the list while shadowed — today's
  behavior, RELAY-GLOBAL-FIX).
- Order: unified via `relay_order` — a user-ranked global outranks any local.
  A collision row occupies the account entry's position.
- Roles/enabled on collision: account entry's values win (unchanged).
- Publish projection: unchanged — enabled effective entries carrying
  read/write/dm, in effective order. Global entries that carry wire roles are
  advertised (today's behavior); `sync`/`search` stay local-only flags.

## 4. Truth semantics

**Canonical set.** The local effective view is the absolute truth. The wire
(kind-10002 across relays) is a **projection** that converges toward local
truth. Incoming own-10002 events never wholesale-replace local state — the
single exception is the explicit user "Import from profile" action, which is
a deliberate override and keeps `replace_from_profile` semantics (including
global/sync preservation).

**Ingest rule (fixes D1 + D2).** All automatic own-10002 ingestion — the §D
login pull and the periodic autosync tick — goes through
`relay_autosync.reconcile` (per-url LWW + tombstones + preservation), which
already implements the resurrection guard (`remote only, tombstone newer →
stay deleted`).

- **Newest-across-relays selection.** The pull/tick REQs own-10002 on all
  read relays and collects candidates until every answering relay hits EOSE
  or a 5 s window closes, then reconciles against the **max created_at**
  seen — never first-arrival. (Fixes the lagging-relay rollback.)
- **§D pull** becomes: collect → reconcile → publish-if-drift. The
  `replace=True` import flag is no longer set on login; `fetch_user_relays`
  keeps `replace=True` only for the manual Import button.
- **Opportunistic own-10002 on live subs** (D2): ignored. The reconciler owns
  all own-10002 ingestion; a random stale event on a feed sub is not a
  sync signal. (Peer 10002 storage for outbox routing is untouched.)

**Publish clock (fixes D5).** Per-account persisted floor `relay_list_ts`
(same pattern as `_list_clock_ts` for kinds 3/10000): every 10002/10050
publish stamps `created_at = max(now, relay_list_ts + 1)` and persists the
floor. Poison guard: if the stored floor exceeds `now + 3600` (bad clock
poisoned the replaceable chain), reset the floor to 0 and stamp `now`.

**Replaced-rejection handling (fixes D3).** New `classify_rejection` bucket
**`replaced`**, matching `replaced`, `have newer event`, and strfry's
`event is too old` (open question 1 — confirm exact strings). Policy for
replaceable kinds: a `replaced` rejection means the wire holds a newer event
and the queued bytes are **permanently dead** —

1. delete the outbox row (never re-fire identical bytes; never auto-re-sign —
   Bunker-hostile, see §6),
2. schedule a drift reconcile (the same path as an autosync tick): fetch
   newest-across-relays → `reconcile` → publish from **current local truth**
   with a fresh clock if the local projection differs from the remote.

If local truth really is newer (the common case: one lagging relay rejected
while another accepted), the reconcile re-publishes a strictly-newer event
that every relay takes. The autosync loop becomes the convergence engine for
**D4** too: partial acceptance leaves per-relay divergence, and the next tick
(or the `replaced` trigger above) converges it. First-OK-finalizes stays.

**User-visible state (confidence).** Relay page gains one sync-status line
under the page title:

- `Relay list synced · published 2 min ago` (account-level
  `relay_list_last_publish = {ts, ok}` set from the OK/status handler for
  the newest 10002 event id),
- `Publish pending (offline)` while an outbox row for 10002/10050 is open,
- `Syncing…` while a reconcile is in flight,
- `N conflicts — review below` while conflicts are open.

Conflicts: the `relay-sync-conflicts` signal (today a toast in main.py:114)
gains a persistent section on the relay page — one row per conflicted url
with the reason and two buttons: **Keep mine** (stamp local newer + publish)
and **Accept relay** (apply remote roles + publish). Manual overrides only;
the reconciler never guesses (requirement-4 rule preserved).

## 5. Multi-device merge rule

**Chosen: per-relay LWW with tombstones** (already `relay_autosync.reconcile`
— this spec makes it the sole ingest path rather than adding a new rule).

Justification vs whole-list LWW (latest `created_at` replaces everything):
a relay list is a set of independent per-relay facts. Device A adds relay X
while device B adds relay Y → whole-list LWW silently loses one addition.
Per-relay LWW keeps both; tombstones keep the later deletion from
resurrecting; role-stripping conflicts surface instead of guessing. The
`created_at` tie problem (D5) is neutralized by the monotonic floor on each
device, and cross-device same-second ties resolve via the reconcile's
publish-if-drift step producing a strictly-newer event.

Order conflicts: order is advisory (§2); last local reorder wins locally,
remote order is never auto-applied.

## 6. Edge cases

- **Relay removed while offline.** Tombstone stamped (existing), debounced
  publish fails → outbox row holds the signed event; on reconnect the row
  re-fires; if rejected `replaced` → §4 replaced-policy (drop + reconcile).
  Tombstone prevents D1-style resurrection meanwhile. No change beyond R1.
- **Publish partially accepted.** §4: first OK finalizes; divergence is
  drift; the autosync tick / `replaced` trigger converges it. Per-relay
  `relay_last_publish` already shows per-relay truth in row details
  (dialogs.py:740).
- **Bunker signer sessions.** Replaced-triggered re-publish goes through the
  normal signer path (one approval prompt for the new event), never a silent
  re-sign of dead bytes. `_dispatch_signed` re-checks the current pubkey at
  sign time (account-switch guard); the existing `flush_relay_list_publish`
  before account unbind stays. A Bunker denial parks the row in the `auth`
  bucket like any other publish (existing behavior).
- **Clock skew.** Poison guard in §4 (floor > now+3600 → reset).
- **User clears all relays.** Publishing an empty 10002 is valid and must
  work (reconcile already treats "remote empty" as real drift).
  `replace_from_profile`'s empty-is-noop guard stays — it protects failed
  fetches in the manual Import path only.
- **Account switch mid-publish.** Existing flush-before-unbind retained.

## 7. Cards for code-cat (~1 h each)

- **R1 — `replaced` bucket + dead-bytes policy.** `failure_copy.classify_rejection`
  gains `replaced` (confirm relay strings first — open question 1);
  `AUTO_RETRY_POLICY_BUCKETS` excludes it; `_handle_ok` false-path for
  replaceable kinds: drop row + schedule reconcile. Tests: V2.
- **R2 — monotonic clock for 10002/10050.** `relay_list_ts` floor in account
  config, `max(now, last+1)` at both stamp sites, poison guard. Tests: V3.
- **R3 — §D pull → reconcile.** Replace the login `fetch_user_relays(replace=True)`
  with newest-across-relays collect (EOSE/5 s window) + `_autosync_reconcile`;
  drop the opportunistic own-10002 additive merge (client.py:6152-6154).
  Tests: V1, V4.
- **R4 — unified ordering.** `relay_order` config key; `_effective_relay_entries`
  sort; `move_relay_entry` on the merged view; up/down insensitivity at list
  ends. Tests: V5.
- **R5 — sync-status UI.** Account-level `relay_list_last_publish` tracking;
  status line on the relay page; persistent conflict rows with Keep-mine /
  Accept-relay buttons wired to stamp+publish. Tests: V6.

R1-R3 (truth) and R4 (ordering) are independent lanes; R5 depends on R1-R3
signals only.

## 8. Test vectors (deterministic)

- **V1 resurrection guard.** Local: `wss://a` (rw, stamp 100), tombstone
  `{wss://old: 2000}`. §D pull collects own-10002 `created_at=1000` listing
  `[wss://a r, wss://old rw]`. Reconcile plan: no add (`old` tombstone newer),
  no update (local stamp newer), `publish=false`. Effective set unchanged.
- **V2 replaced rejection.** Outbox row kind 10002; relay answers
  `OK <id> false: "replaced: have newer event"` → `classify_rejection →
  "replaced"` → row deleted (attempts not incremented to give-up), one drift
  reconcile scheduled. A second identical OK is a no-op (row gone).
- **V3 clock.** Floor `relay_list_ts=1767000000`, `now=1767000000` → event
  `created_at=1767000001`, floor persists. Floor `= now+7200` → floor resets
  to 0, event `created_at=now`.
- **V4 newest-across-relays.** Relay X answers own-10002 `created_at=100`;
  relay Y answers `created_at=200` after X's EOSE. Reconcile runs once,
  against the `created_at=200` event; the 100 event never touches state.
- **V5 unified order.** Account `[A,B]`, global `[G]`, `relay_order` empty →
  effective `[A,B,G]`. Move G up twice → effective `[G,A,B]`,
  `relay_order=["G","A","B"]`, `relay10002_tags` r-tag order `G,A,B`. Move
  A up once → `[A,G,B]`. Reload from config reproduces `[A,G,B]`.
- **V6 status line.** Publish accepted → line reads `Relay list synced ·
  published <rel>`; offline edit → `Publish pending (offline)` while the
  outbox row is open; reconcile conflict → conflict row with both buttons
  functional (Keep-mine re-publishes with floor+1).

## 9. Explicit non-goals

- No new event kind for order (order rides 10002 tag order, advisory).
- No drag-and-drop reorder.
- No change to peer-10002 outbox routing or NIP-17 DM-relay lookups.
- No relay-side expectations beyond NIP-01 replaceable semantics (no
  tombstone events on the wire — tombstones stay local).
