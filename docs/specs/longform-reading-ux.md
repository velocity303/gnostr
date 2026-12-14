# Long-form reading UX — My Articles, findability, chunked reading (P2)

Author: miku (researcher)
Status: Draft — spec only, no implementation in this branch
Base: main @ 0b9ba99 · Branch: `docs/longform-reading-ux`
Builds on: `docs/specs/nipw2026-11-longform-v1.md` (P1 reader),
`docs/specs/nipw2026-11-zap-goals-v1.md` (9041 goals),
`docs/specs/nip51-mute-block-nip09-delete-nip50-search.md` §C (NIP-50 search)

Driving use case: the LivingOnLinux brand account just migrated 14 articles
to kind-30023 on public relays (stable `t` tags per slug, `published_at`
preserved). The author needs one place to see their own work plus community
feedback; readers need to find articles by author and topic; both need
3–5k-word articles to be readable on the Librem 5 / FuriPhone.

---

## 0. Invariants inherited from P1 (every feature below must preserve these)

1. **Agentic-flood posture.** The kind-1 feed is never broadened to 30023.
   Article traffic arrives only via (a) the opt-in Articles section
   (`client.open_article_section`, `feed_pagination.make_source("articles")`)
   or (b) cheap author-scoped point queries
   (`{"kinds":[30023],"authors":[pk]}` — same always-safe posture as
   `client.fetch_drafts`). No feature here opens a new global 30023 sub.
2. **NIP-33 edit-replacement.** All lists run `longform.dedupe_articles`
   (newest per `(pubkey, d)`, `published_at` wins over `created_at`);
   point reads use `db.get_event_by_a`.
3. **DB offline-first + live merge + watchdog.** Sections render from the
   local DB immediately, merge live arrivals, and cap waiting at
   `LONGFORM_FETCH_TIMEOUT_MS` with a visible Retry (P1 reader discipline).
4. **Signed-then-gated publish.** Any new publish path follows
   `client.publish_article_comment` / `publish_draft_article`: unsigned
   template in `longform.py`, signing + relay fan-out in `client.py`.
5. **Nav contract.** Pages are pushed with `MainWindow._push_page`
   (NAV-BACKBUTTON: no manual back buttons; `ui/nav.make_nav_page`).
6. **Phone modality.** 44 px minimum targets, vocab-module labels,
   `Adw.Dialog` bottom sheets for modal pickers, no empty-section noise
   (hidden until evidence, cf. `sidebar.set_articles_visible`).
