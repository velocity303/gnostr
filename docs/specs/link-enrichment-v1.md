# LFLINKS v1 — link enrichment: service link cards + deterministic YouTube thumbnails

- **spec_id:** `lol-link-enrichment-v1`
- **Author:** miku (researcher) — 2026-12-30
- **Repo state:** verified line-by-line against `origin/main @ 6a3480a`
- **Status:** SPEC — ready for code-cat; slices A–E are implementation-sized, F is backlog
- **Revision:** 2026-12-30 — §7.4 perf budget restated after slice E's real-GTK measurement (card t_2b5c43cf); scope of slices A–E unchanged
- **Card:** GNOSTR-LFLINKS (t_fb6da10a)

---

## §0 Handoff contract (machine-readable)

```json
{
  "spec_id": "lol-link-enrichment-v1",
  "domain": "nostr-client-ux",
  "claim": "Bare service URLs in kind-1 notes and kind-30023 articles can be
    prettified into block-level link cards with deterministic YouTube
    thumbnails (i.ytimg.com, zero relay involvement) using only existing
    infrastructure (ImageLoader worker pool, user-cache dir, settle-sweep
    viewport gating); no NIPs, no WebKit, no network at render time.",
  "citations": [
    "NIP-01 (kind 1 content), NIP-23 (kind 30023 markdown)",
    "docs/specs/feed-hydration-v2.md (zero-viewport-shift doctrine)",
    "src/gnostr/ui/AGENTS.md (G13 label contract, scroll-gate #18/#22)",
    "renderer.py:1282 _is_youtube device-bug lesson 2026-12-29"
  ],
  "code_contract": {
    "api_or_abi": "gnostr.util.linkmeta.classify(url)->LinkMeta|None;
      gnostr.util.linkmeta.youtube_video_id(url)->str|None;
      gnostr.util.linkmeta.youtube_thumb(video_id, tier='mq')->str;
      gnostr.markup.linkify_to_pango(escaped_text)->str;
      gnostr.util.blocks LINK block kind; gnostr.ui.link_card.LinkCard(url_text);
      gnostr.util.thumb_cache.ThumbCache",
    "test_vectors": [
      "youtube_video_id('https://www.youtube.com/watch?v=dQw4w9WgXcQ') == 'dQw4w9WgXcQ'",
      "youtube_video_id('https://youtu.be/dQw4w9WgXcQ?t=42') == 'dQw4w9WgXcQ'",
      "youtube_video_id('https://www.youtube.com/playlist?list=PL123') is None",
      "youtube_video_id('https://www.youtube.com/@cnn') is None",
      "youtube_thumb('dQw4w9WgXcQ') == 'https://i.ytimg.com/vi/dQw4w9WgXcQ/mqdefault.jpg'",
      "classify('https://open.spotify.com/episode/x')['service'] == 'spotify'",
      "classify('https://example.com/x')['service'] == 'generic'",
      "split_blocks('https://youtu.be/dQw4w9WgXcQ')[0][0] == LINK",
      "linkify: 'see https://example.com/a_b_c end' -> '<a href=\"https://example.com/a_b_c\">...</a>' and '_b_' NOT italicized"
    ],
    "standardness_vs_consensus": "No NIP surface — pure client UX layer. All
      internal contracts are house doctrine (G13, blocks, hydration zero-shift,
      scroll-gate). Thumbnail URL scheme is YouTube's public deterministic
      thumbnail DB (unofficial but stable ~15 yr); no API key, no consent prompt."
  },
  "open_questions": [
    "Q1: Spotify oEmbed endpoint availability/auth — verify live before slice F.",
    "Q2: Should generic http(s) links also render cards (globe + host)? v1 default: NO.",
    "Q3: mqdefault chosen over hqdefault (true 16:9, no letterbox, ~half bytes); flip via GNOSTR_YT_THUMB_TIER=hq if James prefers.",
    "Q4: Pocket Casts URL shapes (pc.app vs pocketcasts.com/web/pub) need real-world samples to complete the table.",
    "Q5: Confirm Gtk.UriLauncher portal path works under the phone's Flatpak/Phosh (one manual check in slice B).",
    "Q6: Real-feed card density is UNMEASURED (desktop + phone databases sampled 2026-12-30 hold 0 events). §7.4 B3's 2.5 % reference density is an assumption until the feed-density audit runs against a live feed (share of kind-1 notes whose links classify to a known service). If the audit lands above 2.5 %, §7.4's deferred viewport-deferred construction lever becomes a scheduled slice, not a lever."
  ]
}
```

