"""Muted users manager (mute-ux-v1 §2.3).

A pushed page on content_nav (main.show_muted), entered from Settings →
Network → Muting → Manage. Mirrors the FollowsList page pattern — same
row grammar (avatar, name, handle/npub fallback), same back-row + refresh
button, same Adw.Clamp(600) + boxed-list framing — but reads the LOCAL
state only: the own kind-10000 p set from the db kv plus the local-only
mute_meta kv (added_at + source), never published (NIP-51 has no per-tag
metadata; entries synced from other devices render 'date unknown').

Rows are per-row Unmute (toast with Undo, same snapshot mechanism as the
profile pill); 'Unmute all' sits behind a confirm dialog and publishes
EXACTLY ONE kind-10000 (client.unmute_all, §5). The list refreshes on
mute-list-updated using the DMInboxView skip-if-unrealized + coalesce
pattern (only the realized page mutates widgets).
"""

import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from .. import vocab
from ..nostr_utils import hex_to_npub
from .icons import resolve_icon

# Row-suffix Unmute icon (FollowsList DM-button grammar: flat icon button,
# tooltip + accessible name carry the meaning).
UNMUTE_ICON_CANDIDATES = (
    "user-trash-symbolic",
    "list-remove-symbolic",
    "edit-delete-symbolic",
)


