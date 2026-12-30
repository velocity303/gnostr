# LFCompose v1 — in-app long-form compose: 30023 editor + NIP-37 draft save/edit

**SPEC** for code-cat. Gitea issue VelocityNet/gnostr#284. Audited against
`main @ 6a3480a` — every reuse claim below was read at the cited line before
shipping. One card-body claim is **wrong** and is corrected in §2.1.

```json
{
  "spec_id": "lfcompose-v1",
  "domain": "nostr",
  "claim": "In-app long-form compose needs exactly one new client publish path (save_draft) and one new window (ArticleComposeWindow); publish, supersede, decrypt, list, and editor-widget machinery already exists on main and is reused unchanged.",
  "citations": ["NIP-01", "NIP-23", "NIP-33", "NIP-37", "NIP-44", "NIP-96", "BIP-340"],
  "code_contract": {
    "api_or_abi": [
      "longform.build_draft_wrap(title: str, slug: str, body: str, t_tags: list[str], self_pubkey: str, self_privkey: str) -> dict | None   # unsigned 31234 wrap template",
      "longform.build_article_template(title: str, slug: str, body: str, t_tags: list[str], self_pubkey: str, image: str = \"\") -> dict   # unsigned 30023",
      "longform.slugify(title: str) -> str",
      "client.save_draft(event: dict, old_wrap_id: str = \"\") -> bool   # sign-once + fan-out + kind-5 supersede of old wrap",
      "client.publish_draft_article(event, wrap_id=\"\") -> bool   # EXISTING (client.py:6961) — 'Publish now' reuses it verbatim"
    ],
    "test_vectors": ["see §7 — V1..V7, generated against shipped longform.py/nip44.py, all assertions pass locally"],
    "standardness_vs_consensus": "NIP-37's text names NIP-04 for draft encryption; our shipped read path is NIP-44-only (longform.py:484-487). We write NIP-44 (§2.1). 31234 is in the parameterized-replaceable range, so NIP-33 (pubkey,kind,d) replacement is normative relay behavior we exploit for draft edits."
  },
  "open_questions": [
    "Should the Articles page header also get a 'Write' button in v1, or is DraftsPage-only enough? (spec default: Drafts-only)",
    "Preview renderer: extract ArticleReaderPage._build_blocks into a shared helper vs. embed a hidden reader — code-cat's call, extraction preferred",
    "NIP-04 read-fallback for foreign clients' drafts: deferred; add only if interop demand appears"
  ]
}
```

---

## 1. Reuse audit (verified line-by-line against main @ 6a3480a)

| Asset | Location | Verdict |
|---|---|---|
| `parse_draft_event` — decrypts 31234 wraps, **NIP-44 self↔self** (`nip44.get_conversation_key(priv, author)` + `nip44.decrypt`, lines 484–487); handles nevent-pointer wraps, legacy 30024, expiration drop, empty-content deletion signal | `src/gnostr/longform.py:445` | reuse as-is; it is also the spec's format oracle for §3.1 |
| `build_article_from_draft(entry, pubkey)` — unsigned 30023 template, d from `draft_d()`, `published_at` stamped now, extra tags preserved, never signs | `longform.py:560` | reuse for Publish-from-draft |
| `client.publish_draft_article(event, wrap_id="")` — signs once (local inline / Bunker on worker), fans to `draft_target_relays(wrap_id)`, kind-5 supersedes the wrap after acceptance, `False` iff nothing dispatched | `client.py:6961` | **reuse verbatim for "Publish now"** — `wrap_id=""` makes supersede a no-op (`build_draft_deletion` returns `None` on empty id, `longform.py:609`) |
| `client.draft_target_relays` (wrap-proven relays ∪ write-role), `delete_draft`, `fetch_drafts`, `_supersede_draft` | `client.py:6942/7044/6916/7024` | reuse; `save_draft` chains through the same supersede helper |
| NIP-44 self-ECDH app-data channel (kind 30078, local-key-only rule: "remote signers never hand us keys") | `src/gnostr/appdata.py` | precedent for §2.2 gate |
| `RichComposeBox` — Gtk.TextView + markdown marker bar + NIP-96/Blossom attach via `uploader.upload_file(path, sign_fn)` + `media_tags()` (NIP-92) | `src/gnostr/ui/compose_box.py:70` | reuse as the body editor widget |
| `ComposeWindow` — house window idiom: `Adw.Window`, transient+modal, 640×480 min, header pill button, `on_post_callback` → main | `src/gnostr/dialogs.py:2396` | pattern for `ArticleComposeWindow` |
| `DraftsPage` — header w/ Refresh, `Adw.ActionRow` cluster View/Publish/Delete, `_toast` via `main_window.add_toast`, deadline+retry | `src/gnostr/ui/articles_page.py:1252+` | add "New Draft" header button + "Edit" row button |
| `nip44.py` — pure-Python NIP-44 v2 (`get_conversation_key`, `encrypt(plaintext, key, nonce=None)` — random nonce per call), `decrypt` | `src/gnostr/nip44.py:90/278/291` | reuse; no new crypto |
| `db.get_event_by_a(kind, pubkey, d_tag)` | `src/gnostr/database.py:1525` | d-collision check (§5.5) |
| `client.my_privkey` — the privkey source the drafts read path already uses | `client.py:7450` | gate + encryption key source |