---

## §1 Problem & verified diagnosis

Long-form posts and notes are full of bare links to podcasts, YouTube,
Spotify, SoundCloud, etc. Today they render as raw URLs. Verified against
`origin/main @ 6a3480a`:

1. **Article reader does not linkify at all.** `articles_page.py:981
   _build_blocks` paints each PROSE run (`:998`) as one G13 label with
   `markup.emphasis_to_pango(GLib.markup_escape_text(text))` (`:1017`) —
   URLs are escaped plain text, **not clickable**. Slice B fixes
   clickability as a free win.
2. **Feed already block-ifies every link.** `renderer.py:559 render()`
   tokenizes content on `LINK_REGEX` (`:277`) and turns every http(s) match
   into a block widget: image (`:700`), video (`:709`), YouTube player
   (`:716`), else `_add_link` (`:720`, plain `<a>` label at `:838`). The
   link-card branch slots into that `else`.
3. **YouTube playback exists; thumbnails do not.** `_is_youtube`
   (`renderer.py:1282`) matches video shapes only (channel-link device bug
   2026-12-29 lesson — the recognizer must inherit this discipline).
   `_youtube_cache_dir` (`:1301`) = `GLib.get_user_cache_dir()/gnostr/yt`
   (muxed files, LRU 8) — precedent for cache dirs under the user cache
   (flatpak-correct: resolves to `~/.var/app/tech.livingonlinux.gnostr/cache/`).
4. **ImageLoader is memory-only.** `renderer.py:1383`: LRU 64 textures,
   single-flight, `ThreadPoolExecutor(6)` (`:1384`), proxy-aware opener, 15 s timeout.
   **No disk cache** — a scrolled-away thumbnail refetches from network.
   LFLINKS-D adds the disk tier.
5. **Viewport-gating patterns exist.** `VideoPlayer.scan_viewport`
   (`renderer.py:2670`) does translate_coordinates intersection;
   `FeedView._schedule_viewport_scan` (`feed_view.py:199`) debounces a
   scroll-settle sweep. The thumbnail scheduler reuses both patterns.
6. **blocks.py doctrine.** `util/blocks.py` cuts fenced code and standalone
   image lines out of the prose stream (`:42–62`); consecutive prose stays
   ONE run so the reader paints exactly one G13 label per run (`:18–21`).
   The LINK block kind mirrors the IMAGE rule exactly.

**Bar:** prettified link cards, no embedded player. Clicking opens the system
browser (GTK4's `Gtk.UriLauncher` — the native equivalent of xdg-open; under
Flatpak it routes through the desktop portal).

---

## §2 Architecture

```
                    (GTK-free, unit-testable tier — same as blocks/markup)
  util/linkmeta.py   classify(url) → LinkMeta | None      ← table-driven recognizer
                     youtube_video_id(url) → str|None    ← strict 11-char validation
                     youtube_thumb(id, tier) → str       ← deterministic URL
  markup.py          linkify_to_pango(escaped) → str     ← inline <a> for prose labels
  util/blocks.py     + LINK block kind                   ← standalone URL / md-link lines
  util/thumb_cache.py ThumbCache                        ← disk LRU under user cache

                    (widget tier)
  ui/link_card.py    LinkCard(url_text)                  ← card widget, fixed thumb slot
  ui/articles_page.py _build_blocks: LINK → LinkCard; PROSE → linkify_to_pango
  renderer.py        render() else-branch: classify() → LinkCard (feed)
  main.py CSS        .link-card rules (inline load_from_string block, :3086 pattern)

  lazy gate: ThumbScheduler — debounced settle sweep per scrolled window
             (FeedView pattern), margin = 1 viewport height, zero fetch
             during scroll, zero viewport shift (fixed slot).
```

Decision rules:

