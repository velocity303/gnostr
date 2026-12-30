"""ArticleComposeWindow — long-form article editor (spec lfcompose-v1 §5.1).

S3 SHELL: fields + slug auto-fill + unsaved-changes close guard (§5.3) +
the New Draft entry point on DraftsPage (§5.2). The Save Draft / Publish
buttons exist with their sensitivity contract (§6: empty body disables
both) but their client wiring — build_draft_wrap / client.save_draft /
publish_draft_article, toasts, Drafts refresh — lands in S4; the Preview
toggle is a placeholder until S6 swaps the editor for the reader renderer.

V7 ast guard (spec §7): this module NEVER imports signer/key_manager and
NEVER calls sign_event — the UI never signs (signed-then-gated boundary;
RichComposeBox only receives client._sign as an opaque callable for
Blossom auth, exactly as ComposeWindow does, dialogs.py:2396).
"""

import re

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from ..longform import slugify  # noqa: E402  (pure logic layer, never signs)
from .compose_box import RichComposeBox  # noqa: E402

AdwClamp = Adw.Clamp  # house alias (articles_page.py)

# d-tag charset (spec §5.1): lowercase alphanumerics + hyphens, non-empty.
SLUG_RE = re.compile(r"^[a-z0-9-]+$")
# §5.1 tag cap — entries past eight are dropped (the wire t-tag budget).
MAX_TAGS = 8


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
    ):
        super().__init__()
        self.main_window = main_window
        self.client = getattr(main_window, "client", None)
        # Draft identity for the supersede chain (spec §2.3): the wrap this
        # editor edits; S4 chains save -> kind-5 supersede through it.
        self.edited_wrap_id = edited_wrap_id
        self.set_transient_for(main_window)
        self.set_modal(True)
        self.set_default_size(720, 640)
        self.set_size_request(360, 480)  # min size, spec §5.1 (phone)
        self.set_title("Edit Draft" if edited_wrap_id else "New Article")

        toolbar = Adw.ToolbarView()
        self.set_content(toolbar)

        hb = Adw.HeaderBar()
        # Preview toggle: placeholder until S6 wires the editor<->reader
        # Gtk.Stack swap (spec §5.1); toggling is inert for now.
        self.preview_btn = Gtk.ToggleButton(label="Preview")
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
        toolbar.set_content(scroll)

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
        self.compose = RichComposeBox(
            placeholder="Write your article…", sign_fn=sign_fn
        )
        form.append(self.compose)

        self.rows_bottom = Gtk.ListBox()
        self.rows_bottom.set_selection_mode(Gtk.SelectionMode.NONE)
        self.rows_bottom.add_css_class("boxed-list")
        form.append(self.rows_bottom)

        self.tags_row = Adw.EntryRow(title="Tags")
        self.rows_bottom.append(self.tags_row)

        self.cover_row = Adw.EntryRow(title="Cover URL")
        attach_btn = Gtk.Button(label="Attach…")
        attach_btn.add_css_class("flat")
        attach_btn.set_valign(Gtk.Align.CENTER)
        attach_btn.set_tooltip_text("Pick an image file (upload wiring lands in S6)")
        attach_btn.connect("clicked", self._on_attach_clicked)
        self.cover_row.add_suffix(attach_btn)
        self.rows_bottom.append(self.cover_row)

        # Prefill (S5 wires the Drafts-row Edit button to these kwargs).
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

        # Signals connect AFTER prefill so prefill never reads as an edit.
        self._slug_user_edited = False
        self._syncing_slug = False
        self.title_row.connect("changed", self._on_title_changed)
        self.slug_row.connect("changed", self._on_slug_changed)
        self.compose.text_view.get_buffer().connect("changed", self._on_body_changed)
        self.connect("close-request", self._on_close_request)

        # Dirty baseline (spec §5.3): the initial/prefill snapshot.
        self._initial_state = self._field_state()
        self._sync_action_sensitivity()
        self.title_row.grab_focus()

    # ------------------------------------------------------------------
    # Field state + dirty tracking (spec §5.3)
    # ------------------------------------------------------------------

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
    # Button stubs — client wiring lands in S4 (spec §5.5). The guard and
    # the dirty contract above are live in S3; these keep the window open
    # until real wiring succeeds, which is also §5.5's failure contract.
    # ------------------------------------------------------------------

    def _on_save_clicked(self, _btn):
        # S4: longform.build_draft_wrap -> client.save_draft -> toast +
        # mark_saved(new wrap id). No-op in the shell.
        pass

    def _on_publish_clicked(self, _btn):
        # S4: d-collision confirm (§5.4) -> client.publish_draft_article ->
        # close + toast + Drafts refresh. No-op in the shell.
        pass

    # ------------------------------------------------------------------
    # Cover attach (file chooser flow here; the uploader.upload_file ->
    # https URL swap lands in S6, spec §3.3)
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
        if response == Gtk.ResponseType.ACCEPT:
            gfile = chooser.get_file()
            uri = gfile.get_uri() if gfile is not None else ""
            if uri:
                # Placeholder value: S6 fills the row with the uploaded
                # https URL instead (parse_article_event drops non-https
                # covers), and this choice then marks the window dirty.
                self.cover_row.set_text(uri)
        chooser.destroy()
        self._cover_chooser = None