**Not present, confirmed absent:** any NIP-04 impl outside `wallet/nip04.py`
(NWC-only); any offline write queue (`outbox.py` is the NIP-65 read model);
any slugify helper.

## 2. Key decisions

### 2.1 NIP-44, not NIP-04 (corrects the card body)
The card says "NIP-37 31234 NIP-04-to-self". The shipped read path
(`parse_draft_event`, longform.py:484–487) decrypts wraps with the **NIP-44
self↔self conversation key** and has no NIP-04 branch. Writing NIP-04 wraps
would make our own Drafts list unable to decrypt our own drafts. NIP-37's
spec text historically names NIP-04 (standardness), but the binding
constraint is our own read path (consensus here is local): **write NIP-44**.
Foreign NIP-04 drafts remain unreadable — same as today, no regression;
read-fallback deferred (§9).

### 2.2 Local-key gate (Bunker constraint)
NIP-44 encryption requires the local secret key — same wall as the appdata
mirror ("local-key sessions only; remote signers never hand us keys").
Therefore:
- `build_draft_wrap` returns `None` when `self_privkey` is empty.
- UI: with a Bunker backend, "New Draft" and "Edit" are hidden (or disabled
  with tooltip "Drafts need a local key — publishing still works").
- "Publish now" works under Bunker: signing goes through
  `publish_draft_article`'s existing local-inline / Bunker-worker split.

### 2.3 d-tag continuity is the draft identity
`wrap d == inner d == article slug`. 31234 is parameterized-replaceable
(NIP-33), so relays dedupe by (pubkey, kind, d): editing = publish a new wrap
with the **same d**, then kind-5-delete the old wrap id after acceptance
(belt-and-suspenders for relays that kept both; reuses `_supersede_draft`).
Publishing from an edited draft passes the old `wrap_id` into the existing
`publish_draft_article` → wrap cleanup is free.

### 2.4 No expiration tag on draft wraps
`parse_draft_event` drops expired wraps (longform.py:474); NIP-37 does not
require `expiration`; drafts must not silently vanish. Omit it.

### 2.5 Offline compose is out of scope
No write queue exists. On save/publish failure: toast + editor stays open
(content is never lost). No background retry.

## 3. Event contracts

### 3.1 Draft wrap (unsigned template; client layer signs)
```
kind: 31234
created_at: now
pubkey: self
tags: [["p", self], ["k", "30023"], ["d", slug]]
content: nip44.encrypt(json.dumps(inner), conv_self_self)
```
`inner` = unsigned NIP-37 draft event (the exact shape §7 V2 pins):
```
{"kind":30023,"created_at":<now>,"pubkey":<self>,
 "tags":[["d",slug],["title",title],["t",t1],...],
 "content":<markdown body>}
```
- `conv_self_self = nip44.get_conversation_key(priv, self_pubkey)` — identical
  derivation to the read path (self-ECDH is symmetric).
- JSON: `json.dumps(inner, separators=(",", ":"), ensure_ascii=False)`;
  parser is `json.loads`, so any valid JSON round-trips, but pin this form in
  tests.
- No `id`/`sig` on `inner` (NIP-37: unsigned). `parse_draft_event` computes
  `nevent_id` itself when absent.
- Empty body → do not save (parser treats empty content as a deletion
  signal, longform.py:499).