* **Card vs inline:** a link becomes a *card* only when it is block-level:
  a standalone line in an article (LINK block) or any link in the feed
  (the feed already block-ifies links). Links *inside* a prose paragraph
  become inline `<a href>` (GTK4 labels cannot embed widgets — G13 stays).
* **Recognized services get cards; generic http(s) does not** (stays
  `_add_link` in feed / inline `<a>` in reader). The table has a `generic`
  tier so promoting it later is a one-line policy flip (open Q2).
* **Titles:** v1 shows service label + pretty URL (no network metadata at
  render time). Standalone markdown-link lines `[title](url)` carry their
  title for free. oEmbed titles are slice F (backlog).

---

## §3 Slice A — `util/linkmeta.py` (recognizer, GTK-free)

Table-driven; **not** a pile of regexes in the renderer. One pass: parse
host once, dict lookup, at most one path regex per matched host family.

```python
@dataclass(frozen=True)
class LinkMeta:
    service: str          # 'youtube','spotify','apple_podcasts','pocketcasts',
                          # 'soundcloud','bandcamp','github','audio_file','generic'
    kind: str             # 'video' | 'audio' | 'code' | 'web'
    label: str            # display name: 'YouTube', 'Spotify', …
    icon_candidates: tuple[str, ...]   # themed-icon candidates (icons.py doctrine)
    canonical: str | None # canonical URL when derivable, else None
    thumb_url: str | None # deterministic thumbnail (YouTube only)

def classify(url: str) -> LinkMeta | None
```

Table (host → rule; hosts matched case-insensitively, `www.` stripped):

| hosts | path rule | service / kind |
|---|---|---|
| youtube.com, youtu.be | video shape only (§3.1) | youtube / video |
| open.spotify.com | any | spotify / audio |
| podcasts.apple.com | any | apple_podcasts / audio |
| pocketcasts.com, pc.app | any | pocketcasts / audio |
| soundcloud.com | any | soundcloud / audio |
| *.bandcamp.com, bandcamp.com | any | bandcamp / audio |
| github.com | any | github / code |
| (extension rule, any host) | `.mp3 .m4a .aac .ogg .opus .wav` | audio_file / audio |
| fallback | any http(s) | generic / web |

The extension rule covers **RSS podcast enclosures** (direct `.mp3` links
pasted from show pages). In the feed it must be checked *after*
`is_image_url`/`is_video_url` so existing promotion wins (slice E).

### §3.1 YouTube video-id extraction (the perf + correctness keystone)

`youtube_video_id(url) -> str | None`. Shapes accepted, each with strict
id validation `[A-Za-z0-9_-]{11}`:

* `youtube.com/watch?v=<id>` (other query params ignored, `?t=` fine)
* `youtu.be/<id>`
* `youtube.com/shorts/<id>`, `/live/<id>`, `/embed/<id>`

Rejected (return None → falls back to plain link, **never** a broken card):
`/playlist?list=`, `/@handle`, `/channel/…`, `/c/…`, `/user/…`, `/feed/…`,
malformed ids (wrong charset/length), `watch` without `v=`. This mirrors
`_is_youtube`'s video-shape-only discipline (renderer.py:1276–1281 device
bug: channel links must never be treated as videos).

`youtube_thumb(video_id, tier=None) -> str`:
`https://i.ytimg.com/vi/<id>/mqdefault.jpg` (tier `mq`, 320×180, true 16:9,
no letterbox, ~15–25 KB) — default. `hq` → `hqdefault.jpg` (480×360, 4:3
letterboxed) behind `GNOSTR_YT_THUMB_TIER=hq`. The id is regex-validated
before the URL is ever built — no junk/traversal fetches. **Zero relay
involvement: this URL is derived from the video id alone.**

### §3.2 Acceptance (slice A)

* All §0 vectors + table vectors pass (`tests/test_linkmeta.py`, GTK-free,
  same tier as `test_markup.py` / `test_article_blocks.py`).
* Host case-insensitivity: `HTTPS://YOUTUBE.COM/watch?v=dQw4w9WgXcQ` →
  youtube.
