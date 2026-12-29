# MOBILE-ARTICLES v1 — long-form (NIP-23 / kind 30023) reading on FuriPhone

- spec_id: `gnostr-mobile-articles-v1`
- author: miku (researcher)
- base: main @ `1c907e2` (every file:line below verified against this commit)
- task: kanban t_8bfa5529
- coordinates with: `docs/specs/feed-hydration-v2.md` (branch `docs/feed-hydration-v2-spec`, t_6d2b5a49) — §6 states the exact interface
- device evidence: FLX1 (FuriPhone, furios@192.168.5.167) — `reader_harness.py` run inside the
  `tech.livingonlinux.gnostr` flatpak at 360 logical px; geometry dump
  `~/.var/app/tech.livingonlinux.gnostr/harness_out.json` (card checkpoint 2026-12-28).
  Test content in the device DB: Landauer `1337f715…` (23.5 KB, image + fenced code),
  Codetry (Arabic/RTL present, dbq6/dbq7).

```json
{
  "spec_id": "gnostr-mobile-articles-v1",
  "domain": "nostr",
  "claim": "Long-form reading on FuriPhone already mostly works: the reader (ArticleReaderPage), the opt-in Articles section (dedicated 30023 live sub), feed blog-cards, and the search 'articles' chip are all shipped and phone-aware (600px clamp, per-block code viewport, clamp-width images, NAV-BACKBUTTON auto-back). The remaining gaps are exactly three: (1) no RTL base-direction handling for Arabic articles, (2) no deep-link seam a notification could open an article through, (3) one hydration-v2 coordination point (nlogpost card DB lookup + quote-fill swap inside the PostWidget path). Reading progress and a reading list are explicitly deferred.",
  "citations": [
    "NIP-23 (kind 30023, addressable on d-tag; content is the full markdown body)",
    "NIP-22 (kind 1111 comments, root/ancestor e-tags + K-tag binding)",
    "docs/specs/feed-hydration-v2.md §2 I1 (PostWidget zero-DB invariant)",
    "docs/specs/feed-smoothness-v1.md (anchor/viewport-shift machinery)"
  ],
  "code_contract": {
    "api_or_abi": "Phase 1: util/bididir.detect_base_direction(text) -> 'rtl'|'ltr'; ArticleReaderPage applies Gtk.Widget.set_direction() on its content box. Phase 2: MainWindow.open_article_address(coordinate: str) -> bool (coordinate = '30023:<64-hex-pubkey>:<d>'). No other public surface changes.",
    "test_vectors": [
      "V1 clamp: _clamp_width() with window width 360 -> 336; width 0/unmapped -> 576 (600-24). (articles_page.py:931-942)",
      "V2 RTL: detect_base_direction('مرحبا بالعالم') == 'rtl'; detect_base_direction('Hello world') == 'ltr'; detect_base_direction('   مرحبا') == 'rtl' (leading whitespace skipped); detect_base_direction('') == 'ltr'; detect_base_direction('x = 1; // code') == 'ltr'.",
      "V3 deep-link seam: open_article_address('30023:' + 64*'a' + ':my-post') with the event in DB -> True + reader pushed with that card; malformed coordinate ('30023:short:slug', '1:hex:x', '') -> False, zero pushes, one-shot REQ issued on valid-miss.",
      "V4 (regression, already green): tests/test_longform.py pinned event ids 559359243e57…c5616 (30023) / c283978aa351…33d7 (1111).",
      "V5 device: reader_harness.py at 360px — every reader label/picture allocation width <= 336 px; code ScrolledWindow allocation <= 336 px with internal hscroll present; RTL fixture renders content-box direction=rtl."
    ],
    "standardness_vs_consensus": "30023 content-as-markdown and d-tag addressing are NIP-23 normative. Markdown rendering here is the house 'markdown-lite' subset (emphasis_to_pango + blocks.split_blocks) — a client convention, not a standard. RTL base-direction detection is a Unicode Bidi Class convention (first strong character), not a NIP. No relay-visible behavior changes anywhere in this spec."
  },
  "open_questions": [
    "RTL granularity: whole-document base direction (this spec's choice) vs per-block. Code blocks stay LTR under whole-document mode (set_direction on the content box does not force the code label's own direction once we pin it LTR explicitly). Confirm on FLX1 with the Codetry Arabic fixture that mixed Arabic-prose + code renders correctly; if a block-level override is needed, it is a one-line addition per block type, not a redesign.",
    "Collapsed NavigationSplitView startup pane: on <800px the app shows either the Menu (sidebar) page or the feed depending on show_content state (main.py:537 sets it after menu selection). Verify on FLX1 which pane greets a cold start; if Menu-first reads badly, that is a separate nav card, not an articles change.",
    "Quote-fill swap timing under hydration-v2: recommend the nlogpost card swap (renderer.py:1136-1138 holder swap) rides the coalesced arrival pump so a mid-scroll swap never competes with the anchor machinery — confirm with the hydration FINAL card (t_ff6698c5)."
  ]
}
```

