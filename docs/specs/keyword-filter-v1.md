# keyword-filter-v1 — word mutes, shareable presets, first-run wizard

Status: SPEC ONLY (card t_bfeb2bf0). No product code in this branch.
Author: miku (researcher). Date: 2026-12-28.
Supersedes nothing; extends: `nip51-mute-block-nip09-delete-nip50-search.md`
(own-list guard), Community Shield P1 (10026→30029 overlay, already shipped),
`spam-rungs-v1` (textnorm second pass), `mute-ux-v1` (published-shape lock).
Operator addendum (2026-12-28, mid-run): first-run wizard is a PRODUCT
REQUIREMENT — see §6.

```json
{
  "spec_id": "keyword-filter-v1",
  "domain": "nostr",
  "claim": "Word mutes and shareable curated filter lists need NO new event kinds: NIP-51 kind 10000 'word' tags (own list), kind 30029 mute sets + kind 10026 subscribed mute sets (sharing) are already standard and already implemented in gnostr's Community Shield P1; the remaining work is a prewarm word cache (measured 9.2x at 1500 words on FuriPhone), preset curation + first-run wizard, and a reveal affordance for word hits.",
  "citations": [
    "NIP-51 §Mute lists (kind 10000, 'word' tag = lowercase string)",
    "NIP-51 §Shareable mute lists (kind 30029, d-tagged, 'word' tags)",
    "NIP-51 §Subscribed mute lists (kind 10026, 'a' tags -> 30029)",
    "NIP-51 §Encryption (private items NIP-44 self-encrypted in content)",
    "src/gnostr/nip51.py mute_state_match / mute_set_match / ShieldMatch (origin/main)",
    "src/gnostr/textnorm.py normalize_text (NFKC -> NFD+strip Mn -> casefold -> confusables -> whitespace; idempotent)",
    "src/gnostr/client.py _attach_mute_verdicts / _mute_recheck_tick(limit=200)",
    "src/gnostr/main.py shield_feed_filter + mute_sql hard-exclusion",
    "gschema keys: feed-hide-muted(true), feed-hide-machine(true), community-shield(false)"
  ],
  "code_contract": {
    "api_or_abi": {
      "nip51.word_snapshot(words: list[str]) -> WordSnapshot": "NEW pure fn: prewarm cache. Returns (words_sorted, [(word, normalize_text(word)) ...]) keyed by mute_ver; callers must rebuild on version bump only.",
      "nip51.mute_state_match(state, ev) -> (tag_type, value) | None": "UNCHANGED semantics (locked substring + normalized second pass); implementation MAY consume WordSnapshot's pre-normalized pairs — output must be byte-identical to the per-event normalize_text(word) loop.",
      "db.get_subscribed_mute_sets() -> records": "UNCHANGED; preset opt-in writes records with coord '<pk>:30029:<d>', enabled=1, source='preset'.",
      "data/wordlists/presets.json": "NEW in-tree manifest: [{slug, title, plain_language_desc, curator_pubkey_hex, d, words_file, words_sha256, relays?}]. words_file JSON = sorted lowercase string array.",
      "onboarding page id 'mute'": "NEW Adw.ViewStack page in ui/onboarding.py CreateAccountWindow, inserted as the LAST page before the window closes; per-preset Adw.SwitchRow, all default OFF; Skip leaves every store untouched.",
      "gschema mute-wizard-seen (b, default false)": "NEW; set true when the mute page is passed OR skipped.",
      "feed chip reveal query": "kind-1 window query with mute_sql relaxed for rows whose mute_reason LIKE '%:word' (own and set origins); p/e/t hits stay hard-excluded."
    },
    "test_vectors": [
      "V1 tashkeel: content 'هذا منشور يحتوي على كلمة مُثابر مع التشكيل', word 'مثابر' -> HIT via normalized pass. Measured on FuriPhone FLX1 (Python 3.14.7), 2026-12-28.",
      "V2 definite article: content 'المثابر على العمل مفتاح النجاح', word 'مثابر' -> HIT via substring pass (ال prefix is contained).",
      "V3 prefix chain: content 'وبالمثابر تصل إلى الهدف', word 'مثابر' -> HIT via substring pass (و+ب+ال attached).",
      "V4 hamza-prefixed: content 'منشور عن الاحتيال المالي', word 'احتيال' -> HIT via substring pass.",
      "V5 documented false positive: content 'class pass assessment for ass hell', word 'ass' -> HIT (substring, ACCEPTED; mitigated by preset curation policy §3.4 + UI warning §9.2).",
      "V6 prewarm equivalence: for the 200-event bench corpus, mute_state_match word rung with WordSnapshot returns identical (hit/no-hit AND same first word) as the shipped per-event normalize_text loop, for word lists of 100/500/1500.",
      "V7 presets.json integrity: sha256(words_file bytes) equals words_sha256; words array sorted, lowercase, unique.",
      "V8 preset 30029 skeleton: {\"kind\":30029,\"tags\":[[\"d\",\"sexual-content-v1\"],[\"title\",\"Sexual content\"],[\"word\",\"<each word>\"]],\"content\":\"\"} — one event per preset, published by curator_pubkey; replaceable, LWW via merge_mute_set_record."
    ],
    "standardness_vs_consensus": "10000 word tags, 30029, 10026 are canonical NIP-51 (normative). Preset publication as 30029 by a curator key is standard usage. Local-first subscription (not publishing 10026) is a gnostr privacy choice, not a protocol deviation — 10026 remains publishable later without schema change. Word-boundary matching was REJECTED (measured, §5) — substring is both the locked house decision and the Arabic-correct default."
  },
  "open_questions": [
    "Curator key ceremony for preset publication (which key signs the official sexual-content/slurs 30029 events, where stored, rotation policy) — needs a decision from James before ops publishes.",
    "NIP-44 self-encryption of own word tags (private-words toggle): NIP-51 allows encrypted list content, but interop with other clients that don't self-decrypt is unverified — deferred to v2, needs a relay/client matrix probe.",
    "Whether word filtering should extend to kind 30023 longform bodies and NIP-17 DM plaintext — deferred out of v1 scope; no protocol blocker, purely scope control."
  ]
}
```