* Cost assertion (CI, desktop): `classify()` over 1000 mixed URLs < 5 ms
  total (≈ ≤ 5 µs/URL; requirement 5's "measure, don't assume").
* Recognizer never raises on garbage input (fuzz list: empty, `http://`,
  `https://`, unicode host, port, userinfo `https://u:p@host/`).

---

## §4 Slice B — inline linkification in the article reader

`markup.py` gains `linkify_to_pango(escaped_text) -> str`:

* Input is **already** `GLib.markup_escape_text` output (same contract as
  `emphasis_to_pango`; no double-escaping).
* Tokenizes bare URLs (own GTK-free copy of the `LINK_REGEX` shape —
  renderer.py's copy stays where it is; a shared constant is a refactor
  outside this spec's blast radius), wraps each in
  `<a href="url">display</a>` (display = URL, trailing punctuation
  `.,;:!?)` rstripped from the *display and href* exactly like
  renderer.py:612).
- **Ordering contract (markup.py:14–15):** links are tokenized FIRST and
  only non-URL runs pass through `emphasis_to_pango` — markers inside URLs
  (`a_b_c`, `**x**`) are never touched.
* `articles_page._build_blocks` PROSE branch becomes
  `markup.linkify_to_pango(GLib.markup_escape_text(text))` — one-line change
  at `:1017`.
* The prose label connects `activate-link` → return `False` → GTK4 default
  opens the URI via `Gtk.UriLauncher` (portal under Flatpak). `nostr:` URIs
  keep routing to profiles if/when the reader gains that; out of scope here.

Acceptance: vectors in §0; `test_markup.py` regressions zero; one
`test_article_links_gtk_real.py` asserting a prose label's markup contains
`<a href=` and `activate-link` fires (xvfb pattern of
`test_article_wrap_contract.py`). Manual: tap a link on the phone opens the
browser (open Q5).

---

## §5 Slice C — LINK block kind + `ui/link_card.py`

### §5.1 blocks.py

Mirror the IMAGE rule (`blocks.py:42–62`): a **standalone line** (whole
stripped line) that is

* a bare `http(s)://…` URL (no whitespace), or
* a markdown link `[title](url)` with http(s) url

becomes `(LINK, payload)` where `payload = url` or `url + "\t" + title`
(tab cannot occur in a URL — deterministic separator). Everything else
unchanged: links *inside* a paragraph stay in the PROSE run (they get
slice-B inline `<a>`); links inside code fences stay CODE; the
"consecutive prose stays ONE run" doctrine is untouched for non-link text.

### §5.2 `ui/link_card.py`

```python
class LinkCard(Gtk.Button):   # flat, hexpand — whole card is the click target
    def __init__(self, url_text: str): ...
```

Layout (mobile-first, Librem 5 360 logical px):

```
.card.link-card  (horizontal, spacing 10, margins 12/8)
├─ thumb slot  Gtk.Overlay fixed 120×68 px  (mqdefault aspect; slice D fills it;
│              slice C shows the service icon centered)
└─ vbox (vexpand, hexpand)
   ├─ service label   caption + dim-label + .link-card-service pill
   ├─ title line      title if present (md-link), else pretty URL;
   │                  wrap=FELLIPSIZE_END max 2 lines
   └─ host line       dim caption (host without www.)
```

* `pretty(url)`: host (no `www.`) + first two path segments, ellipsized.
* Icon slot for non-thumb services: `resolve_icon` candidates from
  `LinkMeta.icon_candidates` (icons.py doctrine: candidates +
  `image-x-generic-symbolic` last-resort — never a missing icon).
* Click: `Gtk.UriLauncher().launch(uri, None, None, None, None)` — GTK4
  native, portal-routed under Flatpak, equivalent of xdg-open. Failure →
  window toast (same pattern as `_open_externally` in articles_page).
* CSS in main.py's inline provider block (pattern at main.py:3086):
  `.link-card { border-radius: 12px; } .link-card-thumb { min-width:120px;
  min-height:68px; border-radius: 8px; background-color: alpha(@text_color,
  0.06); }` (thumb slot bg = the placeholder, visible until slice D swaps in
  a texture).

### §5.3 articles_page wiring

`_build_blocks` gains `elif kind == blocks_util.LINK:` →
`LinkCard(text)` appended to the flow box (same slot the IMAGE branch uses,
`:1036`). Generic-service URLs (`classify().service == 'generic'`) render a
plain `<a>` label instead of a card (policy flip point for open Q2).

Acceptance: `test_article_blocks.py` extended (standalone bare URL → LINK;
md-link line → LINK with title payload; URL inside paragraph → PROSE;
inside fence → CODE); gtk_real test: article with a standalone
`https://youtu.be/dQw4w9WgXcQ` line renders `.link-card` with service label
"YouTube"; collapse toggle rebuild keeps it (G13 contract intact — card is
outside the prose label).

---

## §6 Slice D — YouTube thumbnails: disk cache + lazy near-viewport loading

### §6.1 `util/thumb_cache.py`

* Dir: `GLib.get_user_cache_dir()/gnostr/thumbs/` (flatpak-correct by
  construction, same precedent as `_youtube_cache_dir`).
* File: `sha256(url).hexdigest()[:16] + ".jpg"`, written atomically
  (`tmp` + `os.replace`).
* Caps: **256 files AND 8 MB** (whichever first); mtime-LRU sweep at startup
  and every 32 writes (listdir once per sweep — cheap, mirrors `_YT_KEEP`
  doctrine). Typical mqdefault ≈ 15–25 KB → full cache typically 4–6 MB.
* Negative cache: in-memory bounded set (512, FIFO) — a failed URL is not
  retried this session (scrolling must not re-hit broken thumbnails).

### §6.2 Fetch path (reuses ImageLoader machinery, adds disk tier)

`LinkCard` requests its thumb via `ImageLoader` (extended):

1. memory LRU hit → done (existing `_cache`, 64 textures);
2. disk hit → worker thread reads file + `Gdk.Texture.new_from_filename`
   (1–3 ms on aarch64 — off main thread) → `GLib.idle_add` swap;
3. miss → network GET via the existing proxy-aware opener
   (`proxy_opener()` — honors the app's SOCKS5), **10 s timeout, 512 KB
   response cap** (abort if larger), write disk file, then same swap path.
4. any failure → negative-cache the URL; card keeps the icon placeholder
   (failure-tolerant degrade, requirement 4).

Concurrency stays bounded by the shared `ThreadPoolExecutor(6)`
(renderer.py:1384) + existing single-flight dedup — thumbnails, avatars and
post images share the same 6-worker pool; no new pool.

### §6.3 Lazy near-viewport gate (`ThumbScheduler`)

* Cards register with a per-scrolled-window scheduler on construction.
* Sweep fires on `vadjustment::value-changed` **debounced 150 ms** (the
  `SCROLL_SETTLE_MS` settle pattern, feed_view.py:199) — **zero fetches
  during scroll**, only after the finger stops.
* Visibility test = `translate_coordinates(scrolled)` intersection with the
  viewport rect **± 1 viewport height margin** (VideoPlayer.scan_viewport
  pattern, renderer.py:2670) — prefetches one screen ahead/behind, nothing
  further.
* Article reader: one sweep on map (page is short; still never blocks open).
* Zero viewport shift: the 120×68 slot is fixed-size from frame one
  (feed-hydration-v2 doctrine) — texture arrival swaps pixels, never moves
  text.

### §6.4 Budget statement (requirement 4)

| resource | bound |
|---|---|
| render-time network | **0 requests** (fetch only via settle sweep) |
| network per thumb | ≤ 1 GET / session (mem + disk + single-flight + negative cache) |
| RAM | shared ImageLoader LRU ≤ 64 textures; mqdefault texture 320×180×4 = 230,400 B → LRU ceiling ≈ 14.4 MB for ALL images incl. thumbs |
| disk | ≤ 256 files / 8 MB, mtime-LRU |
| response cap | 512 KB, 10 s timeout |
| main-thread work per thumb | widget build (label + fixed slot) + final swap only; decode on worker |
| scroll behavior | no fetch during scroll; no reflow on arrival; ScrollGate cooldown already swallows swipe-vs-tap |

Acceptance: headless `test_thumb_cache.py` (write/hit/evict/negative-cache
vectors with a temp dir + fake fetcher); gtk_real: placeholder present
before load, texture swapped after fake fetch, offline run degrades to
plain card with no error UI; scheduler sweep fires only after settle
(unit-test the debounce headless like `test_scroll_gate.py`).

---

## §7 Slice E — feed integration + inline-cost verdict

`renderer.py render()` else-branch (`:720`):

```python
meta = linkmeta.classify(clean_part)
if meta is not None and meta.service != "generic":
    self._add_link_card(box, clean_part, meta)   # LinkCard, ScrollGate-gated tap
else:
    self._add_link(box, clean_part)              # unchanged
```

* Tap gating reuses `_activation_gated` (renderer.py:520) so the
  swipe-vs-tap cooldown applies to cards in the feed (issue #18/#22).
* `audio_file` kind is checked after `is_image_url`/`is_video_url` so
  existing promotion wins.
* **Verdict on requirement 5 (measure, don't assume):** the recognizer runs
  inline in the feed. Justification: the feed *already* runs `LINK_REGEX`
  finditer + per-link widget construction for every link
  (`_add_link` builds a label + markup today); `classify()` adds one host
  dict lookup (≤ 5 µs, asserted in slice A's perf vector) and replaces one
  label with one box+3 labels + one fixed 120×68 slot. Feed cards render
  collapsed content (`collapse.py:26` DEFAULT_COLLAPSE_CHARS=500, applied at
  post_widget.py:64) and `safe_truncate`
  never cuts URLs mid-URL (collapse.py:11–13), so no half-URL risk.
  Slice E adds a perf test: render 200 mixed notes with the branch vs
  without; assert delta < 10% on desktop CI. **The budget stated in that
  sentence was falsified on real widgets by slice E and is restated, with
  measurements, in §7.4.**

Acceptance: link-only note (`https://pocketcasts.com/...`) renders a card
in the feed; generic link unchanged; perf delta asserted; existing
image/video/YouTube-player promotion tests untouched (test_video_gating.py
green).

### §7.4 Perf budget (restated 2026-12-30 — supersedes the single "< 10 %" sentence above)

Slice E measured the requirement-5 verdict two ways. The tier-1 mock-CI gate
passes (~4.9 %), but the **real-widget reading of the original sentence is
falsified**: ≤ 10 % holds only below ~3 % card density. Restated below so the
budget is falsifiable per widget change instead of per feed sample.

Measured on the reference desktop (GTK 4.20, xvfb, 200 notes, min-of-7; two
independent runs on 2026-12-30 — slice E's
`tests/test_feed_link_card_gtk_real.py` and the spec-owner density probe on
card t_2b5c43cf):

| quantity | measured | note |
|---|---|---|
| `classify()` per URL | 3.8 – 4.7 µs | inside the ≤ 5 µs budget, < 25 % margin |
| `LinkCard` construction | 185 – 191 µs | includes its own `classify()` call |
| the link label it replaces | 14 – 18 µs | `_add_link`'s `<a>` label |
| **net added cost per card-bearing note** | **128 – 172 µs (≈ 145 µs)** | flat across 0.5 %–60 % density → additive, not superlinear |
| relative feed-render delta | 7.2 % @2 %, 10.2 % @3 %, 14.0 % @5 %, 28 % @10 %, 49 % @20 % | break-even for 10 % measured 3.0 % (probe) / 3.5 % (slice-E harness) |

The delta is `density × ~145 µs ÷ baseline per-note cost`. A bare percentage
is the wrong shape for this: the same widget cost reads as 14 % or 3 %
depending on how wordy the sample's notes are, so a % gate can be broken by
the *sample* changing while a card doubles in weight unnoticed. The budget is
therefore three clauses:

* **B1 — recognizer (unchanged).** `classify()` ≤ 5 µs/URL, asserted by
  slice A's perf vector (< 5 ms/1000).
* **B2 — per-card construction (normative for every later slice).** Added
  render cost per card-bearing note ≤ **250 µs** on the reference desktop,
  measured as `(T_branch_on − T_branch_off) / n_cards` in the gtk_real
  harness. Measured 145 µs → ~1.7× headroom. Density-independent: it cannot
  be passed by a sparse sample nor broken by one.
* **B3 — feed-render relative gate at reference density.** At card density
  ≤ **2.5 %** (≤ 5 card-bearing notes per 200-note page), real-widget feed
  render is **< 10 %** slower than the same notes rendered without the
  branch. Above the reference density the allowance scales linearly with
  density (≈ 4 %/point of density) and stays bounded by B2 — a heavier card
  must be caught by B2, never by a sparser feed sample.
* **B4 — tier-1 CI gate (unchanged).** mock-gi 200-note render delta < 10 %
  (measured ~4.9 %). Kept as the cheap always-on tripwire; mock widgets cost
  ~0, so it measures `classify()` + branch dispatch only and is **not**
  evidence about real widget cost.

Interim machine-check: slice E's gtk_real envelope (`< 75 %` added render at
60 % card density; measured 62.2 % on the reference desktop) is the shipped
guard until a B2 assertion exists in-tree. Adding that assertion is a
follow-up card, **not** a rework of slice E.

**Sanctioned lever if real feeds run denser than the reference density**
(deferred, NOT v1): viewport-deferred card construction — reuse slice D's
`ThumbScheduler` visibility window (viewport ± 1 viewport height, 150 ms
settle) to build the fixed 120×68 placeholder at render time and swap the
full card in on the settle sweep. The zero-shift doctrine holds because the
slot is fixed from frame one (§6.3). Prerequisite: the feed-density audit
(open Q6) — there is no real-feed density evidence yet (the desktop and phone
databases sampled on 2026-12-30 hold 0 events).

**Slice F constraint:** oEmbed metadata must add zero per-card work on the
render path (fetch only in the settle sweep, §6.4), and any added label must
keep the card inside B2's 250 µs.

**Not licensed by this restatement:** no relaxation of B1/B4, and no
card-shape regression — trimming the card (Button + Box + 3 labels + icon)
has < 40 µs of measured headroom and cannot reach the label's 14–18 µs
without abandoning the §5.2 design, which is slice C's contract.

---

## §8 Slice F — backlog: oEmbed titles (NOT in v1)

`https://www.youtube.com/oembed?url=…&format=json`, SoundCloud and Bandcamp
oEmbed; disk-cached JSON beside the thumb, same fail-soft budget, fetched
only in the settle sweep. Apple Podcasts has no oEmbed → stays pretty-URL.
Blocked on open Q1 (Spotify endpoint verification). Titles from oEmbed must
be markup-escaped before hitting labels.

---

## §9 Slicing for code-cat (~1 h cards)

| card | scope | acceptance gate |
|---|---|---|
| **LFLINKS-A** | `util/linkmeta.py` + `tests/test_linkmeta.py` | §0 + §3.2 vectors green; perf vector < 5 ms/1000 |
| **LFLINKS-B** | `markup.linkify_to_pango` + reader PROSE wiring + activate-link + tests | §4 vectors; test_markup green; gtk_real click |
| **LFLINKS-C** | blocks LINK kind + `ui/link_card.py` (icon-only, placeholder slot) + `_build_blocks` + CSS + tests | §5.3; G13/collapse checks green |
| **LFLINKS-D** | `util/thumb_cache.py` + ImageLoader disk tier + ThumbScheduler + thumb in LinkCard + tests | §6.4; offline degrade proven |
| **LFLINKS-E** | feed else-branch + gate + perf test | §7; §7.4 B1 + B4 + the gtk_real envelope; video gating tests green |
| **LFLINKS-E2** (follow-up, post-merge) | gtk_real assertion for §7.4 B2 (per-card ≤ 250 µs) + the Q6 feed-density audit against a live feed | §7.4 B2 measured in-tree; audit number recorded in this spec |
| **LFLINKS-F** | oEmbed titles (backlog) | after Q1 verified |

Order: A → B → C → D → E. B and C are independent after A; D depends on C;
E depends on A+C.

## §10 Explicit non-goals

In-app players (existing GStreamer path unchanged); generic-link cards
(Q2); link previews requiring page HTML fetch (no WebKit, no HTML parser);
NIP-94/imeta-based media (orthogonal, media-pipeline-v1); relay-side or
event-schema changes — **none needed**: this is a pure client render-layer
feature over existing kind-1/30023 content.