7. **Verified metrics only.** Zap chips use `db.zap_totals_for_events`
   (9735 zap-request split, kind-7 "-" never counted — unlike-bug fix #126).

Existing pieces this spec reuses (do not rebuild):
`longform.py` (ArticleCard, parse_article_event, dedupe_articles,
article_address, draft helpers), `client.fetch_article_comments`,
`client.fetch_article_goals`, `db.get_feed_kind(kind, pubkey=…)`,
`db.get_article_comments`, `db.zap_totals_for_events`,
`ui/articles_page.py` (ArticlesPage row style, ArticleReaderPage,
DraftsPage), `main.show_article_reader` / `show_drafts`,
`util/collapse.py` (500-char first-paint collapse, `safe_truncate`).

---

## 1. Feature A — My Articles (author dashboard on own profile)

### User stories
- A1. As a signed-in author, I open **my own profile** and see every article
  I have published, each with its community feedback at a glance (zap sats,
  stored-comment count, funding-goal progress).
- A2. As an author, my **drafts** (kind-31234 wraps) appear alongside
  published articles so nothing is orphaned.
- A3. As an author, tapping any row opens the existing reader where I can
  read replies and zap others; the reader already ships the 1111 composer
  and zap chip — no new feedback UI is needed, only the index.

### Placement decision
**Own-profile section, not a new sidebar row.** The sidebar already carries
the community Articles row (opt-in) and Drafts is one tap from its header;
a second article row would duplicate. The author's own ProfileView is the
stable dashboard home: it is reachable from the sidebar Profile row *and*
from any npub/profile link, so the section works even before the Articles
row is revealed.

### UI contract (ProfileView)
`ui/profile_view.py` currently renders banner/header/follow + `posts_box`
fed by `db.get_feed_for_user` (kind-1 only — articles are invisible there
today). Insert an **Articles group** between the header block and
`posts_box`, rendered only when `self.pubkey == self.main_window.pubkey`
(signed-in self-view):

```
┌ My Articles ──────────────────────────── [Drafts ▸] ┐
│ ▸ How we migrated LivingOnLinux to Nostr            │
│   updated 2d ago · ⚡ 4,210 sats · 7 comments       │
│   ▓▓▓▓▓▓▓░░░ $18 / $40 goal          (only if 9041) │
│ ▸ Air-fryer russet fries (draft)                   │
│   edited 1h ago · 640 words                        │
└─────────────────────────────────────────────────────┘
```

- Published rows: `longform.dedupe_articles` over
  `db.get_feed_kind(30023, pubkey=self)` (DB seed) merged with the live
  fetch below. Row = title, `_ago(updated)`, suffix chips:
  - `⚡ N sats` — `db.zap_totals_for_events([id])`; hidden at 0.
  - `N comments` — `len(db.get_article_comments(id, address))`; local
    stored evidence only (no per-row live REQ); hidden at 0; tooltip
    "from stored comments".
  - Goal `Adw.LevelBar` — only when a 9041 with matching `a` tag exists
    (same lookup the reader hero uses via `client.fetch_article_goals`).
- Draft rows: reuse the DraftsPage row renderer (title, updated, word
  count, `Draft` pill); tap → existing draft reader path
  (`show_article_reader(draft=True)`).
- Empty state (signed-in, zero articles, zero drafts): single dim row
  "You haven't published any articles yet." — no compose button (editor is
  a non-goal, §5).
- Refresh: re-render on page map (same `_on_map` pattern as ArticlesPage);
  no background timers.

### Data flow
New `client.fetch_own_articles(limit=50)`:
REQ `{"kinds":[30023],"authors":[self],"limit":50}` on
`longform.draft_target_relays(known_relays, write_relays)` (author's own
read+write set — same relay selection `fetch_drafts` uses), merge into DB
via the batched `save_events` pipeline, resolve with deduped cards.
Author-scoped → relay-economy safe, **no opt-in gate needed**.
ProfileView calls it on map when viewing self; DB rows paint first, live
merge replaces.

### Acceptance criteria
- A-AC1: Signed-in self-profile shows the My Articles group; other users'
  profiles never show it (identity check on pubkey, not display name).
- A-AC2: An edited article (same `d`, newer `published_at`) appears once.
- A-AC3: Zap chip equals the verified 9735-split sats total for that
  article's id; unlikes/other kinds never inflate it.
- A-AC4: Works fully offline from DB seed; with network, a fresh article
  published from another device appears after opening the profile.
- A-AC5: Drafts listed with word count; Publish/Delete keep using the
  existing DraftsPage actions (no duplicated logic).
- A-AC6: No new global REQ: packet capture shows only the authors-scoped
  30023 query and the existing 31234 query.

---

## 2. Feature B — Findability & browsing

### User stories
- B1. As a reader on any author's profile, I see **what they've written** —
  an article index next to their short posts.
- B2. As a reader, I tap a topic chip on an article and browse **all
  articles tagged with that topic**.
- B3. As a reader, I can **search** article titles/bodies (NIP-50) from the
  existing Search entry, not only find people.

### B1 — Author article index (every profile)
Mirror of A on non-self profiles, gated on evidence:
- Section "Articles by {name}" between header and `posts_box`, hidden when
  the author has no 30023 (DB seed `db.get_feed_kind(30023, pubkey=author)`
  empty **and** live fetch empty — no empty-section noise).
- Live: one authors-scoped REQ `{"kinds":[30023],"authors":[pubkey],
  "limit":30}` opened on map, closed on unmap (P1 map/unmap discipline;
  safe per invariant 1b).
- Rows reuse the ArticlesPage compact style; tap → reader.
- When viewing self, this is the same widget as Feature A (one code path,
  feedback chips included — A is B1 + drafts + always-visible rule).

### B2 — Topic tags (NIP-23 `t`)
Today `t` tags survive publish (`build_article_from_draft` preserves
`extra_tags`) but the parse side drops them: `ArticleCard` has no topics
field. Spec:
- `longform.ArticleCard` gains `topics: tuple[str, …]` — `t` tag values,
  lowercased, deduped, capped at 8, empty for legacy events.
  `parse_article_event` fills it; `draft_card` carries the draft's `t`s.
- Reader hero: up to 4 topic chips under the byline (`+n` overflow chip);
  chip tap opens the **Topic view**.
- Topic view (`TopicArticlesPage`, new page pushed via `_push_page`):
  header "Articles · {topic}", list reusing the ArticlesPage row
  renderer, REQ `{"kinds":[30023],"#t":[topic],"limit":30}` as its own
  live sub (open on map / close on unmap), DB seed first, dedupe, watchdog
  + Retry. This is a *scoped* query (single tag), so it does not violate
  the flood posture.
- ArticlesPage rows: first two topics as dim suffix text (cheap polish;
  ships with this feature, not before).

### B3 — Search integration
`dialogs.SearchDialog` is identifier-only today (paste npub/hex → profile).
The NIP-50 plan in `nip51-mute-block-nip09-delete-nip50-search.md` §C
defines search-relay resolution (kind-10007 list, fallback to known
relays) and a Posts tab; this spec adds the **Articles tab** to the same
contract:
- Free-text query in SearchDialog renders two result groups: People
  (existing identifier path) and **Articles** — NIP-50 REQ
  `{"kinds":[30023],"search":<query>,"limit":20}` on the resolved search
  relays, results rendered as article rows → reader.
- Degrade rules: no search relay reachable or zero results → one dim
  "No articles found" row; identifier results are never blocked by a
  failed search sub; 10 s cap reusing the longform watchdog budget.
- Feed posture unchanged: 30023 still never appears in the kind-1 feed.
  Findability = profile index + topic view + search + existing Articles
  section. (Kind-6 repost-of-article cards are a possible future announce
  path — explicitly out of scope, §5.)

### Acceptance criteria
- B-AC1: A profile of an author with ≥1 stored 30023 shows the index
  offline; an author with none shows no section.
- B-AC2: Topic chips render from `t` tags (case-insensitive dedupe);
  tapping opens the topic view and lists at least the tapped article
  (relays that ignore `#t` degrade to "only stored results" — stated
  tolerance, not a failure).
- B-AC3: Search "flatpak" returns the LOL article whose title/body matches,
  via a NIP-50-capable relay; with search relays unreachable the dialog
  still resolves identifiers and shows the dim no-results row.
- B-AC4: All new REQs are authors- or `#t`-scoped; the kind-1 feed
  subscription set is byte-identical to main.
- B-AC5: Every new page follows the nav contract (back gesture/button
  returns to the pushing page; no trapped states — NAV-BACKBUTTON tests).

---

## 3. Feature C — Chunked reading on small screens

### Problem
`ArticleReaderPage` renders the whole article body as one `Gtk.Label`
(markdown-lite), with only the 500-char first-paint collapse
(`util/collapse.py`) helping startup. A 4k-word LOL article is a
multi-thousand-pixel scroll on the Librem 5 portrait: the reader cannot
see how far along they are, cannot jump to a section, and the comment
thread is only reachable by scrolling the entire body. First paint also
pays full label layout cost for the whole document.

### Design decision
**Sequential chunked rendering with an explicit "Continue reading"
affordance + table-of-contents bottom sheet.** Not infinite auto-scroll
(manual append keeps GTK4 scrolling predictable — the device-capture
scroll-race class we already hit — and makes progress countable), not hard
pagination (breaks in-article text selection and Ctrl-F habits on
desktop). Rendering stays append-only: already-rendered chunks are never
rebuilt.

### C1 — Section splitting (pure, in `longform.py`)
`split_sections(markdown) -> list[Section(title, lines)]`:
- If the article has ≥2 ATX heading lines (`#`…`######`), split on those;
  heading text becomes the TOC title (leading `#`s stripped). NIP-23
  content is markdown, so headings are the author's own structure.
- Otherwise split into ~600-word chunks at paragraph boundaries (blank
  line); never split inside a `**bold**`/`_italic_` run — same boundary
  discipline as `collapse_util.safe_truncate`.
- Deterministic and side-effect free (unit-testable without GTK); 600 is a
  named constant `CHUNK_WORDS` (tuning knob, §7).

### C2 — Reader render flow
```
hero (unchanged: title, byline, zap chip, goal, cover, topics)
  └ [Comments (7)] chip            ← only when stored count > 0
section chunk 1 (first section / first ~600 words)
[ Continue reading — 2 of 9 ]      ← 44 px, suggested-action
…tap appends next chunk in place…
[ end-of-article caption ]
comments thread (unchanged, existing header + composer)
```
- First paint renders hero + chunk 1 only; the existing 500-char collapse
  is subsumed (chunk 1 replaces it for articles that chunk; short
  articles with <2 chunks render whole, exactly today's behavior).
- "Continue reading" appends the next chunk and moves itself below it;
  caption carries progress `n of m`. After the last chunk the comments
  header appears as today.
- **TOC**: when `m ≥ 3`, a "Contents" button in the reader header opens
  an `Adw.Dialog` bottom sheet (house modality) listing numbered section
  titles; tapping a row renders chunks *through* that section (append
  forward, then `Gtk.Adjustment` scroll to the anchor label) — never
  jump-to-unrendered, keeping the append-only model.
- **Reading progress**: `kv` table key `longform:progress:<article-id>` =
  section index, written on each append (local only). Reopening an
  unfinished article shows a hero action "Resume — section n" that
  renders through n; finishing (last chunk appended) clears the key.
- **Comments shortcut**: hero chip "Comments (n)" (n from
  `db.get_article_comments`) scrolls directly to the thread header —
  comments are reachable without traversing the body.
- Desktop: same code path; `CHUNK_WORDS` applies unchanged (clamp is
  already 600 px wide; chunking only helps paint cost and orientation).

### Performance invariants
- First-paint work is O(chunk), not O(article): measure by article word
  count vs. time-to-first-frame on Librem 5 (target: no worse than the
  current 500-char-collapse paint for a 4k-word article).
- Append-only: no `Gtk.Label` re-layout of prior chunks; each chunk is
  its own label widget in the body box.

### Acceptance criteria
- C-AC1: A 4k-word article with headings renders hero + first section on
  open; each Continue appends exactly one section; final state is
  byte-identical text to today's full render.
- C-AC2: An article without headings chunks at paragraph boundaries;
  no chunk ends mid-bold-run (unit vectors).
- C-AC3: TOC sheet lists all sections; tapping section 5 renders through
  5 and scrolls it into view; back returns to reader at that position.
- C-AC4: Progress persists across app restart (kv); resume action offered;
  completed articles reopen without it.
- C-AC5: Comments chip scrolls to thread on Librem 5 portrait without
  manual scrolling through the body.
- C-AC6: Draft reader (`draft=True`) chunks identically (same renderer).

---

## 4. Phasing

| Phase | Scope | Depends on | Rough effort |
|---|---|---|---|
| **P2a — My Articles** | `client.fetch_own_articles`, ProfileView self-section (A) incl. feedback chips + draft rows | P1 (shipped) | **S–M: 3–4 days** |
| **P2b — Findability** | Author index on all profiles (B1 = A generalized), `ArticleCard.topics` + chips + TopicArticlesPage (B2), SearchDialog Articles tab (B3) | P2a (shared section widget) | **M: 1.5–2 weeks** |
| **P2c — Chunked reading** | `split_sections` + chunked reader render + TOC sheet + kv progress + comments chip | independent of A/B | **M–L: ~2 weeks** |

Order rationale: A first (author loop — the LOL account needs its dashboard
now), B next (index widget is A generalized; topics/search ride it), C
last (largest UI change, independent, no dependency on A/B). Ship order
is not a hard dependency: C can start in parallel if capacity allows.

## 5. Non-goals

- **Article composer/editor** in-app (P1 non-goal stands; authoring stays
  external — Hugo/`nostr-cli.py` flow — with DraftsPage publish/delete
  only).
- **Full markdown rendering** (headings/bold/italic stay markdown-lite
  plaintext; no HTML, no inline images beyond the cover, no video).
- **Kind-6 repost/announce cards for articles** (possible future
  distribution path; deliberately not here).
- **Cross-device reading sync** (progress is local kv only).
- **New sidebar rows** (My Articles lives on the profile; topic view is
  pushed navigation, not a section).
- **NIP-50 relay guarantees** — search degrades gracefully; relays that
  ignore `#t`/`search` are tolerated, not worked around.
- **NIP-41 pubkey delegation**, relay-side paid reads, comment
  moderation tooling.
- Editing a published 30023 from the reader (republish-from-draft already
  covers the author loop via DraftsPage).

## 6. Test plan (house style)

- **Unit** (`tests/`): `split_sections` vectors (heading split, paragraph
  fallback, mid-bold guard, empty/short article); `topics` parse
  (case-fold, dedupe, cap 8, legacy none); `fetch_own_articles` filter
  shape `{"kinds":[30023],"authors":[self],…}`; own-list dedupe reuses
  `dedupe_articles`; kv progress round-trip.
- **Integration**: profile section renders offline from DB seed (fixture:
  stored 30023 + 1111 + 9735); zap chip equals `zap_totals_for_events`;
  REQ-shape assertions — kind-1 subscription set unchanged vs main
  (flood-posture regression test); topic view `#t` filter shape.
- **Device (Librem 5, house protocol)**: 4k-word article first paint vs
  baseline; Continue appends without scroll jump; TOC sheet open/jump/back;
  resume after restart; comments chip scroll; My Articles row → reader →
  composer round-trip. Screenshots via `tools/pmshot` (screen kept awake).

## 7. Open questions (for code-cat pushback)

1. `CHUNK_WORDS = 600` is a first guess — needs one device measurement
   pass (target: chunk ≈ one portrait screen of body text).
2. Topic view implementation shape (parameterized `ArticlesPage` vs new
   `TopicArticlesPage`) left to implementation; contract is the REQ shape
   + row renderer only.
3. Whether the own-profile Articles group should also reveal when the
   account has *only drafts* — spec says yes (drafts are listed); flip
   cheaply if it reads as noise.