## 1. Problem and scope

James' ask: keyword-based content filters — mute specific words, shareable as
list objects; pre-made sexual-content and slur lists that a user can opt into.
The card asked whether a new standard is needed. It is not: NIP-51 already
standardizes every object required, and gnostr already ships the read side
(Community Shield P1: 10026 → 30029 overlay with provenance). What was missing
is the product layer: curated presets, a first-run wizard, a reveal
affordance, and a measured performance budget.

In scope: kind-1 feed content. Out of scope v1: longform (30023) bodies,
DMs, relay-side filtering.

## 2. Protocol layer — no new kinds

| Object | Kind | Role | Status in gnostr |
|---|---|---|---|
| Own mute list | 10000 (replaceable) | user's own `word` tags (lowercase) | shipped (`nip51.mute_list_build`, cap-guarded, canonical order p>word>t>e) |
| Shareable mute set | 30029 (addressable, `d`) | curator publishes word/p/t/e tags; `title`/`description` tags for display | shipped (`parse_shareable_mute_set`, LWW via `merge_mute_set_record`) |
| Subscribed mute sets | 10026 (replaceable) | user's list of `a` tags pointing at 30029 sets | shipped read side (`get_subscribed_mute_sets`, chunked REQ `resolve_sets_req`) |
| Preset bootstrap | in-tree JSON | offline-first words for wizard presets | NEW (§6) |

The card's "subscribe-to-curator's 10000" option is NOT chosen: reading a
stranger's personal mute list is a non-standard read and conflates personal
privacy with publication. 30029 exists precisely for published sets. (The
shipped Mute Carrier Bridge P3 already covers the friend-10000 case with
`origin='friend'` provenance; unchanged.)

## 3. Matching semantics (locked, with Arabic adjudication)

### 3.1 Engine = shipped two-pass substring — unchanged

Pass 1 (hot): `word in content.lower()` for each word, first hit wins, guard
order p > e(root) > t > word. Pass 2 (additive, only on miss):
`normalize_text(word) in normalize_text(content)` — NFKC → NFD+strip
combining marks → casefold → confusables-lite → whitespace collapse
(`textnorm.py`, idempotent, pinned by `tests/fixtures/nipw2026_1210_spam_rungs_vectors.json`).

Substring (not word-boundary) stays locked for two independent reasons:
1. **House decision** (t_db7541ea, in-code comment): token matching silently
   misses punctuation-attached spam ("buy!!! now"); own-list and subscribed-set
   behavior must never drift.
