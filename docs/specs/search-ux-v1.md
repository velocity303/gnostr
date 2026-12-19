# GNOSTR-SEARCH-2 — Full search UX on search relays (search-ux-v1)

Author: miku (researcher)
Status: Draft — spec only, no implementation in this branch
Base: main @ 2118043 · Branch: `docs/search-ux`
Foundation: PR #161 (search-role routing: `relay_entries.py`, `relay_router.py`,
`client.search_text()`, `SearchDialog`), `docs/specs/nip51-mute-block-nip09-delete-nip50-search.md` §C,
`docs/specs/relays-and-settings-v1.md` (relay roles + NIP-11 capability probe)

Driving ask (James, 2026-12-18): "now that we have search relays, enhance the
search to proper search capability." Today's search is a flat dialog: one
kind-1 text query, 30 results, no filters, no pagination, no fallback.

---

## 0. Invariants inherited from #161 (every feature below must preserve these)

1. **Search blast containment.** A REQ carrying a `search` field is never sent
   to a non-search-role relay. Routing stays in `relay_router` search-role
   selection; no feature here widens it.
2. **NIP-11 capability gate.** A relay receives `search` REQs only when its
   NIP-11 `supported_nips` contains 50 (or the user manually marked it
   search-role with explicit consent to tolerate unknown behavior).
3. **Snapshot + timeout.** Search subscriptions are snapshot-mode (EOSE closes
   them); nothing from this spec opens a persistent live search sub.
4. **Opt-in seeds.** Seed search relays stay opt-in offers in relay settings;
   no silent relay additions.

---

## 1. Live relay panel — probe evidence (2026-12-18, aihub)

Probes run against the live panel with raw REQ frames (script:
`probe_search.py`, results: `probe_results.jsonl` in the task workspace).
This is *observed behavior of current software versions*, not protocol
guarantee — re-probe before treating any row as fixed.

| Relay | Software (NIP-11) | max_limit / default | Ordering observed | `offset` | Garbage query `!!!@@@###` | `nsfw:false` ext | kind-0 search | `search`+`#e` |
|---|---|---|---|---|---|---|---|---|
| `wss://search.nos.today` | searchnos | 1000 / 100 | created_at desc (recency) | **CLOSED `error: … unknown filter field 'offset'`** | 0 events (clean) | 0 events (treated literally) | ✅ matches name/about | 0 events |
| `wss://relay.ditto.pub` | ditto-relay (soapbox) | 1000 / 100 | relevance (non-monotonic created_at) | silently ignored | 5 events — **spam content** | ignored (phrase matched) | ✅ matches name | 0 events |
| `wss://filter.nostr.wine` | nostr.wine filter | 2000 / — | n/a | n/a | n/a | n/a | n/a | n/a |

Panel corrections to the card premise:

* **`nostr.search` does not exist** (NXDOMAIN on probe date). Remove it from
  any hint text; the card's third seed is fictional.
* `relay.nostr.band` and `nostrsearch.com` did not answer NIP-11 on probe
  date — do not seed them.
* `filter.nostr.wine` supports NIP-50 but `auth_required: true` +
  `payment_required: true` → not a default seed; acceptable as a user-added
  paid relay once NIP-42 AUTH exists in the search path (out of scope here).
* **Live default seed panel = `search.nos.today` + `relay.ditto.pub`** —
  matches the hint text already shipped in `SearchDialog`.

Consequences that shape this spec:

* **C1 — offset is forbidden.** One live relay hard-errors on `offset`
  (CLOSED), the other silently ignores it. NIP-01 defines no `offset` field.
  Pagination must be built from `limit`/`until` only (§4).
* **C2 — ordering is relay-defined.** searchnos returns recency-ordered,
  ditto returns relevance-ordered (with spam on top for `bitcoin`:
  `#Bitcoin #Bitcoin …` spam events). Client must never assume ordering and
  must re-sort/merge client-side.