class MutedListView(Gtk.Box):
    def __init__(self, main_window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        self.main_window = main_window
        self.list_rows = []
        self._reload_pending = False

        back_row = Gtk.Box(spacing=12, halign=Gtk.Align.START)
        btn_back = Gtk.Button(icon_name="go-previous-symbolic", css_classes=["flat"])
        btn_back.set_tooltip_text("Back")
        btn_back.connect("clicked", lambda b: main_window.content_nav.pop())
        back_row.append(btn_back)
        self.btn_refresh = Gtk.Button(
            icon_name="view-refresh-symbolic", css_classes=["flat"]
        )
        self.btn_refresh.set_tooltip_text("Refresh")
        self.btn_refresh.connect("clicked", lambda b: self.reload())
        back_row.append(self.btn_refresh)
        self.append(back_row)

        self.title_label = Gtk.Label(
            label=vocab.text("muted_users_row_title"),
            xalign=0,
            css_classes=["heading"],
        )
        self.append(self.title_label)

        self.list_box = Gtk.ListBox()
        self.list_box.add_css_class("boxed-list")
        self.list_box.set_selection_mode(Gtk.SelectionMode.NONE)
        self.list_box.set_activate_on_single_click(True)
        self.list_box.connect("row-activated", self._on_row_activated)
        self.list_clamp = Adw.Clamp(maximum_size=600, tightening_threshold=400)
        self.list_clamp.set_child(self.list_box)
        self.append(self.list_clamp)

        # Empty state (mute-ux-v1): a centered dim label under the title,
        # NOT an Adw.StatusPage (the list chrome would look absurd empty).
        self.empty_label = Gtk.Label(
            label=vocab.text("muted_empty_label"),
            css_classes=["dim-label"],
            wrap=True,
            justify=Gtk.Justification.CENTER,
        )
        self.empty_label.set_visible(False)
        self.append(self.empty_label)

        # 'Unmute all' pill (destructive-action — the only destructive mute
        # control in the feature, §3), only present when the list is non-empty.
        self.btn_unmute_all = Gtk.Button(
            label=vocab.text("unmute_all_label"),
            css_classes=["pill", "destructive-action"],
        )
        vocab.attach(self.btn_unmute_all, "unmute_all_label")
        self.btn_unmute_all.set_size_request(44, 44)  # Phosh tap target
        self.btn_unmute_all.set_visible(False)
        self.btn_unmute_all.connect("clicked", self._confirm_unmute_all)
        self.append(self.btn_unmute_all)

        # Live refresh: only the realized page mutates widgets (DMInboxView
        # pattern) — a non-realized copy would edit detached widgets.
        main_window.client.connect("mute-list-updated", self._on_mute_updated)

    # ------------------------------------------------------------------ refresh

    def _on_mute_updated(self, _client=None, _pubkey=None):
        if self.get_parent() is None:
            return  # non-realized copy: skip (the next push reloads fresh)
        self._schedule_reload()

    def _schedule_reload(self):
        if self._reload_pending:
            return
        self._reload_pending = True
        GLib.idle_add(self._do_reload)

    def _do_reload(self):
        self._reload_pending = False
        self.reload()

    def reload(self):
        for row in self.list_rows:
            self.list_box.remove(row)
        self.list_rows = []

        db = self.main_window.db
        muted = sorted(db.get_mute_state().get("p") or ())
        meta = db.get_mute_meta()

        # List-guard cap warning (mute-ux-v1 §2.3): shown at the top when the
        # last publish was truncated — 'some entries were not sent'.
        if muted and self.main_window.client.mute_publish_truncated():
            warn = Adw.ActionRow(
                title=vocab.text("mute_truncated_warning"),
                css_classes=["dim-label"],
            )
            warn.set_selectable(False)
            warn.set_activatable(False)
            self.list_box.append(warn)
            self.list_rows.append(warn)

        for pk in muted:
            self._add_row(pk, meta.get(pk))

        self.empty_label.set_visible(not muted)
        self.btn_unmute_all.set_visible(bool(muted))

    def _add_row(self, pubkey, entry_meta):
        prof = self.main_window.db.get_profile(pubkey) or {}
        name = prof.get("display_name") or prof.get("name")
        handle = prof.get("nip05") or prof.get("name")
        npub = hex_to_npub(pubkey) or pubkey
        row = Adw.ActionRow()
        row.set_title(name or npub)
        if handle and name:
            row.set_subtitle(self._subtitle_text(handle, entry_meta))
        else:
            row.set_subtitle(self._subtitle_text(npub, entry_meta))
        row.set_activatable(True)  # row tap -> that profile (§2.3)
        row.set_size_request(-1, 56)  # manager row height (spec layout)
        row.pubkey = pubkey  # house row grammar (FollowsListView)

        avatar = Adw.Avatar(size=32, text=name or pubkey[:8], show_initials=True)
        if prof.get("picture"):
            # Static images only — animated profile pics stay in ProfileView.
            from ..renderer import ContentRenderer, ImageLoader

            if not ContentRenderer.is_video_url(prof["picture"]):
                ImageLoader.load_avatars(prof["picture"], avatar.set_custom_image)
        row.add_prefix(avatar)
        # Row-suffix Unmute: flat icon button (FollowsList DM-button grammar),
        # ≥44x44 tap target (Phosh, §6).
        btn_unmute = Gtk.Button(
            icon_name=resolve_icon(UNMUTE_ICON_CANDIDATES), css_classes=["flat"]
        )
        btn_unmute.set_valign(Gtk.Align.CENTER)
        btn_unmute.set_size_request(44, 44)
        btn_unmute.set_tooltip_text(vocab.text("unmute_btn_label"))
        vocab.attach(btn_unmute, "unmute_btn_label")
        btn_unmute.connect("clicked", lambda b, pk=pubkey: self.unmute_one(pk))
        row.add_suffix(btn_unmute)

        # TTL-cached metadata fetch so name/avatar fill in on arrival (house
        # pattern — the mute list is often older than the profile cache).
        self.main_window.client.fetch_profile(pubkey)

        self.list_box.append(row)
        self.list_rows.append(row)

    def _subtitle_text(self, ident, entry_meta):
        parts = [ident]
        added_at = (entry_meta or {}).get("added_at")
        if added_at:
            when = time.strftime("%b %d", time.localtime(int(added_at)))
            parts.append(vocab.text("mute_meta_muted_date", date=when))
        else:
            parts.append(vocab.text("mute_meta_unknown_date"))
        # Explicit literals per source (the vocab-layer wiring guard scans
        # for `vocab.text("<key>"` call sites — a dict indirection hides them).
        source = (entry_meta or {}).get("source")
        if source == "profile":
            parts.append(vocab.text("mute_meta_source_profile"))
        elif source == "manager":
            parts.append(vocab.text("mute_meta_source_manager"))
        elif source == "import":
            parts.append(vocab.text("mute_meta_source_import"))
        return " · ".join(parts)

    # ----------------------------------------------------------------- actions

    def _on_row_activated(self, _list, row):
        # Row tap opens that profile (spec §2.3 / edge case 'tapping a muted
        # row opens their profile — Unmute is right there'). Warning rows
        # carry no pubkey and are inert.
        pk = getattr(row, "pubkey", None)
        if pk:
            self.main_window.show_profile(pk)

    def unmute_one(self, pubkey):
        """Per-row Unmute (mute-ux-v1 §2.3): removes from the list, publishes,
        toast with Undo — same pre-action snapshot mechanism as the profile
        pill (the meta entry is pruned by set_mute_state)."""
        mw = self.main_window
        snapshot = mw.db.get_mute_state()  # exact prior dict of sets (Undo)
        if not mw.client.unmute_user(pubkey):
            return
        prof = mw.db.get_profile(pubkey) or {}
        name = prof.get("display_name") or prof.get("name") or (
            hex_to_npub(pubkey) or pubkey
        )
        toast = Adw.Toast(title=vocab.text("unmuted_toast", name=name))
        toast.set_button_label(vocab.text("mute_undo_label"))
        toast.set_timeout(5)
        toast.set_priority(Adw.ToastPriority.HIGH)

        def _undo(_toast):
            mw.db.set_mute_state(snapshot)
            mw.client.publish_mute_list()
            self._schedule_reload()

        toast.connect("button-clicked", _undo)
        mw.add_toast(toast)
        self._schedule_reload()

    def _confirm_unmute_all(self, _btn):
        """Bulk unmute sits behind a confirm dialog (§2.3 decision — bulk
        actions get confirmation, one-tap is for one-target actions) naming
        the count and the undo surface (a one-pubkey Undo lives on the row)."""
        n = len(self.main_window.db.get_mute_state().get("p") or ())
        if not n:
            return
        dialog = Adw.AlertDialog(
            heading=vocab.text("unmute_all_label"),
            body=vocab.text("unmute_all_confirm_body", n=n),
        )
        dialog.add_response("cancel", vocab.text("cancel_btn_label"))
        dialog.add_response("unmute_all", vocab.text("unmute_all_label"))
        dialog.set_response_appearance("unmute_all", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_unmute_all_response)
        dialog.present(self.main_window)

    def _on_unmute_all_response(self, dialog, response):
        if response != "unmute_all":
            return
        snapshot = self.main_window.db.get_mute_state()
        if not self.main_window.client.unmute_all():
            return
        toast = Adw.Toast(title=vocab.text("unmute_all_done_toast"))
        toast.set_button_label(vocab.text("mute_undo_label"))
        toast.set_timeout(5)
        toast.set_priority(Adw.ToastPriority.HIGH)

        def _undo(_toast):
            self.main_window.db.set_mute_state(snapshot)
            self.main_window.client.publish_mute_list()
            self._schedule_reload()

        toast.connect("button-clicked", _undo)
        self.main_window.add_toast(toast)
        self._schedule_reload()