2. **Arabic morphology** (this spec): Arabic function letters attach as
   prefixes — و ف ب ك ل and the definite article ال, freely chained
   (وبالمـ، فالـ، كالـ). A word-boundary matcher on the bare stem misses
   وبالمثابر unless a prefix-stripper is built; substring catches the whole
   prefix chain for free (V2/V3/V4). Arabic substring hits share a root with
   the muted word (خبيث → خبيثة، خباث) — for a content-policy filter,
   catching derived forms is a feature, not a false positive.

### 3.2 Diacritics (tashkeel)

Already solved by pass 2: tashkeel marks (U+064B–U+0652, U+0670) are Mn
category and are stripped by the NFD+strip-Mn stage. The FuriPhone leaker
case — content "مُثابر" vs mute word "مثابر" — is V1, measured HIT on
device. No new code.

### 3.3 Alef/hamza and yaa folding — proposed v1.1, NOT v1

Text often writes أ/إ/آ/ٱ where a mute word uses bare ا (and ى vs ي).
`normalize_text` does not fold these, so "أستغلال" evades mute word
"استغلال". Fixing this means adding a stage to `normalize_text`, which is
pinned by the spam-rungs vectors and shared with the spam rungs — a global
re-pin. Decision: v1.1 proposal, additive stage after NFD-strip
(أ إ آ ٱ→ا, ى→ي; ta-marbuta ة→ه deliberately EXCLUDED — too lossy),
re-pinned vectors, idempotency proof required. Not shipped in v1.

### 3.4 Latin false positives — policy, not semantics

Substring means "ass" ⊂ "class" (V5). Accepted trade-off; mitigations:
- **Preset curation policy**: published preset words MUST be ≥5 characters
  or appear with word-boundary anchors impossible to satisfy accidentally;
  curators run the FP probe (§10) against a wordlist before publishing.