### 3.2 Article event (30023)
`build_article_template` produces the same shape `build_article_from_draft`
already emits (longform.py:590–599): tags `d`, `title`, `published_at`
(now), then `t` tags, then optional `["image", url]`. Keep the two builders
side-by-side; do not refactor the draft path.

### 3.3 Cover image
Single optional `["image", url]` tag (NIP-23). URL comes from the existing
`uploader.upload_file` (NIP-96/Blossom, https — `parse_article_event` drops
non-https images). Inline images in the body remain possible via
RichComposeBox's existing attach (URLs land in text); no imeta requirement
for 30023.

## 4. Client API (new surface: 2 pure builders + 1 slugify + 1 client method)

```python
# longform.py (GTK-free, unit-testable)
def slugify(title: str) -> str: ...
def build_draft_wrap(title, slug, body, t_tags, self_pubkey, self_privkey) -> dict | None: ...
def build_article_template(title, slug, body, t_tags, self_pubkey, image="") -> dict: ...

# client.py
def save_draft(self, event: dict, old_wrap_id: str = "") -> bool: ...
```

`save_draft` mirrors `publish_draft_article` exactly: refuse if no signer;
sign once (local inline / Bunker worker); fan to
`draft_target_relays(old_wrap_id)` (∪ write-role when empty); after
acceptance, if `old_wrap_id`, `_supersede_draft(old_wrap_id)`. Returns
`False` iff nothing dispatched. **Publish now = existing
`publish_draft_article(template, wrap_id=edited_wrap_id or "")` — zero
client changes for that path.**

## 5. UI surface

### 5.1 `ArticleComposeWindow` (new; `ui/article_compose.py`)
Follows the `ComposeWindow` idiom (dialogs.py:2396): `Adw.Window`,
`transient_for` main window, modal, default 720×640, min 360×480 (phone).
HeaderBar: title "New Article" / "Edit Draft"; buttons `[Preview]`
(toggle), `[Save Draft]` (ghost), `[Publish]` (suggested-action pill).
Body (ScrolledBox, vertical):
- `Adw.EntryRow` **Title**
- `Adw.EntryRow` **Slug** — auto-filled from `slugify(title)` until the user
  edits it (then decoupled); validate `^[a-z0-9-]+$`, non-empty
- `RichComposeBox` **body** (reuse: marker bar + attach already exist)
- `Adw.EntryRow` **Tags** — comma-separated; strip `#`, lowercase, dedupe,
  cap 8
- `Adw.EntryRow` **Cover URL** + Attach button (file chooser →
  `uploader.upload_file` → fills the row)
Preview toggle: `Gtk.Stack` swapping editor ⇄ read-only rendered body using
the reader's markdown-lite renderer (extract `ArticleReaderPage._build_blocks`
into a shared helper; fallback if extraction proves invasive: plain
`Gtk.Label` with `markup.emphasis_to_pango`).

### 5.2 Entry points
- `DraftsPage` header: **New Draft** button beside Refresh → empty window.
- Drafts row cluster: **Edit** added to View/Publish/Delete → prefill from
  the already-decrypted `DraftEntry` (title, body, `t` tags, slug=`entry.d`,
  `edited_wrap_id=entry.wrap_id`). Edit is hidden for nevent-pointer rows
  (no inner draft to prefill) and under Bunker (§2.2).
- No Articles-page "Write" button in v1 (§9 open question).

### 5.3 Unsaved-changes guard
`close-request`: if dirty (any field ≠ initial/prefill snapshot) and not
saved → `Adw.AlertDialog` "Discard changes?" `[Discard] [Keep editing]`
(Discard default). Dirty resets on successful save/publish. Save/publish
failure never closes the window.

### 5.4 d-collision confirm (publish only)
On Publish: `db.get_event_by_a("30023", self, slug)` → if an own article
with that d exists, confirm "This replaces your existing article — continue?"
(NIP-33 replacement is the intended edit path; accidental overwrite is data
loss). Saving a draft with a colliding d needs no confirm — same-d draft
replacement is the feature (§2.3).

### 5.5 Result handling
- Save ok → toast "Draft saved", window stays open, `edited_wrap_id` ← new
  wrap id (next save chains supersede).
