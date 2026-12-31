# settings-ux-v1 — Settings/About UX audit: logical grouping (mobile-first)

- **spec_id:** settings-ux-v1
- **task:** t_7ce35bee (SETUX)
- **status:** SPEC ONLY — no product code. Implementation card is cut from §7 after spider-man sign-off.
- **target:** gnostr on Librem 5 (720×720 portrait, phone form factor), desktop secondary.
- **baseline:** main @ 408c552 (post #324/#325). All line numbers below verified against this tree.
- **audit source of truth:** `src/gnostr/dialogs.py` (`RelayPreferencesWindow`), `src/gnostr/ui/onboarding.py`, `src/gnostr/ui/welcome.py`, `src/gnostr/ui/muted_list_view.py`, `src/gnostr/shield_settings.py`, `src/gnostr/keyword_filter.py`.

---

## 1. Current structure (verified inventory)

`RelayPreferencesWindow` is a modal `Adw.PreferencesWindow` (title "Settings") with
**five** pages in `PAGE_IDS = ("account", "relays", "media", "wallet", "network")`
plus a **sixth page added but not registered**: `content_filters_page` (PR #260,
`dialogs.py:1682`) is `self.add(page)`-ed at `:1694` but absent from `PAGE_IDS`, so
it is invisible to last-used-page persistence (`:238`, `:252`) and to any
page-id lookup. The class docstring still says "Four pages" (`:182`) — stale twice over.

### 1.1 Account page (`avatar-default-symbolic`)

| Group | Row(s) | Kind |
|---|---|---|
| Sync (`:262`) | "Import from Profile" (`:265`) | ActionRow → imports relay config (kind-10002) from the profile; toast `import_relays_toast` |
| Key Backup (`:271`) | "Key backup" (health + backup action), "Ignore backup warning" | ActionRow + SwitchRow |
| Welcome (`:363`) | "Re-run welcome", "About your account" (reveal) | 2× activatable ActionRows |
| About (`:308`) | "About gnostr", subtitle = `app_version()` → opens `Adw.AboutDialog` | ActionRow |

### 1.2 Relays page (`network-server-symbolic`, title via vocab `relays_page_title`)

| Group | Rows |
|---|---|
| Relays (`:408`) | "Add New Relay" entry+button; one `ExpanderRow` per relay (`_build_relay_row`, `:667`: role badges, read/write, remove) |
| Conflict group | hidden until RELAYCFG-R5 conflict |
| Suggested search relays | search-seed suggestions |
| Relay Activity | collapsed-by-default log (tux Q2) |

### 1.3 Media page (`image-x-generic-symbolic`)

| Group | Rows |
|---|---|
| Uploads (`:986`) | Backend combo, Server URL, Max file size (MB) SpinRow, Save row |
| Feed display (`:1034`) | "Collapse posts after (characters)" SpinRow, Save row |

### 1.4 Wallet page (`preferences-other-symbolic`)

| Group | Rows |
|---|---|
| Wallet (`:1072`) | NWC connection URI (PasswordEntryRow), Connection label, Zap budget SpinRow, Connection status, Save row |
| Received (`:1150`) | received-zaps rows / empty placeholder |

### 1.5 Network page (`network-vpn-symbolic`) — nine groups, four unrelated domains

| Group | Rows | Domain |
|---|---|---|
| Proxy (`:1436`) | Enable, host, port, remote-DNS switch, Save | transport |
| Tor &amp; Privacy (`:1367`) | "Tor setup guide" ActionRow (tor is externally managed) | transport/privacy |
| Trust Shield (experimental) (`:1499`) | Enable switch, "Bot guard" switch | **content moderation** |
| Community Shield (experimental) (`:1620`) | Enable switch, "Add a shared mute set" entry + coordinate row | **content moderation** |
| Muting (`:2243`) | muted-users count row + "Manage" (pushes `MutedListView` on main window) | **content moderation** |
| Global feed filters (`:1906`) | "Hide muted posts", "Hide content warnings", "Hide machine-generated posts" switches; **"Feed ranking" ComboRow** (5 algorithms) | **content moderation** + display (ranking is NOT a filter) |
| Friend lists (experimental) (`:2123`) | Enable switch, expander of applied friend mute-lists | **content moderation** |
| Advanced (`:2288`) | "Show technical names" switch (npub vs petname display vocab) | display |

### 1.6 Content filters page (PR #260, `:1682`, **unregistered**)

| Group | Rows |
|---|---|
| Filter presets (`:1697`) | one SwitchRow per curated preset + B4 word-budget notice |
| My muted words (`:1728`) | word listbox, "Add a muted word" entry, §3.4 short-word warning, meter |
| Shared filter lists (`:1759`) | npub entry + add, filter-list coordinate entry + add |

### 1.7 Filter/mute-adjacent controls outside the settings window

- Profile-view mute pill (per-author mute action — an *action*, stays in profile view).
- `MutedListView` (`ui/muted_list_view.py`): pushed page on `content_nav`, reached via
  Settings → Network → Muting → Manage (window → page → row → button = 3 interactions
  before leaving the settings window).
- Community-shield state (`shield_settings.py` kv), kind-10000 mute list, subscribed
  filter-list coordinates — data surfaces already reachable from §1.5/§1.6 rows.
- First-run: `ui/onboarding.py` has **no** filter entry (removed by curator-key-ops-v1
  §1; first-run defaults applied silently at login; its docstring: "Settings → Content
  filters is the only toggle surface"). `ui/welcome.py` W3 calm-feed teaser is copy-only.
- No relay-level mute/block control exists in the tree (checked: no "block relay"
  affordance; per-relay ExpanderRow offers read/write/remove only). Nothing to fold.

### 1.8 Version source (VER-SYNC #257, commit 52ecc6b)

No `VERSION` file in the repo tree; `scripts/deploy_gnostr.sh` stamps it
(`git describe --tags --always --dirty`) before every lab build and meson installs it
to `share/gnostr/VERSION` when present. `app_version()` reads the stamped value; the
About row subtitle (`:311`) is its only display. The spec keeps this chain untouched.

---

## 2. Audit findings

| # | Finding | Severity |
|---|---|---|
| F1 | **Content filters is a ghost page**: added but missing from `PAGE_IDS` → no last-used persistence, stale "Four pages" docstring. James's "right pattern" is currently half-wired. | high |
| F2 | **Mute/filter controls are scattered across 4 locations**: the filters page (presets/words/lists), Network page (Muting, Global feed filters, Trust Shield, Community Shield, Friend lists), and the main-window mute pill/list. Violates the stated direction that Content filters must contain ALL mute/filter settings. | high |
| F3 | **About is mixed into Account** (group `:308` sits between Welcome and the page end; the task brief calls the current surface "About/Settings mixes them"). No dedicated About page exists. | high |
| F4 | **"Import from Profile" is under Account → "Sync"** but it imports *relay* configuration (kind-10002). Sync and relay settings belong together (James). | med |
| F5 | **Network page is a junk drawer**: 9 groups spanning transport (Proxy, Tor), moderation (5 groups), and display vocab (Advanced). No mental model for a first-time user. | high |
| F6 | **"Feed ranking" ComboRow lives inside "Global feed filters"** — ranking is sort/display, not filtering. Misfiled. | med |
| F7 | **"Show technical names" (Advanced)** is a display-vocabulary toggle parked on the Network page. | low |
| F8 | **"Collapse posts after" (Feed display)** is a display setting parked on the Media (upload) page. | low |
| F9 | Muted-users management requires leaving the settings window (Manage → `content_nav` push) — acceptable, but the entry row must sit in the consolidated Content filters page so the path is ≤2 taps to the row. | low |
| F10 | Page titles inconsistent: "Relays" via vocab, others hardcoded; Media page titled "Media" but holds no display settings after F8's sibling moves (see §3). | low |

---

## 3. Target page tree

Eight pages, one column, page → group → row only (max 2 levels of chrome).
Page order = switcher order (thumb-reach: identity + moderation first, static info last):

```text
AdwPreferencesWindow "Settings"
├── 1. Account          (avatar-default-symbolic)
│   ├── Key Backup            [Key backup · Ignore backup warning]
│   └── Welcome               [Re-run welcome · About your account]
├── 2. Content filters  (edit-clear-all-symbolic)   ← consolidated moderation hub
│   ├── Filter presets        [preset SwitchRows + word-budget notice]   (from #260)
│   ├── My muted words        [word list · add-word entry · warning · meter]  (from #260)
│   ├── Shared filter lists   [npub add · coordinate add]                (from #260)
│   ├── Muted users           [count row + Manage]                       (from Network)
│   ├── Global feed filters   [Hide muted posts · Hide content warnings · Hide machine-generated posts]  (from Network)
│   ├── Trust Shield (exp.)   [Enable · Bot guard]                       (from Network)
│   ├── Community Shield (exp.) [Enable · Add a shared mute set]         (from Network)
│   └── Friend lists (exp.)   [Enable · applied-lists expander]          (from Network)
├── 3. Relays & sync    (network-server-symbolic)
│   ├── Relays                [Add New Relay · per-relay expanders · conflict group]
│   ├── Sync                  [Import from Profile]                      (moved from Account)
│   ├── Suggested search relays
│   └── Relay Activity        (collapsed)
├── 4. Media            (image-x-generic-symbolic)
│   └── Uploads               [Backend · Server URL · Max file size · Save]
├── 5. Display          (preferences-other-symbolic → reuse image-x-generic? NO: "display-keyboard-symbolic" preferred, fallback "preferences-desktop-display-symbolic")
│   └── Feed display          [Collapse posts after · Feed ranking · Show technical names]  (absorbs Media's Feed display group + Network's Advanced group)
├── 6. Wallet           (preferences-other-symbolic)
│   ├── Wallet                [NWC URI · label · zap budget · status · Save]
│   └── Received              [received-zaps rows]
├── 7. Network & privacy (network-vpn-symbolic)
│   ├── Proxy                 [Enable · host · port · remote-DNS · Save]   (unchanged)
│   └── Tor &amp; Privacy           [Tor setup guide]                          (unchanged)
└── 8. About            (help-about-symbolic)   ← NEW, nothing functional
    ├── About gnostr          [subtitle = app_version() → Adw.AboutDialog]  (moved from Account)
    ├── License               [Adw.AboutDialog license section / license text]
    └── Project links         [source repo URL row]
```

Rules encoded above:

- **R1** Every mute/filter control lives under page 2 (Content filters). Exceptions,
  explicitly: the profile-view mute *pill* (an action on content, not a setting) and
  `MutedListView` (the manager page the Muted users row pushes to — entry row stays in
  page 2, list remains a main-window surface; no regression).
- **R2** Sync and relays share one page (page 3). "Import from Profile" moves there.
- **R3** About is a standalone page: version, licenses, project links — **zero
  functional rows** (no toggles, no actions that mutate state; opening the repo URL and
  the AboutDialog are read-only launches).
- **R4** Display settings (collapse chars, feed ranking, technical names) form one page.
- **R5** `PAGE_IDS` becomes
  `("account", "filters", "relays", "media", "display", "wallet", "network", "about")`
  (8 pages). Redistributing Network's nine groups leaves Proxy + Tor &amp; Privacy;
  dissolving the page would orphan transport settings into Account (wrong domain) and
  churn persistence ids for no user gain, so a slim **Network & privacy** page is kept
  (title change only; Proxy and Tor groups unchanged). The "Display" page (new) holds
  the Feed display group moved from Media plus the single Advanced-group row; the
  Advanced group is dissolved with its row absorbed (no orphan).

Icon for Display: `display-keyboard-symbolic` if present in the icon theme, else
`preferences-desktop-display-symbolic`; implementer picks whichever resolves on the
Librem 5 adwaita-icon-theme and pins it in the card.

---

## 4. Migration table (setting → current → target → rationale)

| Setting / row | Current location | Target location | Rationale |
|---|---|---|---|
| Filter presets | Content filters page (ghost) | Content filters page (registered) | F1: register the page; James's anchor pattern |
| My muted words | Content filters page (ghost) | Content filters page | same |
| Shared filter lists | Content filters page (ghost) | Content filters page | same |
| Muted users (count + Manage) | Network → Muting | Content filters → Muted users | F2: fold all mute settings under one hub |
| Hide muted posts | Network → Global feed filters | Content filters → Global feed filters | F2 |
| Hide content warnings | Network → Global feed filters | Content filters → Global feed filters | F2 |
| Hide machine-generated posts | Network → Global feed filters | Content filters → Global feed filters | F2 |
| Trust Shield enable + Bot guard | Network → Trust Shield | Content filters → Trust Shield | F2: moderation toggle |
| Community Shield enable + shared mute set | Network → Community Shield | Content filters → Community Shield | F2: James named community-shield state explicitly |
| Friend lists enable + expander | Network → Friend lists | Content filters → Friend lists | F2: friends' mute lists are a filter source |
| Feed ranking | Network → Global feed filters | **Display → Feed display** | F6: ranking is sort/display, not filtering |
| Show technical names | Network → Advanced | **Display → Feed display** | F7: display-vocabulary toggle; Advanced group dissolved |
| Collapse posts after (chars) | Media → Feed display | **Display → Feed display** | F8: display setting off the upload page |
| Import from Profile | Account → Sync | **Relays & sync → Sync** | F4/R2: it syncs relay config (kind-10002) |
| Add New Relay + per-relay rows + conflicts + suggested relays + Relay Activity | Relays | Relays & sync (unchanged rows) | R2: page renamed, contents stable |
| Key backup / Ignore backup warning | Account → Key Backup | Account (unchanged) | identity/security, correct home |
| Re-run welcome / About your account | Account → Welcome | Account (unchanged) | onboarding actions, correct home |
| About gnostr (version row) | Account → About group | **About page** | F3/R3: dedicated About page |
| License / project links | (inside Adw.AboutDialog only) | **About page rows** | R3: About must contain version, licenses, project links |
| NWC URI / label / zap budget / status / Save; Received zaps | Wallet | Wallet (unchanged) | coherent |
| Upload backend / URL / max size / Save | Media → Uploads | Media → Uploads (unchanged) | page keeps upload-only scope |
| Proxy group (enable/host/port/DNS/Save) | Network | Network & privacy (unchanged) | transport |
| Tor setup guide | Network | Network & privacy (unchanged) | transport/privacy |
| Profile-view mute pill | profile view | **unchanged** | content action, not a setting (R1) |
| MutedListView | main-window `content_nav` page | **unchanged** | manager surface; reached from Content filters → Muted users → Manage |

**Orphan check:** every row in §1 has exactly one target; zero rows dropped; zero
duplicates. The two groups dissolved (Network's "Advanced", Media's "Feed display"
container) leave no row behind.

---

## 5. Mobile constraints & libadwaita conventions

- **M1** One column, page → group → row only. No page-inside-page, no nested
  `AdwPreferencesGroup`. `MutedListView` stays a main-window pushed page (existing
  pattern, `FollowsList` grammar) — not a settings-internal stack.
- **M2** Thumb reach: the two highest-frequency pages (Account, Content filters) sit at
  switcher positions 1–2; static/info pages (About) last. On the Librem 5 the
  `AdwViewSwitcher` renders at the bottom edge — keep page count ≤ 8 (we land at 8;
  if the switcher wraps awkwardly at 720px, the fallback is merging Display into
  Account as a third group — flagged in open questions, not decided here).
- **M3** All controls are existing libadwaita row types (`SwitchRow`, `ActionRow`,
  `EntryRow`, `PasswordEntryRow`, `SpinRow`, `ComboRow`, `ExpanderRow`). No new widget
  classes, no custom dialogs introduced by this reorganization.
- **M4** `AdwPreferencesWindow` shell unchanged (modal, transient-for parent).
  Sub-dialogs (RelayConfigDialog, key backup, shield rules, `Adw.AboutDialog`) keep
  their current presentation; the reorg moves rows, not dialog plumbing.
- **M5** Touch targets ≥ 48×48px: row-based layout already satisfies this; the switcher
  icon pages are ≥ 48px by libadwaita default. No row may be converted to a smaller
  inline control.
- **M6** Persisted page id is a string key (`client.set_settings_page`); adding
  `filters`/`display`/`about` and renaming pages does **not** migrate stored ids —
  old ids (`media`, `network`, `wallet`, `relays`, `account`) remain valid except
  none are removed. `media`/`wallet`/`network`/`relays`/`account` keep their ids;
  `relays` page title changes to "Relays & sync" (title ≠ id). No persistence migration
  needed.
- **M7** Group titles containing `&` must stay Pango-escaped (`Tor &amp; Privacy`,
  existing comment at `:1368`). "Relays & sync" title must use `&amp;` or the word
  "and".

---

## 6. First-run wizard consistency

- `ui/onboarding.py` currently exposes **no** filter controls (curator-key-ops-v1 §1
  removed the page; defaults apply silently; docstring declares Settings → Content
  filters the only toggle surface). **The implementation must not re-add any filter
  entry to the wizard.** The consolidated Content filters page inherits that contract.
- `ui/welcome.py` W3 calm-feed teaser is copy-only (spec §3 W3, hard out of scope) —
  untouched.
- If a future card re-introduces wizard filter steps, they must mirror the page-2 group
  order (presets → words → lists) — recorded here so the invariant is visible.

---

## 7. Acceptance criteria (for the implementation card)

1. **≤ 2 taps:** every setting row is reachable with at most one page-switch tap + one
   row tap from the Settings root. Verified by enumerating `PAGE_IDS` × groups × rows
   against the §4 table.
2. **Zero orphaned settings:** the §4 table is exhaustive over the §1 inventory; a
   diff of `PreferencesGroup` titles + row titles before/after shows every old string
   mapped (moved or renamed per table) and no new unlisted row.
3. **About page:** contains version (via `app_version()` / stamped VERSION, #257 chain
   untouched), licenses, project links; contains **no** functional rows (no switches,
   no state-mutating actions; read-only launches only).
4. **Content filters completeness:** a grep of the settings module for mute/filter
   affordances (`mute`, `filter`, `shield`, `hide`, `block`) returns rows that are all
   under page 2, except the two sanctioned exceptions (profile pill = outside settings;
   MutedListView = manager page).
5. **Sync+relays together:** "Import from Profile" row lives on the relays page; no
   "Sync" group remains on Account.
6. **PAGE_IDS** equals `("account", "filters", "relays", "media", "display", "wallet",
   "network", "about")`; last-used-page persistence round-trips for all 8 ids; stale
   "Four pages" docstring corrected.
7. **House style:** pytest under xvfb passes; black/isort/flake8 (120 cols) clean;
   Pango-escaped group titles (M7).
8. **No behavior change:** every moved row keeps its existing callback/store wiring;
   this is a layout-only refactor (the card may add tests, must not alter semantics).

## 8. Deterministic test vectors

- **TV1:** `RelayPreferencesWindow.PAGE_IDS == ("account", "filters", "relays", "media", "display", "wallet", "network", "about")` (exact tuple assert).
- **TV2:** persistence round-trip: for each id in PAGE_IDS, `set_visible_page(page_by_id(id))` → close → reopen → `get_visible_page()` resolves to the same page (8 asserts).
- **TV3:** orphan scan (headless, xvfb): instantiate the window, walk
  `page.get_groups()` → `group.get_rows()`, collect `(page.title, group.title, row.title)`;
  assert the set equals the §4 target column exactly (golden list embedded in the test).
- **TV4:** About purity: on the About page, every row is an `Adw.ActionRow` (no
  `SwitchRow`/`SpinRow`/`ComboRow`/`EntryRow`), and the page contains a row whose
  subtitle equals `app_version()`.
- **TV5:** Content-filters completeness: no `Adw.SwitchRow` whose title matches
  `r"(?i)mute|shield|hide|filter|bot guard"` exists outside the Content filters page
  (regex over the TV3 walk).

## 9. Open questions (must be resolved before the impl card is cut)

- **OQ1 (M2 fallback):** if the 8-page switcher wraps badly at 720×720 on the actual
  device, do we merge Display into Account (third group) or drop to 7 pages some other
  way? Needs a device screenshot check during impl; spec default = keep 8 pages.
- **OQ2:** Display page icon resolution on Librem 5 (`display-keyboard-symbolic` vs
  `preferences-desktop-display-symbolic`) — verify against the shipped icon theme.
- **OQ3:** "Relays & sync" title — Pango-safe rendering confirmed ("&amp;" or "and");
  vocab key `relays_page_title` currently drives the old title; card must update the
  vocab string, not hardcode.

## 10. Explicitly not in scope

- No new settings, no new filter semantics, no relay-level mute/block feature
  (none exists today — inventing one here would be scope creep).
- No changes to `MutedListView`, profile mute pill, keyword store, shield kv, or the
  VERSION stamping chain.
- No onboarding/wizard changes (§6 is a constraint, not a work item).
- No product code in this PR — spec only.