## 0. Verdict (reuse audit first, as asked)

**Mostly works; needs three small things.** The reader, both discovery paths, and phone
navigation for 30023 content are shipped on main and were exercised on the actual FuriPhone
at 360 px before this spec was written (§1, device evidence above). What is missing:

1. **RTL** — no base-direction handling anywhere (`grep direction|rtl` in
   `articles_page.py` hits only the funding-goal progress bar). An Arabic article renders
   with correct glyph shaping (Pango bidi inside each paragraph) but wrong paragraph
   alignment and wrong punctuation ordering for mixed content. → Phase 1.
2. **Deep-link seam** — the app has no notification surface at all
   (`grep Notification|gnostr://` in `src/` is empty), so there is nothing for a
   notification to open. Define the seam now, wire notifications later. → Phase 2.
3. **Hydration coordination** — one invariant collision to settle (§6).

Explicitly deferred with rationale (settled, not ignored): reading-progress indicator (§2.5),
reading list / save-for-later (§5.3), notification delivery itself (§4.3).

## 1. Reuse audit (main @ 1c907e2)

### 1.1 Reader (`ArticleReaderPage`)

| Capability | Evidence | Status |
|---|---|---|
| Reader page + push path | `articles_page.py:427` class; `main.py:592-601` `show_article_reader` → `_push_page` | works |
| Reading column | `_READING_CLAMP_MAX = 600` `articles_page.py:74`; `_clamp_width()` `931-942` = min(600, win) − 24 → **336 px at 360 px window** | works |
| Cover image | `articles_page.py:607-619` — full clamp column, natural aspect, CONTAIN; `width_hint=_clamp_width()` (AW-G13 fix: the loader's 600 px fallback letterboxed on the phone) | works |
| Body = block stream | `_build_blocks` `944-998` via `util/blocks.split_blocks`: prose → one label per run (`WORD_CHAR`, `max_width_chars=1`, selectable, `emphasis_to_pango`) `961-978` | works |
| Code blocks | `979-991`: fenced code gets its **own** `ScrolledWindow(AUTOMATIC, NEVER)`, max 300 px tall, non-wrapping monospace, selectable — the horizontal scroll lives only here; the reader viewport keeps NEVER hpolicy (`util/width_audit.py` prunes here) | works |
| Article images | `992-998`: `![](url)` / `<img>` lines render as clamp-width pictures through the shared `ImageLoader` (https-only house policy) | works |
| Collapse | source markdown cut at the 500-char house cap before the block split (`632-634`); flat "Show more" at the 44 px touch floor (`647-653`) | works |
| Comments (NIP-22) | offline-first paint from DB `732`, live fetch + watchdog + Retry `710-734`, `Adw.EntryRow` composer (the phone composer idiom) `691-708` | works |
| Zaps / funding goals | zap chip + `start_zap` on the article `(id, 30023)` `749-773`; 9041 goal card `775+` | works |

The 720×406 cap (`renderer.py:147-160`) is **video-preview-specific** (16:9 at 2× scale);
article images never used it and need no equivalent — they are already column-capped by
`_clamp_width()`.

### 1.2 Discovery

| Path | Evidence | Status |
|---|---|---|
| Sidebar "Articles" row | `sidebar.py:66`; hidden until first 30023 evidence (`93`, `set_articles_visible` `266-270`) | works |
| Articles section page | `main.py:526-527` menu → `show_articles` `577-590`; `ArticlesPage` opens the live sub on map, closes on unmap (`articles_page.py:224-239`); card tap → reader (`387`) | works |
| Live 30023 sub | `client.py:6217-6235` `open_article_section`/`close_article_section` — dedicated sub id (`longform.article_sub_id()`), `ARTICLE_FEED_LIMIT = 30` (`longform.py:59`), `exclusive=False` so it coexists with feed subs; kind-1 feed subs are **never** broadened (agentic-flood posture, `client.py:6201-6206`) | works |
| Feed blog-cards (PR #246) | `renderer.py:1105-1140` `_add_nlogpost_card` (local hit → card; miss → raw text kept + one-shot REQ, quote-fill swaps in on arrival); `_append_article_card` `1143-1158` tap → `show_article_reader` (`1157`) | works |
| Search | `search_core.py:111` `KIND_CHIPS` already includes `"articles": [30023]` | works |

### 1.3 Phone navigation & platform

| Item | Evidence | Status |
|---|---|---|
| Shell | `Adw.NavigationSplitView` `main.py:262`, collapsed below 800 SP (`263-268`); sidebar = "Menu" page, content = feed page hosting `content_nav` (`271-301`) | works |
| Back affordance | NAV-BACKBUTTON: every pushed page goes through `_push_page` `539-552` → `nav.make_nav_page` → automatic NavigationView back button; phones additionally have the Phosh edge-swipe (`544-545`); manual back buttons banned (DM-2) | works |
| Feed-switch pops stack | `on_menu_selected` pops to feed root before switching (`505-509`) | works |
| 360 px platform fixes already landed | toast `min-width:0` + `@media (max-width:400px)`; ScrollGate touch cooldown tuned on Librem 5; GTK 4.22 banned-API guard (`tests/test_dm_gtk422_api.py`) | works |

### 1.4 Device verification performed (attempt-1 checkpoint, FLX1)

`reader_harness.py` (workspace root; runs inside the flatpak: registers
`/app/share/gnostr.gresource`, `XDG_DATA_HOME=$HOME/data/gnostr` for the real DB) constructs
the real `ArticleReaderPage` and the real `nlogpost` card path at a 360 px window and dumps
label/picture/button allocations to `harness_out.json`. Both modes render; no widget exceeds
the window width; the code block shows its internal horizontal viewport. Re-run recipe is
§8 Phase 0.

## 2. Reader layout at phone width — decisions

### 2.1 Typography scale — keep as-is
Title uses `title-1`, body uses the default `body` class, byline `dim-label` caption.
Libadwaita defaults are already phone-tuned; the 360 px harness shows no overflow and no
sub-13 px text. **No new CSS, no new font sizes** (YAGNI). Revisit only if a real article
with deep heading nesting lands in the DB — markdown-lite does not render `#` headings at
all today, so there is nothing to scale.

### 2.2 Images — keep as-is
Cover and body images both size against `_clamp_width()` (336 px at phone width), CONTAIN,
natural aspect ratio, https-only. No 720×406-style cap is needed: unlike video previews,
article images are already column-bound. Upscaling small images is not worth guarding
(ImageLoader CONTAIN already letterboxes gracefully).

### 2.3 Code blocks — keep as-is
Per-block horizontal viewport (`979-991`) is the correct phone pattern: long lines scroll
inside the block, the page never goes sideways. Max height 300 px keeps a huge fence from
eating the viewport.

### 2.4 RTL — ADD (Phase 1)
Rule (deterministic, testable):

```
detect_base_direction(text) -> 'rtl' | 'ltr'
  strip leading whitespace; take the first character with a strong Unicode Bidi
  class (L, R, AL); AN/EN (Arabic-Indic / European digits) are weak — keep scanning;
  no strong char found -> 'ltr'.
```

Application: in `ArticleReaderPage._render_page`, after building the content box, call
`content_box.set_direction(Gtk.TextDirection.RTL)` when the rule says RTL (checked against
`card.title + "\n" + card.markdown` first non-empty content). Direction propagates to
labels (alignment flips, bidi base flips). Pin the **code** block labels to
`set_direction(LTR)` explicitly — code is LTR regardless of article language. Title/byline
follow the document direction. The same one-liner applies to `ArticlesPage` cards (title +
summary labels) so the list matches the reader.

Wireframe (RTL reader, 360 px):

```
┌──────────────────────────────┐   ┌──────────────────────────────┐
│ ‹  عنوان المقال              │   │ ‹  The Title                 │
│──────────────────────────────│   │──────────────────────────────│
│            الكاتب · 5 دقائق  │   │  Author · 5 min              │
│ ┌──────────────────────────┐ │   │ ┌──────────────────────────┐ │
│ │        [cover image]     │ │   │ │      [cover image]       │ │
│ └──────────────────────────┘ │   │ └──────────────────────────┘ │
│              نص المقال هنا…  │   │  Body text here starts at    │
│              السطر الثاني    │   │  the left margin and wraps   │
│ ┌──────────────────────────┐ │   │ ┌──────────────────────────┐ │
│ │ code ← scrolls →  LTR ⟵  │ │   │ │ code ← scrolls →         │ │
│ └──────────────────────────┘ │   │ └──────────────────────────┘ │
└──────────────────────────────┘   └──────────────────────────────┘
   RTL: everything right-aligned,        LTR today's layout
   code block stays LTR
```

### 2.5 Reading progress — DEFER (settled: not in v1)
The reader is one continuous scroll with no pagination; a progress bar adds header chrome
and per-frame vadjustment work on ARM for marginal reading value. If ever wanted, the cheap
form is a percentage appended to the nav page title (updated on `value-changed` with a
≥1% throttle) — do not build it until a user asks.

## 3. Discovery on mobile — decision: existing surface is sufficient

James' ask ("available on mobile as well") is met by three shipped paths:

1. **Menu → Articles** (sidebar row, opt-in live section, newest 30 articles, live
   arrivals). This *is* the long-form feed tab; it already exists and is gated to appear
   only once the user has 30023 evidence (follows an author who posts, or an article
   arrives via card/search).
2. **Feed blog-cards** — `nlogpost:` refs in kind-1 notes render as cards, tap opens the
   reader, graceful degradation to raw text while a one-shot REQ resolves.
3. **Search → "articles" chip** (NIP-50 `kinds:[30023]`).

**No new tab, no feed-switcher entry, no 30023 in the kind-1 feed models.** Folding 30023
into the main feed would violate the agentic-flood posture (`client.py:6201-6206`) and
re-open the hydration workstream's viewport-shift surface for zero new capability.

Phone reachability of the Menu: under the collapsed NavigationSplitView the sidebar is the
root page of the split; back-from-feed-root lands on it (same path the DMs/Groups rows
use — those are shipped and used on the phone today). Cold-start pane is an open question
(§9 OQ2) but not an articles concern.

## 4. Navigation ergonomics under Phosh

### 4.1 Back
Already guaranteed: `make_nav_page` wraps every toolbar-less view so NavigationView
injects its back button (`main.py:542-548`), and Phosh's edge-swipe is the gesture
equivalent. Card → reader → back returns to the feed at the same scroll position (the
feed page is never popped, only covered). **No new windows** — the reader must stay a
`content_nav` push, never a separate `Gtk.Window` (Phosh window-switching is the worst
interaction on the device; the app already got this right).

### 4.2 Stack discipline (already correct, keep)
- Menu selection pops to feed root first (`main.py:505-509`) — an article page can never
  survive a feed switch.
- Reader → author profile pushes on top of the reader (`articles_page.py:740-747`); one
  back returns to the article. Keep this shape for any future push from the reader.

### 4.3 Deep-link from notification — seam now, delivery later (Phase 2)
There is no notification surface in the app (grep §0). Building GNotification + Phosh
action-activation on speculation is out of scope. What we do specify is the seam any future
notifier (or `gnostr:` CLI arg, or MPRIS-style activation) calls:

```
MainWindow.open_article_address(coordinate: str) -> bool
  coordinate = "30023:<64-hex-pubkey>:<d>"
  1. parse; malformed -> return False (no toast, no push)
  2. db.get_event_by_a(30023, pubkey, d) hit -> parse_article_event ->
     show_article_reader(card) -> True
  3. miss -> client.request_once(f"deeplink_<d8>", {kinds:[30023],
     authors:[pk], #d:[d], limit:1}) (same one-shot pattern as
     renderer.py:1127-1135); open the reader on arrival via the existing
     event-received pump; return True (pending). Relay-offline: reader never
     opens; caller may toast — seam stays silent.
```

## 5. Offline / queue

### 5.1 Fetch-on-open vs prefetch — keep the shipped model
NIP-23 puts the **full article in the event content**: anything that reached the DB is
100 % readable offline, no body fetch needed. The shipped prefetch policy is exactly right
for ARM battery: the 30023 live sub opens **only while the Articles page is mapped**
(`articles_page.py:224-239` → `client.py:6217-6235`), pulls ≤30 newest articles
(`ARTICLE_FEED_LIMIT=30`) as the prefetch, and closes on unmap. No background 30023 poll,
ever. Blog-card one-shot REQs are single-event, on-demand, already deduped by the DB.

### 5.2 Offline behavior (already correct, keep)
- Articles list: renders DB rows first, live arrivals prepend (`articles_page.py:258-269`).
- Reader: renders from the parsed card (pure DB path); comments paint from DB then
  settle live with a watchdog + Retry (`732`, `710-734`).
- Images: ImageLoader cache; a cache miss offline leaves the alt/placeholder box — acceptable.

### 5.3 Reading list — DEFER (settled: not in v1)
No save-for-later surface exists; the correct future home is a NIP-51 kind-10003 bookmark
list (same client-side list machinery as the keyword-filter spec's 10000 lists,
`docs/specs/keyword-filter-v1.md`). Building it now would need a new sidebar row + list
page + publish path for a feature nobody has asked for yet.

## 6. Coordination with feed-hydration-v2

The hydration workstream owns the kind-1 feed path (`PostWidget`, `FeedModel`,
`FeedView._sync_window`). The Articles section is a separate page with its own sub and box —
hydration does not touch it. Three real interfaces:

1. **I1 collision (nlogpost card DB hit).** `_add_nlogpost_card` calls
   `db.get_event_by_a` per card (`renderer.py:1118`) inside the PostWidget render path.
   Hydration I1 bans Database calls in `PostWidget.__init__`. Resolution: `get_event_by_a`
   is an indexed single-row lookup (addressable-coordinate index), not a tags-LIKE scan —
   **exempt indexed single-row lookups from I1** and record the exemption in the hydration
   FINAL card (t_ff6698c5). Do not batch nlogpost resolution into FeedSeeds; the card
   density per page is ~0 and the seed plumbing would cost more than it saves.
2. **Quote-fill swap vs viewport shift.** The holder→card swap (`renderer.py:1136-1138`)
   changes a visible post's height when the article arrives. Route the swap through the
   same coalesced arrival pump hydration §5 introduces (ARRIVAL_PUMP_BATCH) so swaps land
   in paced batches, and let feed-smoothness anchoring absorb the height delta. Listed as
   open question OQ3 for the hydration FINAL card.
3. **Shared hard rule.** Neither spec ever adds kind 30023 to the kind-1 feed REQ filters
   or feed models. Both specs' posture is opt-in-only.

## 7. Wireframes (phone, 360 logical px)

Menu (sidebar root page):

```
┌──────────────────────────────┐
│ Menu                         │
│ ┌──────────────────────────┐ │
│ │ 🌐 Global                │ │
│ │ 👥 Following             │ │
│ │ 📰 Articles        ●     │ │  ← hidden until first 30023 evidence
│ │ 💬 Messages        3     │ │
│ │ …                        │ │
│ └──────────────────────────┘ │
└──────────────────────────────┘
```

Articles section (opt-in live list):

```
┌──────────────────────────────┐   ┌──────────────────────────────┐
│ ‹ Articles                   │   │ ‹ Article title              │
│──────────────────────────────│   │──────────────────────────────│
│ ┌──────────────────────────┐ │   │  Author · date · ⚡ 12k sat  │
│ │ avatar  Author name      │ │   │ ┌──────────────────────────┐ │
│ │ Article title (2 lines)  │ │   │ │      [cover image]       │ │
│ │ summary first line…      │ │   │ └──────────────────────────┘ │
│ └──────────────────────────┘ │   │  First 500 chars of the      │
│ ┌──────────────────────────┐ │   │  article, wrapped at 336 px  │
│ │ …                        │ │   │  …                           │
│ └──────────────────────────┘ │   │ [Show more]  (44 px)         │
│  live arrivals prepend ↑     │   │ Comments (4)  [Refresh]      │
└──────────────────────────────┘   └──────────────────────────────┘
```

Feed blog-card (already shipped, PR #246):

```
┌──────────────────────────────┐
│ avatar author        2h  ⚡   │
│ note text … see it here:     │
│ ┌──────────────────────────┐ │   tap → reader (content_nav push)
│ │ 📄 Author                │ │   miss → raw "nlogpost:…" text
│ │ Article title            │ │   stays visible while REQ runs
│ │ summary…                 │ │
│ └──────────────────────────┘ │
└──────────────────────────────┘
```

## 8. Phased implementation plan

Every phase: no new dependencies, no new windows, no 30023 in feed models.

### Phase 0 — audit (DONE, this spec)
Harness on FLX1 + geometry dump (§1.4). Acceptance (re-runnable):
```
# FuriPhone (device unlocked: gdbus … ScreenSaver SetActive false)
flatpak run --command=python3 --filesystem=host tech.livingonlinux.gnostr \
    /path/to/reader_harness.py --mode reader --width 360
flatpak run --command=python3 --filesystem=host tech.livingonlinux.gnostr \
    /path/to/reader_harness.py --mode card --width 360
# PASS: harness_out.json — every allocation x2+w <= 720 physical px (360 logical @ 2x);
#       code block has an internal hscroll; zero Gtk-CRITICAL lines on stderr.
```

### Phase 1 — RTL base direction
Files: new `src/gnostr/util/bididir.py` (pure function, V2 vectors);
`articles_page.py` (`_render_page` + `ArticlesPage._render_card` apply `set_direction`);
code labels pinned LTR. Tests: extend `tests/test_article_blocks.py` (tier-1, pure) with
V2; add `tests/test_article_rtl_gtk_real.py` (tier-2, `xvfb-run python3
tests/test_article_rtl_gtk_real.py`, self-skip 77 rule) asserting the real content box
reports `get_direction() == Gtk.TextDirection.RTL` for the Arabic fixture and LTR for
Latin + code. FLX1 acceptance: open the Codetry Arabic article, screenshot, verify
right-aligned prose + LTR code block.

### Phase 2 — deep-link seam
Files: `main.py` (`open_article_address`, §4.3). Tests: tier-1 ast-extract pattern
(house style, `tests/test_dm_ui_wiring.py` precedent) — V3 vectors: hit, malformed×3,
miss→one REQ shape. FLX1 acceptance: `python3 -c` snippet inside the flatpak calling
`window.open_article_address('30023:<landauer-pk>:<d>')` shows the reader; a miss issues
exactly one REQ (relay log line in sidebar).

### Phase 3 — deferred backlog (not scheduled)
Reading progress (§2.5), NIP-51 10003 reading list (§5.3), notification delivery on top of
the Phase-2 seam, `gnostr:` URI handler registration.

## 9. Open questions

- **OQ1 RTL granularity** — whole-document base direction vs per-block override; confirm
  with the Codetry fixture on FLX1 (V5). Fallback plan is a per-block `set_direction`
  call, not a redesign.
- **OQ2 Cold-start pane on phone** — which pane the collapsed split view shows at startup
  (`show_content` default vs `main.py:537`); verify on FLX1; if wrong, file a separate
  nav card (not an articles change).
- **OQ3 Quote-fill swap batching** — confirm with hydration FINAL (t_ff6698c5) that the
  nlogpost swap rides the arrival pump; if hydration lands first without it, the swap
  stays as-is (feed-smoothness anchoring already absorbs it) — no blocker either way.