* **C3 — relays do not validate query sanity.** ditto answers garbage queries
  with spam events. NIP-50 explicitly allows client-side verification
  ("Clients MAY verify that events returned by a relay match the specified
  query … and MAY stop querying relays that have low precision") — we MUST
  do it (§5.2).
* **C4 — do not send NIP-50 `key:value` extensions.** searchnos treats
  `nsfw:false` as a literal token and returns 0 results. Until a relay is
  probed to support them, the client sends plain queries only.
* **C5 — `search` + tag filters (`#e`/`#a`) returns nothing on both relays.**
  Referenced-event search is a *separate structured mode* without the
  `search` field (§2.4).

---

## 2. Query capabilities

### 2.1 Classifier: name resolution before text search

The query box accepts identifiers as well as text. Classification order
(first match wins), all detection client-side:

| # | Pattern | Meaning | REQ filter sent (no `search` field) |
|---|---|---|---|
| 1 | `npub1…` / `nprofile1…` (valid bech32, checksum OK) | person | `{"kinds":[0],"authors":[<hex>],"limit":1}` + follow-up `{"kinds":[1],"authors":[<hex>],"limit":20,"until":…}` |
| 2 | 64-hex | event id **or** pubkey (try both) | `{"ids":[<hex>],"limit":1}` then, if empty, `{"kinds":[0],"authors":[<hex>],"limit":1}` |
| 3 | `note1…` (valid) | note id | `{"ids":[<hex>],"limit":1}` |
| 4 | `naddr1…` (valid) | addressable event | `{"kinds":[k],"#d":[d],"authors":[pk],"limit":1}` (NIP-19 t/kind decoded) |
| 5 | anything else | text search | `{"search":<q>, …}` per §2.3 |

Rules:
* An invalid bech32 string (bad checksum/charset) falls through to text
  search — never error the user out of search because of a typo.
* Identifier modes query **all connected read relays**, not only search-role
  relays (point lookups are cheap and NIP-01-standard; invariant 1 only
  restricts `search`-carrying REQs).
* Results render in the same results page (§3), single-result case renders
  the profile card or note card directly.

### 2.2 Text-search filter chips → REQ payload

Chips map to standard NIP-01 fields combined with `search` in **one filter
object, one REQ per relay**. Probed working on both live relays: `kinds`,
`authors`, `since`/`until`, `limit`.

| Chip state | REQ filter (second frame element) |
|---|---|
| Notes (default) | `{"kinds":[1],"search":q,"limit":L}` |
| People | `{"kinds":[0],"search":q,"limit":L}` |
| Articles | `{"kinds":[30023],"search":q,"limit":L}` |
| All | `{"search":q,"limit":L}` (no kinds — probed OK both relays) |
| + Since 24h / 7d / 30d | add `"since": now−N` |
| + author @handle chip | add `"authors":[<hex>]` |

Example full frame (Notes + since 7d, page 1):

```json
["REQ","gsearch:887869cc:p1",{"kinds":[1],"search":"bitcoin node","since":1796505200,"limit":50}]
```

`sub_id` scheme: `gsearch:<8-hex sha256(query|chips)>:p<page>` — deterministic,
lets the client drop late frames from superseded queries without touching
`relay_router` internals.

### 2.3 Multi-relay fan-out

Per NIP-50 ("Clients SHOULD query several relays"): fan the identical REQ to
every enabled search-role relay (today: the two seeds). Merge client-side by
event id (already done in `search_text`), then apply §5 quality pipeline.

### 2.4 Referenced-event mode (structured, no `search`)

"Replies to / posts about event X" is a separate mode entered from an event's
context menu ("Search replies"), not from the query box (C5):

```json
["REQ","gsearch:repl:<id8>:p1",{"kinds":[1],"#e":[<event_id>],"limit":50,"until":<cursor>}]
```

Sent to search-role relays **and** the author's read relays; no `search`
field, so invariant 1 does not apply and any relay may serve it.

---

## 3. Search UI

### 3.1 Wireframe (full page; replaces the flat dialog)

`Ctrl+F` / search button pushes an `AdwNavigationPage` (stack, not modal —
results must be browsable while a new query is typed):

```
┌──────────────────────────────────────────────┐
│ ←  [ bitcoin node____________ ]  ⌫           │  query box (debounced)
│ (All)(People)(Notes)(Articles)  (Any time▾)  │  kind chips + since chip
├──────────────────────────────────────────────┤
│ ⚠ 1 of 2 search relays responded · showing  │  status line (only when
│    partial results                           │  degraded; §6)
│ ── People ───────────────────────────────    │  section per kind group
│  🖼 alice · @alice:alice.nostr.social        │  (only groups with hits)
│     "Runs a bitcoin node in Berlin…"         │  matched terms bolded
│ ── Notes ────────────────────────────────    │
│  🖼 bob · 2h ago                             │
│     "just synced my **bitcoin node**…"       │
│  🖼 carol · 5d ago                           │
│     "bitcoin **node** relay tips…"           │
│ ── Articles ─────────────────────────────    │
│  📄 "Running a bitcoin node" · 30023        │
│                                              │
│            (auto-loads more on scroll)       │
└──────────────────────────────────────────────┘
```

* Chips are single-select for kind (All/People/Notes/Articles), single-select
  for since (Any/24h/7d/30d). Chip state is part of the query hash → chip
  change = new query (cancel in-flight, §7).
* Groups render in fixed order People → Notes → Articles → Other; empty
  groups are hidden.
* Each row: avatar, display_name (fallback name, then npub prefix),
  relative time, content preview with **highlight** (§3.3). Row tap opens
  the existing note/profile view.

### 3.2 Profile enrichment

After merge, collect distinct result authors missing from `db` profiles →
one batched REQ `{"kinds":[0],"authors":[…≤50…]}` to read relays → rows
render immediately with placeholder avatar and update in place on arrival
(same live-merge posture as the feed).

### 3.3 Highlight

* Tokenize query: lowercase, split on whitespace/punctuation, drop tokens
  < 3 chars and a fixed stopword list (`the,and,with,for,how,what…`).
* Render content as plain text (existing markdown strip), wrap case-insensitive
  whole-word token matches in Pango `<b>` markup (escape markup first).
* Cap: first 3 matches per row; preview window centered on first match.

### 3.4 Per-relay cursor state

Client keeps one record per relay per query:

```python
SearchCursor = {
  "relay": str, "query_hash": str, "page": int,
  "seen_ids": set[str],          # cross-page dedupe, per relay
  "until": int | None,           # recency-mode cursor (§4.2)
  "done": bool,                  # EOSE reached with 0 new events
  "precision": float | None,     # §5.2, None until ≥1 page validated
}
```

State is dropped wholesale when the query/chips change (superseded sub_ids
are CLOSEd, §7).

---

## 4. Pagination contract

**No `offset`, ever (C1).** Two modes, both client-side merge over
per-relay pages:

### 4.1 Relevance mode (default; matches NIP-50 "sorted by quality")

Relevance ranking has no protocol-defined cursor, so pages are **widening
supersets**:

* Page n REQ per relay: `limit = min(50 · 2ⁿ, relay_max_limit, 250)`.
* Client keeps `seen_ids`; only unseen events append to the visible list.
* Stop condition per relay: page returned 0 *new* events, or EOSE with
  `n < limit`.
* Honest caveat (document in code): between two REQs a relay's ranking may
  shift, so superset ⊇ is not guaranteed; `seen_ids` dedupe makes the UI
  correct regardless. This is the best portable approximation of relevance
  pagination that exists today — say so in the code comment so nobody
  "fixes" it with offset later.

### 4.2 Recency mode (sort toggle "Newest")

Time-cursor pagination, portable and exact:

* Page 1: `{"kinds":…,"search":q,"limit":50}`.
* Page n+1: add `"until": min(created_at of all events seen from that relay) − 1`.
  The `− 1` matters: probes showed `until == last_created_at` is **inclusive**
  (page overlap = 1 on both relays).
* Ordering assumption: recency mode is only offered after the client has
  re-sorted merged results by `created_at` client-side (C2 — never trust
  relay order).
* Stop: EOSE with `n < limit`, or `until` older than 90 days.

Infinite scroll trigger: results list scrolled within 2 rows of bottom →
next page for every not-`done` relay, one REQ per relay, same sub_id scheme.

---

## 5. Result quality pipeline

Applied after cross-relay dedupe by event id (already in `search_text`),
before render. Order fixed:

### 5.1 Mute filter (hard drop)
Drop events whose pubkey ∈ `db.get_mute_state()` ∪ friend-bridge sets
(`db.get_friend_mute_lists()`). Reuses mute-ux-v1 state; no new storage.

### 5.2 Match verification (hard drop) + precision scoring
* Keep an event only if ≥1 query token (≥3 chars, §3.3 tokenizer) occurs
  case-insensitively in `content` (or, for kind 0, in name/display_name/about).
* Per relay rolling precision = kept/received over last 2 pages. Precision
  < 0.2 after ≥ 20 events → mark relay *low-precision* for the session:
  results still shown but flagged in the status line ("ditto.pub returned
  many non-matching results"). This is the C3 defense and the NIP-50
  low-precision hook.

### 5.3 Trust demotion (soft)
Authors with a `trust_ranks` row below the existing spam threshold are not
dropped but sorted below verified/neutral authors within their group.
Single-signal drops are forbidden — demote, never hide, on trust alone.

### 5.4 Enrichment + highlight
§3.2 then §3.3.

---

## 6. Fallback matrix

| Condition | Behavior | Message (status line) |
|---|---|---|
| No search-role relay enabled | Do not send search REQs; offer opt-in seeds (search.nos.today / relay.ditto.pub) with one-tap add | "Search needs a search relay — add one?" + CTA |
| Search relay lacks NIP-50 per NIP-11 | Never REQ'd (invariant 2); no user-visible error | — |
| All search relays timeout/error | **Local DB search** (§6.1) | "Showing results from your library only — not the network." |
| Some relays responded | Show merged results | "1 of 2 search relays responded · partial results" |
| Relay low-precision (§5.2) | Show, flagged | "ditto.pub returned many non-matching results" |
| Zero results everywhere (incl. local) | Empty state | "No matches for “q”. Try fewer words, All, or a longer time range." |

### 6.1 Local DB search (new `db.search_local(tokens, kinds, since, limit=100)`)

`events` table has no FTS index; v1 uses bounded LIKE, no schema change:

```sql
SELECT id FROM events
 WHERE kind IN (:kinds) AND created_at >= :since
   AND content LIKE :tok1 ESCAPE '\' AND content LIKE :tok2 ESCAPE '\' …
 ORDER BY created_at DESC LIMIT 100;
```

* ≤ 4 tokens, each `LIKE '%<tok>%'` (AND), `%`/`_`/`\` escaped; tokens < 3
  chars dropped; all-tokens-dropped → also try `profiles.name LIKE`.
* Rows render through the same pipeline minus §5.2 (local content is
  already the user's own corpus) and are tagged `local` so the status line
  can label them.
* FTS5 virtual table is explicitly deferred (YAGNI until local corpus > ~50k
  events; revisit with a migration card then).

---

## 7. Performance & cancellation

* **Debounce** text entry 300 ms (per keystroke); chips fire immediately.
* **Cancel**: on new query, `CLOSE` every in-flight `gsearch:*` sub_id and
  discard frames carrying a superseded query_hash (sub_id scheme makes this
  a prefix check in the EVENT handler).
* **Per-relay budget**: 6 s to first EVENT, 10 s to EOSE (replaces today's
  single global 10 s). A relay that misses budget mid-page keeps its
  delivered events (partial page) and is marked slow in the status line.
* **Limit cap**: `limit = min(client_limit, NIP-11 max_limit)`; client page
  base 50, hard ceiling 250 (both live relays advertise 1000 — no reason to
  ask for more).
* **One REQ per relay per page**, single filter object (probed posture;
  multi-filter REQs add merge ambiguity for zero benefit here).
* No search REQ ever touches a non-search relay (invariant 1) — keep the
  existing `relay_router` selection call as the single funnel.

---

## 8. Phased plan (code-cat cards)

**P1 — classifier + quality core (dialog stays flat).**
Query classifier (§2.1) incl. bech32 decode + fallthrough; match
verification + precision scoring (§5.2); mute drop (§5.1); highlight
(§3.3); profile enrichment (§3.2). Acceptance: vectors §9.1–§9.4 pass;
garbage query against ditto shows 0 unverified rows.

**P2 — search page + chips + pagination.**
AdwNavigationPage search page (§3.1), chips (§2.2), relevance widening +
recency cursor pagination (§4), per-relay cursor state (§3.4), debounce +
cancel + per-relay budgets (§7). Acceptance: vectors §9.5–§9.6; scrolling
issues ≤ 1 REQ per relay per page; CLOSE observed on superseded sub_ids.

**P3 — fallbacks + trust + referenced-event mode.**
Local DB fallback (§6.1), full fallback matrix UI (§6), trust demotion
(§5.3), referenced-event structured mode (§2.4). Acceptance: matrix rows
reproducible by killing relay connections; local search returns only
library events with correct label.

Out of scope (all phases): paid/auth search relays, NIP-50 key:value
extensions (C4), FTS5, search-result caching beyond session, relay
low-precision persistence across restarts.

---

## 9. Deterministic test vectors

§9.1 Classifier (bech32 reference-validated, `bech32` PyPI):
```
input: npub180czyrqafk9ccls0tfxeutmv3gdn6hnlng9jcntw3u9pktpafe0sxayqca
  → kind=person, hex=3bf0220c1d4d8b8c7e0f5a4d9e2f6c8a1b3d5e7f9a0b2c4d6e8f0a1b2c3d4e5f
input: note180czyrqafk9ccls0tfxeutmv3gdn6hnlng9jcntw3u9pktpafe0shh8ap4
  → kind=note-id, same hex
input: npub180czyrqafk9ccls0tfxeutmv3gdn6hnlng9jcntw3u9pktpafe0sxayqcb  (checksum broken)
  → fall through to TEXT SEARCH with the raw string
input: 3bf0220c1d4d8b8c7e0f5a4d9e2f6c8a1b3d5e7f9a0b2c4d6e8f0a1b2c3d4e5f
  → try {"ids":[hex]} first, then {"kinds":[0],"authors":[hex]}
```

§9.2 REQ payload (Notes + 7d + query "bitcoin node", now=1797110000):
```json
["REQ","gsearch:887869cc:p1",{"kinds":[1],"search":"bitcoin node","since":1796505200,"limit":50}]
```
(`since = now − 7·86400`; sub_id hash = first 8 hex of
`sha256("bitcoin node|notes|7d")` = `887869cc` — pin the exact hash input
string in code and assert this vector.)

§9.3 Match verification: query `bitcoin node`, tokens `[bitcoin, node]`.
```
content "#Bitcoin #Bitcoin #Bitcoin" → keep (bitcoin matches)
content "4KOBHOIxx3xWCfyjV4OY…"      → drop (no token)
relay precision after 20 received / 3 kept = 0.15 < 0.2 → low-precision flag
```

§9.4 Highlight: query `node`, content `a bitcoin Node today` →
`a bitcoin <b>Node</b> today` (case-insensitive, markup-escaped first).

§9.5 Recency cursor: page1 min created_at = 1797654349 → page2 filter
carries `"until":1797654348` (probe showed `until=1797654349` re-returns
the boundary event).

§9.6 Offset prohibition (regression tripwire, searchnos behavior):
```
REQ with {"search":"x","offset":5} → CLOSED "error: … unknown filter field 'offset'"
assert client never emits a filter containing "offset"
```

---

## 10. Handoff block (code-cat contract)

```json
{
  "spec_id": "search-ux-v1",
  "domain": "nostr",
  "claim": "Full search UX is buildable on the two live NIP-50 seeds (search.nos.today, relay.ditto.pub) using only NIP-01 fields — offset must never be sent, pagination is widening-limit (relevance) or until-minus-one cursor (recency), and client-side match verification is mandatory because ditto.pub answers garbage queries with spam.",
  "citations": ["NIP-50 §search filter field", "NIP-50 §Extensions", "NIP-01 §REQ filters", "NIP-19 §bech32", "NIP-11 §limitation", "probe_results.jsonl 2026-12-18"],
  "code_contract": {
    "api_or_abi": "client.search_text(query, kinds=None, since=None, until=None, limit=50, page=1) -> per-relay cursors; db.search_local(tokens, kinds, since, limit=100); SearchCursor dict per §3.4; sub_id = 'gsearch:'+sha256(query|chips)[:8]+':p'+page",
    "test_vectors": ["§9.1 bech32 classifier vectors", "§9.2 exact REQ frame", "§9.5 until = min(created_at)-1", "§9.6 offset CLOSED assertion"],
    "standardness_vs_consensus": "NIP-50 mandates nothing about pagination; offset is non-standard AND actively harmful (searchnos CLOSED-errors, ditto ignores). Relevance ordering is relay-discretion: searchnos=recency, ditto=relevance (observed, re-probe before hard-coding). key:value extensions unsupported on both live seeds."
  },
  "open_questions": [
    "searchnos p2 (search+authors) delivered 3 events but no EOSE within 10 s once — is that load or a slow path? If reproducible, P2 card may need a per-relay budget override for authors-combined queries.",
    "ditto relevance stability across widening-limit pages: superset assumption (§4.1) untested at limit>100; P2 spike should measure page1 ⊆ page2 overlap before shipping infinite scroll.",
    "Does searchnos index kind-0 `about` only or also name? P3 People-chip UX copy depends on match surface; re-probe with name-only vs about-only fixtures."
  ]
}
```
