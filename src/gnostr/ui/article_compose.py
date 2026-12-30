"""ArticleComposeWindow — long-form article editor (spec lfcompose-v1 §5.1).

S3 shell + S4 wiring + S6 preview + S7 collision confirm: fields, slug
auto-fill, unsaved-changes close guard (§5.3), the New Draft entry point on
DraftsPage (§5.2), and the §5.5 result handling — Save Draft builds the
kind-31234 wrap and hands it to client.save_draft (toast "Draft saved",
window stays open, the accepted wrap id chains the next save's supersede);
Publish now builds the kind-30023 template and hands it to
client.publish_draft_article (close + "Published" on the main window +
Drafts refresh), gated by the §5.4 d-collision confirm: an own 30023
already at this d in the local DB asks "This replaces your existing
article — continue?" before publishing. S6 adds: the Preview toggle
(Gtk.Stack swapping the editor for the reader's own block renderer), the
cover Attach button (uploader.upload_file on a worker thread -> https URL
in the row), and the tags-cap inline hint.

V7 ast guard (spec §7): this module NEVER imports signer/key_manager and
NEVER calls sign_event — the UI never signs (signed-then-gated boundary;
RichComposeBox only receives client._sign as an opaque callable for
Blossom auth, exactly as ComposeWindow does, dialogs.py:2396).
"""

import re
import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from ..longform import (  # noqa: E402  (pure logic layer, never signs)
    KIND_ARTICLE,
    build_article_template,
    build_draft_wrap,
    slugify,
)
from ..util import bididir  # noqa: E402  (pure base-direction helper)
from .articles_page import render_blocks  # noqa: E402  (shared reader renderer)
from .compose_box import RichComposeBox  # noqa: E402

AdwClamp = Adw.Clamp  # house alias (articles_page.py)

# d-tag charset (spec §5.1): lowercase alphanumerics + hyphens, non-empty.
SLUG_RE = re.compile(r"^[a-z0-9-]+$")
# §5.1 tag cap — entries past eight are dropped (the wire t-tag budget).
MAX_TAGS = 8
# Preview column: the house reading measure (articles_page._READING_CLAMP_MAX
# — same 600 px document the reader clamps to).
_PREVIEW_WIDTH = 600


def parse_tags(text):
    """Comma-separated Tags field -> wire t_tags (spec §5.1): strip '#',
    lowercase, dedupe (first wins), cap MAX_TAGS."""
    out = []
    for part in (text or "").split(","):
        t = part.strip().lstrip("#").strip().lower()
        if t and t not in out:
            out.append(t)
            if len(out) >= MAX_TAGS:
                break
    return out


def tags_overflow(text):
    """How many UNIQUE tags exceed the MAX_TAGS cap (spec §5.1 inline hint:
    the row keeps the first eight, the hint names how many were dropped).
    Same normalization as parse_tags so the count can never disagree."""
    seen = []
    for part in (text or "").split(","):
        t = part.strip().lstrip("#").strip().lower()
        if t and t not in seen:
            seen.append(t)
    return max(0, len(seen) - MAX_TAGS)


def slug_valid(slug):
    """Non-empty ^[a-z0-9-]+$ (spec §5.1)."""
    return bool(SLUG_RE.match(slug or ""))


