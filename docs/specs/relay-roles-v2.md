# gnostr relay-roles-v2 — full role taxonomy + pay-to-relay UX

Status: DRAFT spec (GNOSTR-RELAY-ROLES-2, t_fcbc0f18). No app code changes in this
document; each phase in §6 is one code-cat card.

Verified against `origin/main @ ef53cb2` (includes relay roles v1 from PR #161
and the NIP-65 outbox read model from PR #167).

## 0. Motivation

Roles v1 shipped four flags — `read`, `write`, `dm`, `search` — with NIP-65
marker seeding and NIP-50 search routing. Two pressures now push past v1:

1. **Comprehension.** Amethyst exposes a much richer relay UX (per-purpose
   lists: search, indexer, proxy, trusted, blocked, favorites, DM inbox,
   private storage). It is powerful but overwhelming for new users: every
   flag is surfaced flat, and several flags are client-local folklore with no
   wire meaning. gnostr needs a taxonomy that (a) covers what users actually
   mean when they say "this relay is for X", and (b) hides what they don't.
2. **Pay-to-relay surprise.** Relays increasingly answer a write with
   `OK <id> false "2: payment required: ..."` or gate reads behind NIP-42
   AUTH. Amethyst's lesson: it fans out blindly to every write relay and the
   user only learns a relay charges when the post silently never appears
   there. gnostr must surface the price *before* the write and never fail
   silently.

## 1. Current state (verified)

- `src/gnostr/relay_entries.py` — `RELAY_ROLES = ("read", "write", "dm",
  "search")`, `DEFAULT_ROLES = ["read", "write"]`, `normalize_entries()`,
  `urls_for_role()`. Pure GTK-free module; entries persist in GSettings as
  ordered `{url, roles}` dicts.
- `src/gnostr/client.py` — publish fan-out gated per target by
  `relay_sentinel.write_allowed()` (frozen gate order 1–6, gate 1 =
  `payment_required`); reads routed through `_routed_relays("read")`;
  `_dm_relays()` (kind-10050 list) and `_dm_outbox_relays()` (NIP-65 write
  markers) drive DM targeting; NIP-42 AUTH client per
  `docs/specs/nipw2026-1210-nip42-auth-v1.md` (auto-AUTH on
  `auth-required:` OK/CLOSED, up-front token handling for buzz-style relays).
- `src/gnostr/relay_sentinel.py` — `RelayCapability` record (NIP-11 `limitation`
  fields incl. `payment_required`, `auth_required`, `restricted_writes`, plus
  `fees_admission_msats`); `cached_capability()` is network-free; the only NIP-11
  fetcher is `groups.fetch_nip11` (TTL cache, `peek_nip11` hides negatives).
- `src/gnostr/failure_copy.py` — `classify_rejection()` buckets:
  `rate_limit | payment | auth | blocked | not_allowed | duplicate | timeout |
  generic`. Payment copy today: "Post saved on this device — a sync server
  needs payment before it accepts posts."
- Policy refusals (rate-limit / payment / block) keep the subscription closed —
  no auto-retry round (client.py, "Auto-round caps" comment).
- Media is **not** a relay concept in gnostr: NIP-96 file servers
  (`nip96.py`, `uploader.py`, My Files page) and NIP-B7 Blossom server lists
  (kind 10063) are separate, already-shipped subsystems.
- Zap receipts (kind 9735) publish to the zapper's write set
  (`docs/specs/zaps-payments-v1.md`); app-data (kind 30078) publishes to the
  write set (`appdata.py`).

## 2. Role taxonomy

### 2.1 Standardness tiers

Every candidate role is classified by where its meaning lives. This is the
anti-Amethyst lesson: never present a client-local flag as if it were protocol.

| Tier | Meaning | Examples |
|---|---|---|
| **wire** | marker/kind on the wire other clients honor | NIP-65 `read`/`write` markers (kind 10002); NIP-51 purpose lists (10006/10007/10050/10063) |
| **advertised** | relay-declared capability (NIP-11) | `payment_required`, `auth_required`, `restricted_writes`, NIP-50 support |
| **local** | client-internal routing flag | gnostr `search` flag (pre-NIP-51-list), Amethyst `outbox` |
| **dead** | draft-era concept with no canonical standing | draft-era relay-store kinds 10003–10007, `inbox_nip04`/`outbox_nip04` |

Two hard facts the taxonomy rests on:

- **NIP-65 markers are only `read` and `write`.** An `r` tag with no marker
  means both; unknown markers must be treated as both (quartz
  `AdvertisedRelayType` = READ/WRITE/BOTH). There is no `inbox`/`outbox`/
  `media` marker on the wire.
- **The draft-era relay-store kinds 10003–10007 are dead and their numbers
  have been repurposed by NIP-51** (10003 = Bookmarks, 10004 = Communities,
  10005 = Public chats, 10006 = Blocked relays, 10007 = Search relays).
  Any client still treating 10004/10005/10006 as "encrypted payloads /
  file blobs / high-priority inbox" is speaking a private dialect.

### 2.2 Candidate evaluation (the full list from the card)

| Candidate | Verdict | Reason |
|---|---|---|
| `read` (NIP-65) | **keep** (basic) | wire marker; drives REQ/feed sets |
| `write` (NIP-65) | **keep** (basic) | wire marker; drives publish fan-out |
| `search` | **keep** (advanced) | local flag in v1; wire equivalent is NIP-51 kind 10007 Search relays — P5 syncs both directions |
| `dm` | **keep** (basic) | gnostr role backed by canonical kind 10050 (NIP-51 "DM relays", where to receive NIP-17 DMs) |
| `inbox` | **reject — fold into `dm`** | Amethyst's "inbox" *is* the DM inbox (kind 10050). One name, one flag |
| `outbox` | **reject — not a per-relay role** | "outbox model" is the *read-side* strategy of reading authors' write relays (shipped in PR #167); it is not a flag a user sets on their own relay |
| `media` | **reject as relay role** | blob upload is server-side: NIP-96 file servers + NIP-B7 Blossom (kind 10063), both already shipped as separate concepts. A relay role would fork one concept into two UIs |
| `inbox_nip04` / `outbox_nip04` | **reject** | NIP-04 DMs are deprecated; gnostr DMs are NIP-17 gift-wrap. Amethyst keeps these flags for legacy interop only |
| zap receipt storage | **reject as role — fold into `write`** | kind 9735 receipts follow the zapper's write set (zaps-payments-v1 §1.4); a separate role would split zap visibility from post visibility |
| backup/sync (kind 30078 app-data) | **adopt as `sync`** (advanced) | real user story: "keep my contacts/app-data on my home relay, not the public ones." Covers kinds 30078, 3, 10002, 10050, 10000. When no relay has `sync`, these publish to the `write` set (unchanged v1 behavior) |
| private / inbox-only | **reject as role — badge instead** | privacy is a relay *property* (NIP-11 `auth_required`, `restricted_writes`; NIP-51 10013 private relays), not a routing role. Show it as a badge (§3.2), never a checkbox |

**Final v2 role set:** `read`, `write`, `dm`, `search`, `sync` — five flags,
three basic, two advanced.

### 2.3 Taxonomy table (per-role contract)

| Role | Event kinds flowing through it | Spec ref | Default on fresh relay | Tier |
|---|---|---|---|---|
| `read` | REQ targets for all read flows: 0, 1, 6, 7, 1059/13 (wrapped), 30023, 9735, 10002/10050 lookups | NIP-01, NIP-65 | **on** | wire |
| `write` | publish fan-out: 0, 1, 6, 7, 16, 30023, 9735 receipts, and (when no `sync` relay exists) 3, 30078, 10002, 10050 | NIP-01, NIP-65 | **on** | wire |
| `dm` | 10050 self-list membership; 13 gift-wrap publish targets; 10050/13 REQs | NIP-17, NIP-51 (10050) | off (client auto-seeds 1–2 from `write` set per DM spec) | wire |
| `search` | NIP-50 REQs only (search page) | NIP-50, NIP-51 (10007) | off | local → wire (P5) |
| `sync` | 30078 app-data, 3 contacts, 10002 relay list, 10050 DM list, 10000 mute list | NIP-01 (addressable/replaceable), gnostr appdata spec | off (falls back to `write`) | local |

### 2.4 Role → kind routing matrix

Publish-side (which role set each outbound kind uses; first match wins):

| Kind | Flow | Role set used | Notes |
|---|---|---|---|
| 13 (gift-wrapped DM) | DM send | `dm` ∪ peer's 10050 ∪ peer's NIP-65 write | already shipped (DM spec + PR #167) |
| 10050 | own DM relay list | `sync` if any, else `write` | replaceable |
| 10002 | own relay list (read/write markers) | `sync` if any, else `write` | markers derived from local roles: read→read, write→write, dm→write+read on DM relays |
| 3 | contacts | `sync` if any, else `write` | |
| 30078 | app-data (lists, drafts, settings) | `sync` if any, else `write` | |
| 10000 | mute list | `sync` if any, else `write` | |
| 0, 1, 6, 7, 16, 30023 | profile, notes, reactions, reposts, long-form | `write` | |
| 9735 | zap receipt | `write` | zaps-payments-v1 §1.4 |
| REQ (any kind) | feed / profile / thread | `read` | outbox model (PR #167) may add author write relays per-author |
| REQ with search | search page | `search` | NIP-50-capable only |

Read-side: `read` is the base set; the outbox read model (PR #167) augments it
per-author with that author's NIP-65 write relays. `search` never receives
non-search REQs; `dm` never receives non-DM REQs.

## 3. Pay-to-relay UX (NIP-11 + NIP-42)

### 3.1 Protocol facts (canonical)

- **NIP-11** (`text/nostr+json` document): `limitation.payment_required`
  ("payment before a new connection may perform any action"),
  `limitation.auth_required`, `limitation.restricted_writes`; `payments_url`
  (human/quote page); `fees.publication[]` = `{amount: msats, kinds: [...]}`
  (plus `admission`, `subscription`). `sats = ceil(msats / 1000)`.
- **NIP-42**: relay answers a REQ/EVENT with `CLOSED`/`OK` prefixed
  `"auth-required: "` or `"restricted: "`; client replies `["AUTH",
  <signed kind-22242 event with ["relay",url] + ["challenge",ch] tags>]`.
  gnostr's auth42 client already performs the auto-AUTH round.
- A paid *write* typically arrives as `OK <id> false "2: payment required: ..."`
  (numeric NIP-01 prefix `2:`) — already classified as `payment` by
  `failure_copy.classify_rejection()`.

### 3.2 BEFORE the write — capability badge (no network on hot path)

Source: `relay_sentinel.cached_capability(url)` only (populated by the existing
`groups.fetch_nip11` TTL cache). Never fetch NIP-11 synchronously at publish
time.

Badge states per relay row (Settings → Relays) and in the composer's relay
picker:

| Cached capability | Badge (plain copy) |
|---|---|
| `fees.publication` covers the pending kind | `Paid: ~X sats/post` |
| `payment_required` (any write) | `Paid relay` |
| `auth_required` or `restricted_writes` | `Sign-in needed` |
| `payment_required` + `auth_required` | `Paid · Sign-in needed` |
| no NIP-11 cached | *(no badge — unknown is silent, never "free")* |

Fee display rule: round msats up to whole sats; if a fee list covers multiple
kinds, show the fee for the kind being published, else the minimum.

### 3.3 DURING the write — the prompt (never silent, never auto-paid)

Standing policy (GNOSTR-BOLT11 / zaps-payments-v1): **a payment is never
automatic.** One payment boundary (invoice_card), one budget ledger.

Today `sentinel.write_allowed()` gate 1 *silently skips* `payment_required`
relays. v2 changes gate 1 from *skip* to *hold-for-consent*:

```
user hits Publish (kind K, target set T from `write` role)
        │
        ├─ split T by cached capability:
        │     T_free   = gates pass                     → publish now (unchanged)
        │     T_paid   = payment_required or fee(K) > 0 → HOLD, one consent prompt
        │     T_auth   = auth/restricted only           → auth42 auto-round (exists), then publish
        │
        ├─ prompt (single dialog, lists every held relay with its fee):
        │    "relay.example.com charges ~1,000 sats to publish posts.
        │     [Pay & publish]  [Publish without it]  [Cancel]"
        │    · Pay & publish     → invoice via payments_url / NIP-15 quote →
        │                           invoice_card boundary → on paid, release held
        │                           event to that relay (AUTH first if also gated)
        │    · Publish without it→ publish to T_free only; relay row keeps badge;
        │                           post marked "not sent to 1 relay" in outbox
        │    · Cancel            → nothing leaves the device
        │
        └─ after fan-out: every OK false still maps to a visible outcome (§5).
```

If the relay's price is only discovered *at* write time (no cached NIP-11,
`OK ... "2: payment required"`), classify_rejection → `payment` → same prompt
retroactively ("relay.example.com wanted ~X sats — pay and retry, or leave the
post off this relay"), and the fee is cached into the capability record so the
badge appears next time.

Amethyst lesson encoded: the user is told the price **before** fan-out whenever
it is knowable, and **immediately after** whenever it isn't — a paid relay can
never be the silent reason a post is missing.

### 3.4 Read-side payments

`auth-required:` on REQ → auth42 auto-round (shipped). If AUTH fails or the
relay demands admission payment (NIP-11 `fees.admission`), the relay row shows
`Paid · Sign-in needed` and reads from it are skipped with a one-time toast,
not a repeating error.

## 4. New-user onboarding model (anti-overwhelm)

### 4.1 Default matrix — freshly added relay

| Role | Fresh relay default | Visible without Advanced? |
|---|---|---|
| `read` | **on** | yes |
| `write` | **on** | yes |
| `dm` | off | yes (one checkbox, plain label "Direct messages") |
| `search` | off | no — behind **Advanced** disclosure |
| `sync` | off | no — behind **Advanced** disclosure |

`DEFAULT_ROLES` stays `["read", "write"]` — v1 data needs no migration.
NIP-65 seeding (v1) unchanged: adding a relay from a profile's 10002 sets
read/write from markers; no marker = both.

### 4.2 Disclosure rules

- Settings relay row shows: URL, connection dot, role checkboxes for
  read/write/dm, capability badges (§3.2). One "Advanced" expander per row
  reveals search + sync + NIP-11 facts (fees, limits, supported NIPs).
- Plain-language labels, house style: `read` → "Read posts from here",
  `write` → "Publish my posts here", `dm` → "Direct messages",
  `search` → "Use for search", `sync` → "Back up my lists here".
- A relay with zero roles is auto-corrected to `read`+`write` on save (matches
  `normalize_entries()` behavior — roles are never empty).
- New-user first-run: default relay set unchanged (DEFAULT_RELAYS); the user
  never sees the word "role" until they open Settings → Relays.

## 5. Error-quieting — every refusal maps to a pre-filter

Rule: an error class is *correctly quieted* when either (a) a role/gate should
have prevented the request from being sent at all, or (b) the refusal produces
exactly one visible, actionable outcome. No silent drops, no toast storms.

| Refusal (OK/CLOSED text) | classify bucket | Role/gate that should pre-filter | v2 behavior |
|---|---|---|---|
| `blocked:` | blocked | none predictable (relay policy) — but repeated blocks ⇒ suggest removing relay from `write` | one toast + badge `Blocked` on row; relay stays out of fan-out until user re-enables |
| `2: payment required` / `payment required` | payment | gate 1 (cached NIP-11 fee/payment flag) | §3.3 prompt; fee cached for badge |
| `auth-required:` / `restricted:` | auth | badge `Sign-in needed` (NIP-11 `auth_required`/`restricted_writes`) | auth42 auto-round (exists); on failure one toast + badge, reads skipped |
| `rate-limited:` | rate_limit | none predictable | keep-closed (exists); **suppress per-event toasts** — one toast per relay per 10 min |
| `blocked: <kind>` / unsupported kind | not_allowed | kind-routing: NIP-11 `limitation.no_*` flags should have kept the kind off this relay | pre-filter when advertised; on surprise, one toast + kind excluded from this relay for the session |
| `duplicate:` | duplicate | none needed | silent (event already accepted somewhere) |
| `pow:` | not_allowed | NIP-13-required relays: badge `PoW needed`, excluded from default `write` fan-out | badge + opt-in |
| timeout / no response | timeout | health tracking (sentinel `observed`) | existing backoff; no user noise until 3 consecutive failures |

## 6. Phased implementation plan (one code-cat card each)

- **P1 — `sync` role + Advanced disclosure (data + UI).** Add `sync` to
  `RELAY_ROLES`/normalization in `relay_entries.py`; route kind 30078/3/10002/
  10050/10000 publishes through `urls_for_role("sync") or urls_for_role
  ("write")` in `appdata.py`/`client.py`; Settings row: read/write/dm
  checkboxes + per-row Advanced expander (search, sync, NIP-11 facts).
  Acceptance: existing role tests pass unchanged; new tests for sync-fallback.
- **P2 — Capability badges.** Render §3.2 badges from `cached_capability()` /
  `peek_nip11()` in relay rows and composer relay picker. No network on hot
  path (sentinel rule). Acceptance: badge matrix test with fixture
  capabilities; no badge when cache empty.
- **P3 — Hold-for-consent payment gate.** Change `sentinel.write_allowed()`
  gate 1 to return a tri-state (`allow | hold_payment | deny`); composer
  consent prompt per §3.3; reuse invoice_card boundary + budget ledger;
  release held events on paid; retroactive prompt on `2:` OK. Acceptance:
  vector V3 below; no auto-pay path exists.
- **P4 — Error-quieting pass.** Implement §5 table: toast suppression windows,
  `Blocked`/`PoW needed` badges, unsupported-kind session exclusion, one
  visible outcome per `OK false` (audit test enumerating every
  `classify_rejection` bucket → UI sink).
- **P5 — NIP-51 wire lists (optional).** Publish/parse kind 10007 (search)
  and 10006 (blocked relays); seed local `search` role from 10007 and treat
  10006 as never-connect. Acceptance: round-trip vector V4.

## 7. Test vectors (deterministic)

**V1 — taxonomy/routing.** Given entries
`[{url:"wss://a", roles:["read","write"]}, {url:"wss://b", roles:["read"]},
{url:"wss://c", roles:["dm"]}, {url:"wss://d", roles:["sync"]}]`:
kind 1 publishes → `[wss://a]`; kind 30078 → `[wss://d]`; with `d` removed,
kind 30078 → `[wss://a]` (sync-fallback); kind 13 targets include `wss://c`.

**V2 — fee display.** NIP-11 fixture
`{"limitation":{"payment_required":true},"fees":{"publication":[{"amount":1000000,"kinds":[1]}]}}`
→ badge `Paid: ~1000 sats/post` for kind 1 (1 000 000 msats = 1000 sats);
for kind 30078 (no fee entry) → badge `Paid relay`.

**V3 — hold-for-consent.** Capability `payment_required=true`, fee 1000 sats,
kind 1, targets `[free_relay, paid_relay]`: fan-out sends to `free_relay`
immediately; `paid_relay` held until consent; "Publish without it" releases
fan-out with `paid_relay` absent and outbox note "not sent to 1 relay"; no
invoice is created without explicit "Pay & publish".

**V4 — NIP-51 round-trip (P5).** kind 10007 with `["relay","wss://s"]` →
local `search` role set on `wss://s`; kind 10006 entry → `wss://s` never
connects even if present in 10002.

## 8. Handoff block (machine-readable)

```json
{
  "spec_id": "relay-roles-v2",
  "domain": "nostr",
  "claim": "Five flags (read/write/dm/search/sync) cover every wire-standard and user-meaningful relay role; inbox/outbox/media/nip04 variants are client-local or dead and must be rejected, and pay-to-relay must be surfaced as a pre-write consent prompt backed by the cached NIP-11 capability, never as a silent skip.",
  "citations": [
    "NIP-01 §OK messages (2: payment required prefix)",
    "NIP-11 §limitation.payment_required, §payments_url, §fees.publication (msats)",
    "NIP-42 §AUTH, §OK/CLOSED prefixes 'auth-required:'/'restricted:', kind 22242",
    "NIP-51 §relay lists: 10006 blocked, 10007 search, 10050 DM relays, 10063 Blossom",
    "NIP-65 §kind 10002 r-tags, markers read|write only, no marker = both",
    "NIP-17 §gift-wrapped DMs (kind 13) + kind 10050 inbox list",
    "NIP-96 (deprecated → NIP-B7) + NIP-B7 kind 10063 (media = servers, not relays)"
  ],
  "code_contract": {
    "api_or_abi": "relay_entries.RELAY_ROLES += 'sync'; relay_sentinel.write_allowed(url, kind, size, created_at) -> (allow|hold_payment|deny, reason); client publish fan-out splits targets by cached_capability() before send; failure_copy.classify_rejection unchanged (buckets already cover all §5 classes)",
    "test_vectors": ["V1", "V2", "V3", "V4 (§7)"],
    "standardness_vs_consensus": "read/write/dm/search/sync all map to wire kinds or NIP-51 lists; 'sync' is gnostr-local (no wire marker) and must fall back to write; draft-era relay-store kinds 10003-10007 are repurposed by NIP-51 and must never be read as relay roles"
  },
  "open_questions": [
    "Does any relay in gnostr's DEFAULT_RELAYS actually serve fees.publication today, or is admission-only (fees.admission) the dominant paid model? If admission-only dominates, P3's prompt copy should lead with admission pricing.",
    "NIP-15 quote flow (kind 31990 invoice request) vs plain payments_url page: P3 may ship payments_url-in-browser only; confirm no relay requires NIP-15 quoting for publication fees.",
    "Should kind 10063 (Blossom) ever appear in the relay list UI as a read-only 'media servers' section, or stay fully inside My Files?"
  ]
}
```