- Publish ok → close window, toast "Published", trigger Drafts refresh (the
  wrap is kind-5'd).
- Either fails → toast, window stays open.

## 6. Edge cases

| Case | Behavior |
|---|---|
| Empty title | slug falls back `untitled` |
| Empty body | Save Draft + Publish disabled (parser drops empty-content drafts) |
| Legacy 30024 draft | Edit works (parse handles it); publish emits 30023 — silent upgrade on edit, note in commit msg |
| nevent-pointer wrap row | no Edit button (content unreadable client-side) |
| Undecryptable wrap | row already renders unreadable; no Edit |
| Bunker session | §2.2 gate |
| Offline save/publish | toast + editor stays open (§2.5) |
| Slug collision with own published article | §5.4 confirm |
| >8 tags | truncate to 8 with inline hint |
| Draft saved while Preview active | save reads RichComposeBox buffer regardless of visible stack page |

## 7. Test vectors (deterministic; V1–V4 generated against shipped code)

Fixed key `priv = 11×32` → `pub = 4f355bdcb7cc0af728ef3cceb9615d90684bb5b2ca5f859ab0f0b704075871aa`.

- **V1 (pin):** `nip44.get_conversation_key(priv, pub)` ==
  `a65131cde28eaad748cae74823789762b626ec54411e4e2f7bc125d30b689899`
  (self-ECDH). Ciphertext is **not** byte-pinnable — NIP-44 v2 uses a random
  nonce; assert decrypt-round-trip instead.
- **V2 (inner JSON, exact):** with `created_at=1766000000`,
  `slug="hello-gnostr"`, `title="Hello gnostr"`, `t=["nostr","linux"]`,
  `body="# Hello\n\nFirst **long-form** draft."`:
  `{"kind":30023,"created_at":1766000000,"pubkey":"4f35…71aa","tags":[["d","hello-gnostr"],["title","Hello gnostr"],["t","nostr"],["t","linux"]],"content":"# Hello\n\nFirst **long-form** draft."}`
- **V3 (round-trip):** `parse_draft_event(wrap, privkey_hex=priv,
  self_pubkey_hex=pub)` → `DraftEntry(d="hello-gnostr",
  title="Hello gnostr", content=body, target_kind=30023, word_count=5,
  extra_tags=[["t","nostr"],["t","linux"]])`.
- **V4 (publish rebuild):** `build_article_from_draft(V3.entry, pub)` →
  kind 30023, `d == ["d","hello-gnostr"]`, title tag present,
  `published_at` stamped, extras preserved, content byte-equal.
- **V5 (slugify table):** `"Hello, World! Part 2"` → `hello-world-part-2`;
  `"  "` → `untitled`; `"日本語"` → `untitled` (non-ASCII not d-tag-safe);
  `"A"*100` → truncated ≤ 64.
- **V6 (gate):** `build_draft_wrap(..., self_privkey="")` → `None`.
- **V7 (ast guard, house idiom):** `ui/article_compose.py` never imports
  `signer`/`key_manager` and never calls `sign_event` — UI never signs.

## 8. Slicing (code-cat cards, ~1h each)

| # | Card | Done when |
|---|---|---|
| S1 | `longform`: `slugify`, `build_draft_wrap`, `build_article_template` + unit tests | V1–V6 green, no GTK import |
| S2 | `client.save_draft` + supersede chaining + ast tests | mirrors publish_draft_article test matrix (local/bunker/offline) |
| S3 | `ArticleComposeWindow` shell: fields, RichComposeBox reuse, close-guard, New Draft entry point | window opens empty on desktop + librem5, guard fires |
| S4 | Wire Save Draft + Publish now + toasts + Drafts refresh | V7 green; save→row appears in Drafts |
| S5 | Edit prefill path: row Edit, `edited_wrap_id` chaining, d continuity | V3/V4 end-to-end: edit→save→one row per d→publish→wrap gone |
| S6 | Preview toggle (reader renderer extraction) + cover row + tag parsing | preview renders headings/bold/code |
| S7 | d-collision confirm + slug auto-fill decoupling + Bunker gating + on-device pass | §5.4/§2.2 verified on librem5 |

## 9. Explicitly out of scope (v1)

WYSIWYG; offline write queue; NIP-04 read fallback; Articles-page Write
button; multi-image galleries; NIP-49 key-derived local draft vault (relays
are the vault); auto-save-on-idle (manual Save Draft only).