class ArticleComposeWindow(Adw.Window):
    """Adw.Window per the ComposeWindow idiom (dialogs.py:2396):
    transient + modal, 720x640 default, 360x480 floor (phone).

    Prefill kwargs are the S5 Edit path (§5.2: title, body, t tags,
    slug=entry.d, edited_wrap_id=entry.wrap_id); S3 opens the window empty.
    """

    def __init__(
        self,
        main_window,
        *,
        title="",
        slug="",
        body="",
        tags=None,
        cover="",
        edited_wrap_id="",
        on_saved=None,
        on_published=None,
    ):
        super().__init__()
        self.main_window = main_window
        self.client = getattr(main_window, "client", None)
        # Draft identity for the supersede chain (spec §2.3): the wrap this
        # editor edits; each accepted save republishes over it via
        # client.save_draft(old_wrap_id=...).
        self.edited_wrap_id = edited_wrap_id
        # S4 (§5.5): Drafts refresh hooks — DraftsPage passes its _fetch so
        # a saved row appears (and a published one disappears, the wrap is
        # kind-5'd client-side) without waiting for a manual Refresh.
        self.on_saved = on_saved
        self.on_published = on_published
        self.set_transient_for(main_window)
        self.set_modal(True)
        self.set_default_size(720, 640)
        self.set_size_request(360, 480)  # min size, spec §5.1 (phone)
        self.set_title("Edit Draft" if edited_wrap_id else "New Article")

        toolbar = Adw.ToolbarView()
        # §5.5 feedback lands in-window: the modal sits above the main
        # window's overlay, so save/failure toasts belong where the user
        # is looking (the Published toast rides the main window's overlay
        # after this window closes).
        self._toast_overlay = Adw.ToastOverlay()
        self._toast_overlay.set_child(toolbar)
        self.set_content(self._toast_overlay)

        hb = Adw.HeaderBar()
        # S6 Preview toggle (§5.1): swaps the editor for the reader's own
        # block renderer in a Gtk.Stack; the buffer stays the single source
        # of truth either way (§6), so Save/Publish work from either page.
        self.preview_btn = Gtk.ToggleButton(label="Preview")
        self.preview_btn.set_tooltip_text("Show the article as the reader renders it")
        self.preview_btn.connect("toggled", self._on_preview_toggled)
        hb.pack_start(self.preview_btn)

        # Publish is the affirmative verb: pill + suggested-action and NOT
        # flat — flat+suggested-action renders INVISIBLE on the GNOME 50
        # runtime (Drafts amendment A1, device-verified FAIL on rig .236).
        self.publish_btn = Gtk.Button(
            label="Publish", css_classes=["pill", "suggested-action"]
        )
        self.publish_btn.connect("clicked", self._on_publish_clicked)
        hb.pack_end(self.publish_btn)  # pack_end rightmost: Publish, then Save

        self.save_btn = Gtk.Button(label="Save Draft")
        self.save_btn.add_css_class("flat")  # ghost button (spec §5.1)
        self.save_btn.connect("clicked", self._on_save_clicked)
        hb.pack_end(self.save_btn)
        toolbar.add_top_bar(hb)

        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        clamp = AdwClamp()

        form = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        scroll.set_child(clamp)
        clamp.set_child(form)

        # S6 Preview page (§5.1): a read-only column painted by the reader's
        # own render_blocks — same 600 px clamp, same block semantics, so
        # "what you preview is what the reader shows" is structural, not a
        # re-implementation. Gtk.Stack swaps it with the editor; the editor
        # keeps its buffer while hidden (Save reads it regardless of the
        # visible page — §6, pinned by test).
        self._stack = Gtk.Stack(vexpand=True)
        self._stack.set_transition_type(Gtk.StackTransitionType.NONE)
        self._stack.add_named(scroll, "editor")
        pv_scroll = Gtk.ScrolledWindow(vexpand=True)
        pv_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        pv_clamp = AdwClamp()
        self._preview_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            margin_top=12,
            margin_bottom=24,
            margin_start=12,
            margin_end=12,
        )
        pv_clamp.set_child(self._preview_box)
        pv_scroll.set_child(pv_clamp)
        self._stack.add_named(pv_scroll, "preview")
        toolbar.set_content(self._stack)

        # EntryRows can only live in a GtkListBox (FLX1 lesson,
        # tests/test_entryrow_containers.py); the RichComposeBox sits between
        # the field groups, so the rows live in two boxed lists.
        self.rows_top = Gtk.ListBox()
        self.rows_top.set_selection_mode(Gtk.SelectionMode.NONE)
        self.rows_top.add_css_class("boxed-list")
        form.append(self.rows_top)

        self.title_row = Adw.EntryRow(title="Title")
        self.rows_top.append(self.title_row)

        self.slug_row = Adw.EntryRow(title="Slug")
        self.rows_top.append(self.slug_row)

        # sign_fn: the client's signing callable for Blossom-authenticated
        # uploads (ComposeWindow precedent). Passing it is NOT signing here —
        # V7 pins that the UI never signs (the client signs the event).
        parent = self.get_transient_for()
        client = getattr(parent, "client", None) if parent is not None else None
        sign_fn = (
            client._sign if client is not None and hasattr(client, "_sign") else None
        )
        self._sign_fn = sign_fn  # S6: the cover upload reuses this callable
        self.compose = RichComposeBox(
            placeholder="Write your article…", sign_fn=sign_fn
        )
        form.append(self.compose)

        self.rows_bottom = Gtk.ListBox()
        self.rows_bottom.set_selection_mode(Gtk.SelectionMode.NONE)
        self.rows_bottom.add_css_class("boxed-list")
        form.append(self.rows_bottom)

        self.tags_row = Adw.EntryRow(title="Tags")
        # Inline cap hint (Adw.EntryRow has no subtitle slot in this
        # libadwaita): a dim caption label as a row suffix, hidden unless
        # the field actually overflows the MAX_TAGS cap.
        self._tags_hint = Gtk.Label(label="", css_classes=["caption", "dim-label"])
        self._tags_hint.set_valign(Gtk.Align.CENTER)
        self._tags_hint.set_visible(False)
        self.tags_row.add_suffix(self._tags_hint)
        self.rows_bottom.append(self.tags_row)

        self.cover_row = Adw.EntryRow(title="Cover URL")
        self.cover_attach_btn = Gtk.Button(label="Attach…")
        self.cover_attach_btn.add_css_class("flat")
        self.cover_attach_btn.set_valign(Gtk.Align.CENTER)
        self.cover_attach_btn.set_tooltip_text(
            "Pick an image file to upload as the cover"
        )
        self.cover_attach_btn.connect("clicked", self._on_attach_clicked)
        self.cover_row.add_suffix(self.cover_attach_btn)
        self.rows_bottom.append(self.cover_row)

        self._slug_user_edited = False
        self._syncing_slug = False
        self._cover_uploading = False
        self._apply_prefill(title, slug, body, tags, cover)
        self._update_tags_hint()  # a prefilled tag list can already overflow

        # Signals connect AFTER prefill so prefill never reads as an edit.
        self.title_row.connect("changed", self._on_title_changed)
        self.slug_row.connect("changed", self._on_slug_changed)
        self.tags_row.connect("changed", self._update_tags_hint)
        self.compose.text_view.get_buffer().connect("changed", self._on_body_changed)
        self.connect("close-request", self._on_close_request)

        # Dirty baseline (spec §5.3): the initial/prefill snapshot.
        self._initial_state = self._field_state()
        self._sync_action_sensitivity()
        self.title_row.grab_focus()

    # ------------------------------------------------------------------
    # Field state + dirty tracking (spec §5.3)
    # ------------------------------------------------------------------

    def _apply_prefill(self, title, slug, body, tags, cover):
        """S5 Edit path (§5.2): fill the fields from an already-decrypted
        DraftEntry. Called from __init__ BEFORE signals connect, so prefill
        never reads as an edit. A prefilled slug pins the draft's d identity
        (§2.3 d-tag continuity: title edits must not silently re-key the
        draft); manual Slug edits still take effect."""
        if title:
            self.title_row.set_text(title)
        if slug:
            self.slug_row.set_text(slug)
        if body:
            self.compose.set_text(body)
        if tags:
            self.tags_row.set_text(", ".join(tags))
        if cover:
            self.cover_row.set_text(cover)
        if slug:
            self._slug_user_edited = True

    def _field_state(self):
        return (
            self.title_row.get_text(),
            self.slug_row.get_text(),
            self.compose.get_text(),
            self.tags_row.get_text(),
            self.cover_row.get_text(),
        )

    def is_dirty(self):
        """Any field differs from the initial/prefill snapshot (§5.3)."""
        return self._field_state() != self._initial_state

    def mark_saved(self, new_wrap_id=""):
        """S4 calls this after a successful save/publish: dirty resets and
        the accepted wrap id chains the next save's supersede (§2.3/§5.5)."""
        self._initial_state = self._field_state()
        if new_wrap_id:
            self.edited_wrap_id = new_wrap_id

    # ------------------------------------------------------------------
    # Unsaved-changes close guard (spec §5.3)
    # ------------------------------------------------------------------

    def _on_close_request(self, *_args):
        if not self.is_dirty():
            return False
        dialog = Adw.AlertDialog(
            heading="Discard changes?",
            body="This draft has not been saved.",
        )
        dialog.add_response("discard", "Discard")
        dialog.add_response("keep", "Keep editing")
        dialog.set_response_appearance("discard", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("discard")  # Discard is the default (§5.3)
        # Esc / window-close gesture answers "Keep editing": losing content
        # silently is the failure mode the guard exists to prevent (§2.5).
        dialog.set_close_response("keep")
        dialog.connect("response", self._on_guard_response)
        dialog.present(self)
        return True

    def _on_guard_response(self, _dialog, response):
        if response == "discard":
            # destroy(), not close(): close() would re-enter close-request.
            self.destroy()

    # ------------------------------------------------------------------
    # Slug auto-fill + validation (spec §5.1)
    # ------------------------------------------------------------------

    def _on_title_changed(self, *_args):
        if self._slug_user_edited:
            return  # decoupled once the user touches the Slug row
        text = self.title_row.get_text()
        self._syncing_slug = True
        self.slug_row.set_text(slugify(text) if text.strip() else "")
        self._syncing_slug = False
        self._update_slug_error()

    def _on_slug_changed(self, *_args):
        if not self._syncing_slug:
            self._slug_user_edited = True
        self._update_slug_error()

    def _update_slug_error(self):
        slug = self.slug_row.get_text()
        bad = (bool(slug) and not slug_valid(slug)) or (
            not slug and bool(self.title_row.get_text().strip())
        )
        if bad:
            self.slug_row.add_css_class("error")
        else:
            self.slug_row.remove_css_class("error")

    # ------------------------------------------------------------------
    # Action sensitivity (spec §6: empty body disables Save + Publish —
    # the parser reads an empty wrap as the NIP-37 deletion signal)
    # ------------------------------------------------------------------

    def _on_body_changed(self, *_args):
        self._sync_action_sensitivity()

    def _sync_action_sensitivity(self):
        has_body = bool(self.compose.get_text().strip())
        self.save_btn.set_sensitive(has_body)
        self.publish_btn.set_sensitive(has_body)

    # ------------------------------------------------------------------
    # §5.5 button wiring — the client signs; this file never does (V7).
    # ------------------------------------------------------------------

    def _toast(self, title):
        self._toast_overlay.add_toast(Adw.Toast(title=title))

    def _effective_slug(self):
        """§5.1/§6: the Slug row wins when valid; an empty row falls back
        to the slugified title (which itself falls back to 'untitled' on
        an empty title). '' means an invalid manual slug — callers toast
        instead of emitting a d tag the §5.1 charset would reject."""
        raw = self.slug_row.get_text().strip()
        if not raw:
            return slugify(self.title_row.get_text())
        return raw if slug_valid(raw) else ""

    def _on_save_clicked(self, _btn):
        """§5.5 Save Draft: build_draft_wrap -> client.save_draft (the
        client signs once). ok -> toast 'Draft saved', window stays open,
        edited_wrap_id <- the accepted wrap id so the next save supersedes
        it (§2.3). Failure -> toast, window stays open, content untouched
        (§2.5)."""
        body = self.compose.get_text()
        if not body.strip():
            return  # §6: buttons are disabled on an empty body; belt + braces
        slug = self._effective_slug()
        if not slug:
            self._toast("Slug must be lowercase letters, numbers, or hyphens")
            return
        if self.client is None:
            self._toast("Cannot save draft — not signed in")
            return
        wrap = build_draft_wrap(
            self.title_row.get_text(),
            slug,
            body,
            parse_tags(self.tags_row.get_text()),
            self.client.my_pubkey or "",
            self.client.my_privkey or "",
        )
        if wrap is None:
            # §2.2: wraps need a local key (NIP-44 self-encryption); the
            # New Draft entry hides itself under Bunker — this is the belt
            # for any other path that opened the window.
            self._toast("Cannot save draft — needs a local key")
            return
        if not self.client.save_draft(wrap, self.edited_wrap_id):
            self._toast("Could not save draft")
            return
        # The client signed the wrap in place: its id is the new wrap id.
        self.mark_saved(wrap.get("id", ""))
        self._toast("Draft saved")
        if callable(self.on_saved):
            self.on_saved()

    def _on_publish_clicked(self, _btn):
        """§5.5 Publish now: build_article_template ->
        client.publish_draft_article(template, wrap_id) (client signs once;
        the wrap is kind-5'd client-side once the article lands). ok ->
        close + 'Published' on the main window's overlay (this window is
        gone) + Drafts refresh. Failure -> toast, window stays open. §5.4:
        an own 30023 already at this d confirms first (see below)."""
        body = self.compose.get_text()
        if not body.strip():
            return  # §6
        slug = self._effective_slug()
        if not slug:
            self._toast("Slug must be lowercase letters, numbers, or hyphens")
            return
        # §5.1 cover rule: parse_article_event DROPS non-https images, so a
        # plain-http cover would silently vanish on read — reject it here
        # instead of publishing an article whose image disappears.
        cover = self.cover_row.get_text().strip()
        if cover and not cover.startswith("https://"):
            self._toast("Cover image must be an https:// URL")
            return
        if self.client is None:
            self._toast("Cannot publish — not signed in")
            return
        # §5.4 d-collision confirm: NIP-33 replacement by (pubkey, kind, d)
        # is the intended edit path, but the app cannot tell an intended
        # replace from an accidental overwrite — so an own 30023 already at
        # this d always confirms. Draft saves never confirm: same-d draft
        # replacement is the feature (§2.3).
        if self._existing_article(slug) is not None:
            self._confirm_replace(slug)
            return
        self._publish_slug(slug)

    def _existing_article(self, slug):
        """§5.4 point query: own published 30023 with the same d in the
        local DB (the same address the reader resolves). A DB surprise
        reads as no-collision — a broken check must never block the
        publish path."""
        db = getattr(self.client, "db", None)
        if db is None:
            return None
        try:
            return db.get_event_by_a(KIND_ARTICLE, self.client.my_pubkey, slug)
        except Exception:
            return None

    def _confirm_replace(self, slug):
        """§5.4 confirm dialog. Cancel is the default: an accidental
        overwrite is data loss, so the safe response is the loud one. The
        publish is deferred to the dialog's 'closed' signal on purpose:
        AdwWindow treats close() while a dialog is still presented as
        'close the dialog' (back-button semantics), so publishing straight
        from the response handler would leave the compose window open
        after a successful publish."""
        dialog = Adw.AlertDialog(
            heading="Replace existing article?",
            body="This replaces your existing article — continue?",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("replace", "Replace")
        dialog.set_response_appearance("replace", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        choice = []
        dialog.connect("response", lambda _d, resp: choice.append(resp))
        dialog.connect(
            "closed", lambda _d, slug=slug: self._on_replace_closed(choice, slug)
        )
        dialog.present(self)

    def _on_replace_closed(self, choice, slug):
        if choice and choice[-1] == "replace":
            self._publish_slug(slug)

    def _publish_slug(self, slug):
        """The actual §5.5 publish (direct when no collision, or after the
        §5.4 confirm). The slug is captured before the dialog opens; the
        modal dialog blocks field edits, so it cannot drift."""
        template = build_article_template(
            self.title_row.get_text(),
            slug,
            self.compose.get_text(),
            parse_tags(self.tags_row.get_text()),
            self.client.my_pubkey or "",
            image=self.cover_row.get_text().strip(),
        )
        if not self.client.publish_draft_article(template, self.edited_wrap_id):
            self._toast("Could not publish")
            return
        self.mark_saved()  # the draft is out: close() must pass the §5.3 guard
        self.close()
        add = getattr(self.main_window, "add_toast", None)
        if callable(add):
            add(Adw.Toast(title="Published"))
        if callable(self.on_published):
            self.on_published()

    # ------------------------------------------------------------------
    # Preview toggle (spec §5.1): Gtk.Stack editor ⇄ read-only render.
    # The render itself is the reader's shared render_blocks helper — the
    # preview is structurally the reader, not a lookalike.
    # ------------------------------------------------------------------

    def _on_preview_toggled(self, btn):
        """Re-render on every activation: the buffer is the single source of
        truth (§6), so the preview always shows the CURRENT body, and Save
        while Preview is visible reads the same buffer (pinned by test)."""
        if btn.get_active():
            self._render_preview()
            self._stack.set_visible_child_name("preview")
        else:
            self._stack.set_visible_child_name("editor")

    def _render_preview(self):
        box = self._preview_box
        child = box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt
        body = self.compose.get_text()
        # Same direction rule as the reader (_render_page): base direction
        # of title + body decides the prose flow; code stays pinned LTR
        # inside render_blocks.
        doc_dir = (
            Gtk.TextDirection.RTL
            if bididir.detect_base_direction(self.title_row.get_text() + "\n" + body)
            == "rtl"
            else Gtk.TextDirection.LTR
        )
        box.set_direction(doc_dir)
        render_blocks(box, body, doc_direction=doc_dir, width_hint=_PREVIEW_WIDTH)

    # ------------------------------------------------------------------
    # Tags-cap inline hint (spec §5.1: cap 8, hint on truncation)
    # ------------------------------------------------------------------

    def _update_tags_hint(self, *_args):
        """The row keeps the first MAX_TAGS tags (parse_tags); the dim
        caption suffix names how many were dropped so the truncation is
        never silent (hidden while the field fits the cap)."""
        over = tags_overflow(self.tags_row.get_text())
        if over:
            self._tags_hint.set_text(f"{over} dropped ({MAX_TAGS} max)")
            self._tags_hint.set_visible(True)
        else:
            self._tags_hint.set_visible(False)

    # ------------------------------------------------------------------
    # Cover attach (spec §5.1): file chooser -> uploader.upload_file on a
    # worker thread (house pattern, compose_box.py:549) -> https URL fills
    # the row. The row is editable: a manually typed URL is validated at
    # Publish (https only — parse_article_event drops non-https images).
    # ------------------------------------------------------------------

    def _on_attach_clicked(self, _btn):
        chooser = Gtk.FileChooserNative.new(
            "Attach cover image",
            self,
            Gtk.FileChooserAction.OPEN,
            "_Open",
            "_Cancel",
        )
        chooser.connect("response", self._on_cover_chooser)
        self._cover_chooser = chooser  # keep alive until response (compose_box)
        chooser.show()

    def _on_cover_chooser(self, chooser, response):
        path = None
        if response == Gtk.ResponseType.ACCEPT:
            gfile = chooser.get_file()
            path = gfile.get_path() if gfile is not None else None
        chooser.destroy()
        self._cover_chooser = None
        if path:
            self._start_cover_upload(path)

    def _start_cover_upload(self, path):
        """uploader.upload_file blocks on network -> worker thread; the
        result lands on the main context via GLib.idle_add (house pattern,
        compose_box._start_upload). The Attach button disables while busy."""
        from .. import uploader

        self._cover_uploading = True
        self.cover_attach_btn.set_sensitive(False)
        self.cover_attach_btn.set_tooltip_text("Uploading…")
        sign_fn = self._sign_fn

        def worker():
            try:
                result = uploader.upload_file(path, sign_fn=sign_fn)
                GLib.idle_add(
                    self._on_cover_upload_done, str(result.get("url") or ""), ""
                )
            except Exception as exc:  # noqa: BLE001 — surfaced as a toast
                GLib.idle_add(self._on_cover_upload_done, "", str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_cover_upload_done(self, url, error):
        self._cover_uploading = False
        self.cover_attach_btn.set_sensitive(True)
        self.cover_attach_btn.set_tooltip_text(
            "Pick an image file to upload as the cover"
        )
        if error:
            self._toast(f"Cover upload failed: {error}")
            return False
        if not url.startswith("https://"):
            # Same rule as the manual path: a non-https cover is dropped
            # by the parser, so refuse to even fill the row with it.
            self._toast("Upload server returned a non-https URL")
            return False
        self.cover_row.set_text(url)  # the changed signal marks us dirty
        return False