- **UI warning** (§9.2): adding a manual word ≤4 chars (Latin script) shows
  an inline warning ("this may hide unrelated posts, e.g. 'ass' hides
  'class'"). Semantics unchanged — warning only.

## 4. Engine placement — ingestion stamp (existing), plus prewarm cache

Placement is already decided by the shipped architecture and stays:
- **Ingestion stamp**: `client._attach_mute_verdicts` runs on the verify
  worker (off main thread), stamps `_mute_flag/_mute_reason/_mute_ver`
  next to the `machine_note` stamp. `_mute_reason` is `"<origin>:<tag_type>"`
  (e.g. `own:word`, `set:word`) — provenance already exists via `ShieldMatch`.
- **Version invalidation**: any list edit / overlay change calls
  `bump_mute_version`; `request_mute_recheck` re-stamps stored rows in
  bounded ticks of 200 with sleeps between (FLX3 A). First chunk covers the
  newest rows and rebinds the visible feed.
- **Feed render**: pure SQL (`mute_sql` hard-exclusion on `mute_flag`), so
  render cost of the word filter is **0 ms** — the filter never runs at
  render time.

**Required optimization (the one code change to the engine):**
`mute_state_match` currently calls `normalize_text(word)` for every word on
every event. Measured on FuriPhone (§5): at 1500 words the shipped loop
costs 10.17 ms/event; pre-normalizing words once per snapshot (WordSnapshot,
keyed by `mute_ver`) costs 1.105 ms/event — **9.2×**. Output must be
byte-identical (V6).

**Rejected alternatives (measured, §5):**
- Regex alternation (any boundary mode): 3.7–20.7 ms/event — strictly worse
  than the substring scan at every size.
- Pure-Python Aho-Corasick: 0.064 ms/event flat (160× better at 1500 words),
  but 53 ms automaton build per snapshot, ~60 lines of new pure-Python to
  maintain, and first-hit semantics change from list-order to text-position
  order (changes which word `ShieldMatch` reports). NOT adopted at v1 word
  budgets (≤2000 words ⇒ ≤1.5 ms/event prewarm). Re-evaluate if presets ever
  exceed ~2000 active words; the bench script in §10 is the tripwire.

## 5. Performance budget — measured on FuriPhone FLX1

Device: FuriPhone FLX1 (`furios@192.168.5.167`), MT6877V (Dimensity 900),
Python 3.14.7, 1 visible core. Corpus: 200 synthetic kind-1 events, avg
173 chars, mixed English/Arabic incl. tashkeel; word lists 100/500/1500
(Latin + Arabic). 3 reps, per-event ms. Host (aihub x86) in parentheses.

| words | shipped loop | prewarm (spec) | regex alt | regex word-boundary | Aho-Corasick py |
|---|---|---|---|---|---|
| 100 | 0.155 (0.029) | 0.105 (0.019) | 0.253 (0.045) | 1.419 (0.298) | 0.064 (0.011) |
| 500 | 0.569 (0.099) | 0.411 (0.074) | 1.131 (0.212) | 6.918 (1.462) | 0.064 (0.011) |
| 1500 | 10.17 (1.96) | 1.105 (0.201) | 3.681 (0.619) | 20.715 (4.085) | 0.064 (0.011) |

`normalize_text` alone: 0.016 ms/event phone (0.003 host). Phone/host ratio
≈ 5–6×. Raw JSON: `kwbench.py` + `phone_bench.json`/`host_bench.json`
(attached to card t_bfeb2bf0; bench script lands in `tests/perf/` per §10).

**Budget (normative):**
- B1 ingestion word scan ≤ **1.5 ms/event** at ≤1500 active words (measured
  1.105 prewarm; shipped loop violates this at 1500 — hence §4 requirement).
- B2 feed render delta = **0 ms** (SQL-only filtering; enforced by design).
- B3 recheck tick (200 rows) ≤ **400 ms** off-thread (measured ≈ 200×0.41 ≈
  82 ms at 500 words; 220 ms at 1500).
- B4 active-word budget: own ∪ enabled sets ≤ **2000 words**; sets that
  would exceed it are refused at enable time with a UI notice (mirrors the
  existing overlay total-cap guard).
- B5 CI perf guard: bench at 500 words on x86 runner, fail if
  prewarm > 0.3 ms/event (host measured 0.074; ~4× margin).

## 6. Presets + first-run wizard (operator product requirement)

Rationale (James, verbatim intent): an app geared for new users must not let
them hit shocking content that an up-front preference question could have
prevented. **Defaults stay OFF; the wizard surfaces the choice.**

### 6.1 Preset inventory (v1)

Two in-tree presets, `data/wordlists/` (superseded by curator-key-ops-v1 §7:
word files are now generated at build time and no longer live in the tree;
example words that were listed here were scrubbed with them):
- `sexual-content-v1.json` — explicit sexual terms incl. Arabic;
  plain-language description: "Blocks posts with explicit
  sexual words. Teen-safety list; does not block nudity-free romance."
- `slurs-v1.json` — ethnic/homophobic/trans slurs, EN + AR; description:
  "Blocks hate slurs. Written words only — it cannot catch every insult."

Each preset is ALSO published as a kind-30029 event (V8 skeleton) by the
curator key (§open_questions), so subscribers get updates via the normal
30029 LWW path. The in-tree JSON is bootstrap only: wizard opt-in activates
from the bundled words immediately (offline), and a live 30029 with newer
`created_at` transparently supersedes via `merge_mute_set_record`.

### 6.2 Wizard step

New page id `mute` in `ui/onboarding.py CreateAccountWindow` (Adw.ViewStack),
placed as the LAST page (after account creation/backup steps), before the
window hands off to the app:
1. Title "Content filters" + one-line plain-language intro ("You can change
   these anytime in Settings → Content filters").
2. One `Adw.SwitchRow` per preset, **default OFF**, with its plain-language
   description and word count.
3. Primary button "Start with selected filters"; secondary "Skip".
4. **Skip = everything stays off** — no store is touched except
   `mute-wizard-seen=true`. Byte-for-byte pre-feature behavior.
5. On enable: for each selected preset write a subscribed-set record
   (coord `curator:30029:d`, enabled=1, source='preset', words from the
   bundled file) and set `community-shield=true` (the existing overlay gate).

### 6.3 Storage & privacy of the wizard choice

- Subscription state lives in the existing local subscribed-mute-set store
  (`db.get_subscribed_mute_sets`) — **local-first**: gnostr does NOT publish
  kind 10026 by default. Subscribing to the sexual-content list is itself
  sensitive; publishing it outs the subscriber. A later opt-in "sync my
  filter subscriptions across devices" may publish 10026 (NIP-51 standard
  path) — same records, no schema change.
- `mute-wizard-seen` (gschema, bool) gates re-display; never published.
- Own word list (10000) stays plaintext as shipped (published-shape lock
  from mute-ux-v1). Private-words via NIP-44 self-encryption is a v2 option
  (open question).

## 7. Interaction with the machine filter (FEED-FILTER axis)

Two independent axes, both stamped at ingestion, both SQL predicates:
- `machine_note` (feed_classify.py): protocol chatter published as notes.
  Default ON, no consent needed, own posts exempt. Unchanged.
- word filter (this spec): consent-based content policy. Default OFF until
  the user opts in (wizard or settings). Own posts exempt (same rule as
  mute-ux-v1).

Order in `shield_feed_filter`: machine first (existing), then mute/word —
irrelevant to outcomes (both are hide predicates), relevant only to
`_mute_reason` provenance display. `feed-hide-machine=false` (show the
firehose) does NOT disable word filters: consent-based protection must not
be silently disabled by a machine-chatter debug toggle. `feed-hide-muted`
remains the master switch for all mute predicates incl. words (its shipped
summary already says "authors and words").

## 8. Reveal affordance (word hits are collapsible, not silent)

Word substring hits have a higher false-positive rate than pubkey mutes, so
a word-hidden window must never be silently empty:
- Feed header chip when the current window's hidden rows include word hits:
  "N posts hidden by your word filters" → tap toggles session reveal (query
  relaxes `mute_sql` only for `mute_reason LIKE '%:word'`; p/e/t hits stay
  hard-excluded). Revealed posts render a thin "filtered" marker with the
  matching set title (`ShieldMatch.set_title` already carries it).
- No per-post "why?" dialog in v1 — the chip names the count; the settings
  page names the sets. (Cheap provenance: `_mute_reason` already stores
  origin:tag_type.)
- **Amendment (FILTER-ICON, 2026-12-29):** the feed header chip crowded the
  mobile status bar. The affordance is now a toggle ICON in the sidebar
  footer network status area (`Sidebar.filter_button`, next to the
  connection glyph): eye-with-slash while mute is active, plain eye while
  reveal is on, hidden when the window has no word hits; the count lives in
  the tooltip. Semantics unchanged — session-only reveal, `%:word`
  relaxation only, p/e/t hard-excluded.

## 9. UI (mobile-first, FuriPhone)

1. **Wizard page** — §6.2.
2. **Settings → Content filters** (same options reachable later):
   - Preset switches (mirror wizard state).
   - "My muted words": add/remove rows (AdwEntryRow + list); ≤4-char Latin
     words show the §3.4 warning; edits publish 10000 via the shipped
     `mute_list_build` path and bump `mute_ver`.
   - "Shared filter lists": subscribed sets with title/author/toggle +
     "add by npub" (resolves their 10026) or paste `a`-tag coordinate.
   - Word-count/cap meter (B4).
3. **Feed chip** — §8. All rows are full-width AdwSwitchRow/AdwActionRow
   patterns already used in settings; thumb-reachable.

## 10. Migration + test plan

**Migration (no schema change — mute_flag/mute_reason/mute_ver exist):**
1. Land WordSnapshot prewarm (pure refactor; V6 equivalence test gates it).
2. Ship `data/wordlists/*` + presets.json + gschema `mute-wizard-seen`.
3. Wizard page + settings page + reveal chip.
4. Ops: curator publishes the two 30029 events to default relays; record
   event ids in presets.json after publication (hash-pinned bootstrap).
Existing users: nothing changes until they opt in (wizard is first-run only;
`community-shield` stays false for them).

**Tests:**
- Unit: V1–V8 (V1–V4/V6 run in CI on the shipped pure functions — no GTK);
  presets.json integrity (V7); wizard storage round-trip (skip vs enable);
  reveal-chip query excludes p/e/t hits; cap refusal at B4.
- FP probe (curator tooling): run each preset word against /usr/share/dict
  equivalent + Arabic root list; any word with ≥3 accidental substring hits
  in a 100k-word corpus fails publication review.
- Device smoke (FLX1): wizard opt-in → feed hides a seeded hit post → chip
  reveals → settings toggle off → post returns; tashkeel post (V1 text)
  hidden on device.
- Perf: `tests/perf/test_word_budget.py` runs the bench corpus at 500 words,
  asserts B5; full FLX1 re-run of `kwbench.py` before any word-budget raise.

## 11. Explicitly rejected / deferred

- New event kind for filter lists — 30029/10026 are standard and shipped.
- Reading curators' 10000 lists — non-standard read; 30029 is the channel.
- Word-boundary / token matching — measured 12× slower AND misses Arabic
  prefixes (§3.1, §5).
- Aho-Corasick at v1 — unnecessary at budget; tripwire documented (§4).
- Alef/yaa fold in v1 — requires re-pinning shared textnorm vectors; v1.1.
- Publishing 10026 by default — privacy (§6.3).
- Longform/DM filtering — v2 scope.
