# Zap Goals — visibility audit & v1 memo (NIP-9041 revival ride)

- **spec_id:** `gnostr-zap-goals-visibility-v1`
- **domain:** nostr (NIP-75 kind 9041) × gnostr GTK UI
- **date:** 2026-12-21 · audited against `main @ 644ac27`
- **card:** kanban t_f003233a (WATCH-ZAPGOALS)
- **claim (falsifiable):** gnostr's Zap Goals protocol layer is spec-correct and
  live-tested, but the feature is undiscoverable — a new user cannot find or
  create a goal without already authoring a long-form article — and one
  NIP-75 linking mechanism (article-side `goal` tag) is unimplemented,
  blocking interop with goal clients that use it.

## 0. Naming note

The digest/watch item says "NIP-9041". There is no NIP-9041: the canonical
spec is **NIP-75 (Zap Goals), kind 9041**, and it is *unchanged* — the nips
repo has had zero commits for five nostr-watch cycles. The revival
(#BringBackZapGoals) is community momentum, not a spec fork. All drift
questions below are therefore gnostr-vs-NIP-75, not gnostr-vs-revival.

## 1. Current-state assessment (verified on main)

### 1.1 Protocol layer — `src/gnostr/goals.py` (GTK-free, unit-tested)

| Aspect | Status |
|---|---|
| kind 9041 only (legacy 1344/1345 dead on majors) | ✅ |
| REQUIRED tags `amount` (int msat), `relays` | ✅ parsed; malformed (~12% live) → degraded card, never zappable |
| OPTIONAL `closed_at`, `image`, `summary` | ✅ |
| `r`/`a` link tags | ✅ (`a` drives article binding: `30023:pk:d`) |
| Multi-beneficiary `zap` tags (NIP-57 App. G) | ⚠️ parsed, rendered READ-ONLY (gnostr LNURL path is single-recipient; documented) |
| Zap-to-goal 9734: goal relays copied VERBATIM, `e`=goal id, `k`=9041, recipient = goal author LNURL | ✅ (live E2E 2026-12-10, leg A) |
| Progress tally from verified 9735s (`db.zaps_for_event`), `closed_at` cutoff | ✅ default ON (`GNOSTR_GOALS_TALLY` kill-switch) |
| Goal deletion (kind-5, YakiHonne form `e`+`k`) | ✅ |

### 1.2 UI surfaces & discovery paths

| Surface | Behavior | Discoverability |
|---|---|---|
| Sidebar **Goals** row | Hidden by default. Revealed only when a *followed* author has a 9041 in the local DB (offline evidence scan, 100-row cap) or a live 9041 arrives from a followed author (`main.py:_refresh_goals_row`, `_reveal_goals_for_author`) | **≈0 for new users** |
| **GoalsPage** | Cards for followed authors' goals: progress bar, Zap button (well-formed open), `closed` chip, malformed/multi-beneficiary read-only chips. Empty state is a passive label: *"No goals from people you follow yet."* — no CTA | Only reachable via the hidden row |
| **Article reader** (`articles_page.py`) | Readers see progress card (LevelBar, sats, supporters, end date, closed). Author sees **Add funding goal** / **Remove goal** — the ONLY creation path in the app | Buried in your own article page |
| **Short notes / feed** | No goal affordance, chip, or display anywhere (`post_widget.py`, `feed_view.py`, `compose_box.py`: zero goal references) | None |
| **Profile view** | No goals section (NIP-75: clients MAY display goals on profiles) | None |

### 1.3 Verdict

Protocol: ship-shape, live-probed, fraud-resistant (verified-receipts-only
tally). Visibility: a chicken-and-egg lock — the Goals row stays hidden until
a followed author has a goal; the only way to *be* that author is long-form
articles; nothing invites anyone in during the revival window. A new user
would not use this feature.

## 2. Live-network conventions (probe 2026-12-21, nos.lol / nostr.wine / primal / snort)

Recent kind-9041 traffic is real and multi-client: **zap.stream** (stream
goals, msat amounts, `client` tag), **Shosho** (multi-beneficiary `zap` tags
with `relays`+`proportion`, `summary`, `image`), **nostr-stream**
(`summary`/`image`/`r`), **YakiHonne** (article goals via `a` tag —
gnostr-compatible). gnostr's own probe goals also visible. One known leniency
gap: zap-stream has emitted decimal-sat float amounts → gnostr treats them
malformed (spec-correct; leniency already parked as a post-E2E decision in
`goals.py`).

## 3. Protocol drift / gaps to fix

- **D1 — article-side `goal` tag unimplemented (the real drift).** NIP-75
  defines two link directions: goal→article via `a` on the 9041 (gnostr's
  and YakiHonne's choice ✅) **and** article→goal via
  `["goal", "<event id>", "<relay hint>"]` on the addressable event. gnostr
  neither *emits* a `goal` tag when an author attaches a goal to their
  article, nor *consumes* one on foreign articles. Consequence: a goal
  created by another client using only the article-side tag is invisible in
  gnostr, and gnostr goals are undiscoverable from the article event itself
  by other clients. NIP-75 also says: when zapping an addressable event with
  a `goal` tag, the zap request SHOULD carry the goal id in an `e` tag —
  unimplemented because the tag is never read.
- **D2 — no "reached" completion state.** `closed_at` past → `closed` chip ✅,
  but a goal whose verified tally ≥ target shows a full bar with no distinct
  "goal reached" state. Cosmetic, cheap.
- **D3 — profile goals display absent** (NIP-75 MAY). Gap vs. live clients
  (zap.stream shows streamer goals on profile), not a spec violation.
- **No drift found in tag format, goal metadata, or multi-goal semantics**
  vs. the revival discussion — the revival thread (root
  `32e6cf88…`, replies `db1f9a4f…`, `c183b0e2…`) contains no spec proposals,
  only revival sentiment. Multi-goal: NIP-75 has no multi-goal-per-article
  semantics; gnostr renders the newest goal per article address (supersedes,
  never stacks) — a reasonable local convention, keep and document.

## 4. Visibility improvements (ranked by effort)

- **V1 (S) — Standalone goal creation + Goals-page empty-state CTA.**
  Replace the passive empty label with an Adw.StatusPage + "Create a funding
  goal" button reusing `ArticleGoalDialog` (drop the `a` tag —
  `build_goal_event(a=None)` already supports it). Also reveal the sidebar
  row on *intent evidence*: user opens the article "Add funding goal"
  dialog → `set_goals_visible(True)`. Breaks the chicken-and-egg lock
  without abandoning the opt-in relay-economy posture.
- **V2 (S) — Goal chip on article rows + reader header.** Mirror the existing
  ⚡sats chip: a small 🎯 goal chip (e.g. "62% funded") on `ArticleRow` when
  the DB has a live goal for that address, and a "reached" variant per D2.
  Zero new network (DB evidence only, same posture as the row gate).
- **V3 (M) — `goal`-tag interop (fixes D1).** Emit `["goal", goal_id,
  first_goal_relay]` into the article's kind-30023 tags when the author adds
  a goal (article republish path already exists for edits); on article open,
  resolve a `goal` tag → fetch/parse the 9041 by id (local DB first, then
  one bounded REQ to the hint relay ∪ goal relays). Include goal id as `e`
  tag in zaps of goal-bearing articles (NIP-75 SHOULD).
- **V4 (M) — ProfileView Goals section (D3).** REQ `kinds:[9041],
  authors:[profile pk], limit:10` on profile open; render existing
  `GoalCard` widgets read-only + Zap. NIP-75 MAY, matches live clients,
  makes goals visible where revival traffic actually lands.

Deliberately **not** proposed: zaps-toward-goal on short kind-1 notes.
NIP-75 scopes the `goal` link tag to addressable events (3xxxx); inventing a
note-side convention during a revival that values spec stability is the
wrong wave to ride.

## 5. algofeed note (do not spec here)

`post_stats` (algofeed-v1) could later ingest per-goal verified-msat and
velocity as a ranking signal; the tally already computes both
(`GoalProgress.sum_msat`, receipt timestamps). Out of scope for this memo.

## 6. Handoff contract (for code-cat)

```json
{
  "spec_id": "gnostr-zap-goals-visibility-v1",
  "domain": "nostr",
  "claim": "Zap Goals protocol layer is NIP-75-correct; visibility is the gap (hidden row, article-only creation) plus one unimplemented NIP-75 link direction (article-side goal tag).",
  "citations": ["NIP-75 §Nostr Event", "NIP-75 §Client behavior", "NIP-57 App. G", "nipw2026-11-zap-goals-v1", "nipw2026-1210-article-goals-v1"],
  "code_contract": {
    "api_or_abi": "goals.build_goal_event(pubkey, amount_msat, relays, content, closed_at=None, a=None, summary=None, image=None, created_at=None) -> unsigned 9041; goals.goal_zap_relays(card) -> list (verbatim); new: longform goal-tag resolver resolve_article_goal(db, client, article_event) -> GoalCard|None",
    "test_vectors": [
      "build_goal_event('aa'*32, 210000, ['wss://a.example','wss://b.example'], content='Nostrasia travel expenses', closed_at=1893456000, a='30023:'+'aa'*32+':trip', created_at=1893456000) -> tags EXACTLY [['amount','210000'],['relays','wss://a.example','wss://b.example'],['closed_at','1893456000'],['a','30023:'+64*'aa'+':trip']] (tag order byte-exact; summary/image omitted when None)",
      "V3 emit: article 30023 republished after add-goal MUST contain ['goal', goal_id, goal_relays[0]]; after remove-goal (kind-5) the next republish MUST NOT contain any 'goal' tag",
      "V3 consume: kind-30023 with ['goal', GID, 'wss://r.example'] and DB holding signed 9041 GID -> resolve_article_goal returns parse_goal(GID); article WITHOUT goal tag and no a-tag match -> None (no REQ fired)",
      "zap-with-goal: start_zap(event=(GID,9041), goal_relays=card.goal_relays) -> 9734 relays tag == card.goal_relays verbatim (same strings, order, trailing slashes), e tag == GID, k tag == '9041'",
      "all signature assertions via house verifier gnostr.groups.verify_event_sig; sign with sign_event(ev, key) for side effect then read ev['sig'] (never assign the return value); fixed created_at 1893456000"
    ],
    "standardness_vs_consensus": "amount int-msat is NIP-75 normative; live float-sat amounts (zap-stream) remain malformed-degraded by consensus-with-spec, leniency deferred. a-tag article binding is spec-MAY + YakiHonne de-facto; goal-tag is spec-canonical for addressable events and required for interop (D1). Newest-goal-wins per article is gnostr-local convention (no NIP semantics)."
  },
  "open_questions": [
    "V3 emit: does republishing the article with a new goal tag risk losing non-editable fields in gnostr's current edit-republish path (draft round-trip)? code-cat to verify against longform edit flow before implementing.",
    "V3 consume REQ budget: one bounded REQ per article-open to hint-relay ∪ goal relays — acceptable under relay-economy posture, or DB-only with background fill?",
    "V1: should the standalone goal's relays tag be the author's write relays (article precedent) or a curated public subset?"
  ]
}
```

## 7. Suggested follow-up cards (not created from this card)

1. `ZGV1` goals empty-state CTA + standalone goal + intent reveal (S)
2. `ZGV2` goal chip on article rows + reached state (S)
3. `ZGV3` goal-tag interop emit+consume+zap-e (M)
4. `ZGV4` ProfileView goals section (M)
