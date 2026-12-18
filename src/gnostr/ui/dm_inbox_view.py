# src/gnostr/ui/dm_inbox_view.py
"""DM inbox — the Messages page (spec: docs/specs/nip44-nip17-dms.md, UI
contract from @linux-desktop-researcher).

Layout: AdwClamp -> GtkListBox of Adw.ActionRow (64px min-height, 40px
avatar, name + short npub subtitle, last-message preview, relative
timestamp, unread dot). Rows activate into DMThreadView via
main_window.show_dm_thread.

Data: the DM gateway only (client.dm_gateway.get_conversations /
total_unread) — never crypto, never the UI thread doing decryption. Live
refresh rides the client's `dm-conversations-updated` signal (emitted after
the gateway persists a rumor), so the inbox updates when a DM arrives.

Skeleton: 3 fixed 64px shimmer rows shown until the FIRST gateway query
result arrives — removed on that result, never on a timer (contract).
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk, Pango

from ..nostr_utils import hex_to_npub
from .icons import resolve_icon
from .peer_actions import PeerActions, make_identity_button

SKELETON_ROWS = 3
ROW_MIN_HEIGHT = 64
AVATAR_SIZE = 40
NEW_MSG_ICON_CANDIDATES = (
    "mail-message-new-symbolic",
    "chat-message-new-symbolic",
    "list-add-symbolic",
)


def format_relative_time(ts):
    """Compact relative timestamp (now / Nm / Nh / Nd, then a date) — same
    caption style PostWidget uses for feed cards."""
    if not ts:
        return ""
    try:
        import datetime as _dt
        import time as _time

        diff = _time.time() - float(ts)
        if diff < 60:
            return "now"
        mins = int(diff / 60)
        if mins < 60:
            return f"{mins}m"
        hours = int(diff / 3600)
        if hours < 24:
            return f"{hours}h"
        days = int(diff / 86400)
        if days < 30:
            return f"{days}d"
        return _dt.datetime.fromtimestamp(int(ts), _dt.timezone.utc).strftime("%b %d")
    except Exception:
        return ""


class DMInboxView(Gtk.Box):
    def __init__(self, main_window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.main_window = main_window
        self.list_rows = []
        self._skeleton_rows = []
        self._gateway_result_seen = False

        # Toolbar row (house style: plain Gtk.Box upper-left, like
        # FollowersListView / ProfileView). NAV-BACKBUTTON: no manual back — MainWindow._push_page wraps the
        # page so the NavigationView injects the automatic back (DM-2
        # two-backs discipline).
        back_row = Gtk.Box(spacing=12, halign=Gtk.Align.START)
        self.btn_refresh = Gtk.Button(
            icon_name="view-refresh-symbolic", css_classes=["flat"]
        )
        self.btn_refresh.set_tooltip_text("Reload conversations")
        self.btn_refresh.connect("clicked", self._on_refresh_clicked)
        back_row.append(self.btn_refresh)
        # A1: New Message button (third flat button) -> recipient picker.
        self.btn_new_message = Gtk.Button(
            icon_name=resolve_icon(NEW_MSG_ICON_CANDIDATES), css_classes=["flat"]
        )
        self.btn_new_message.set_tooltip_text("New message")
        self.btn_new_message.connect(
            "clicked", lambda b: main_window.show_dm_recipient()
        )
        back_row.append(self.btn_new_message)
        self.append(back_row)

        self.title_label = Gtk.Label(
            label="Messages", xalign=0, css_classes=["heading"]
        )
        self.append(self.title_label)

        # ListBox inside an AdwClamp (contract) inside a ScrolledWindow.
        self.list_box = Gtk.ListBox()
        self.list_box.set_selection_mode(Gtk.SelectionMode.NONE)
        self.list_box.set_activate_on_single_click(True)
        self.list_box.add_css_class("boxed-list")
        self.list_box.connect("row-activated", self._on_row_activated)

        self.clamp = Adw.Clamp()
        self.clamp.set_maximum_size(720)
        self.clamp.set_tightening_threshold(504)
        self.clamp.set_child(self.list_box)

        self.scroll = Gtk.ScrolledWindow()
        self.scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scroll.set_vexpand(True)
        self.scroll.set_child(self.clamp)
        self.append(self.scroll)

        self._empty_page = None  # A4 StatusPage while an empty result is shown

        self._append_skeleton()

        # Live refresh: the client emits dm-conversations-updated after the
        # gateway persists a rumor (inbound or our own outbound self-copy).
        main_window.client.connect("dm-conversations-updated", self._on_dm_updated)
        # mute-ux-v1 §4.1: muting/unmuting a peer re-filters this list too
        # (same skip-if-unrealized guard as _on_dm_updated).
        main_window.client.connect("mute-list-updated", self._on_mute_updated)
        # An inbound row is stored as ciphertext and rewritten to plaintext by
        # the decrypt worker; without this the preview keeps showing the raw
        # base64 blob until the next conversation update.
        svc = getattr(main_window.client, "dm_service", None)
        if svc is not None:
            self._decrypted_handler = svc.connect(
                "dm-decrypted", lambda *a: self._on_dm_updated(None, None)
            )

        self.reload()

    # ------------------------------------------------------------------
    # skeleton
    # ------------------------------------------------------------------

    def _append_skeleton(self):
        """3 fixed 64px shimmer rows (no per-row GtkSpinner — contract)."""
        for _ in range(SKELETON_ROWS):
            row = Adw.ActionRow()
            row.set_activatable(False)
            bar = Gtk.Box(css_classes=["dm-skeleton"])
            bar.set_size_request(-1, ROW_MIN_HEIGHT - 16)
            bar.set_vexpand(False)
            row.set_child(bar)
            row.set_size_request(-1, ROW_MIN_HEIGHT)
            self.list_box.append(row)
            self._skeleton_rows.append(row)

    def _remove_skeleton(self):
        for row in self._skeleton_rows:
            self.list_box.remove(row)
        self._skeleton_rows = []

    # ------------------------------------------------------------------
    # data
    # ------------------------------------------------------------------

    def _gateway(self):
        return getattr(self.main_window.client, "dm_gateway", None)

    def _on_refresh_clicked(self, _btn=None):
        """Refresh button: re-REQ the kind-4 subscription (pull fresh rumors
        from the relays) AND rebuild rows from the local gateway. The plain
        reload() only reads SQLite; without the re-subscribe a freshly opened
        inbox never learns about messages that arrived while it was closed."""
        try:
            self.main_window.client.subscribe_dm()
        except Exception:
            pass
        self.reload()

    def reload(self):
        """Query the gateway and rebuild rows. The skeleton is removed on the
        FIRST gateway result — never on a timer (contract)."""
        gw = self._gateway()
        if gw is None:
            # No gateway yet (not logged in / no DMs seen): keep the skeleton
            # rather than pretending an empty inbox is a real result.
            return
        convs = gw.get_conversations(50)
        # mute-ux-v1 §4.1 (Q2: full inbox filter shipped, not badge-only):
        # conversations with muted peers are hidden — client convention,
        # NIP-51 is silent. Messages are never deleted; the thread stays
        # reachable via the peer's profile.
        muted = self.main_window.db.get_mute_state().get("p") or set()
        if muted:
            convs = [c for c in convs if c["peer_pk"] not in muted]
        self._gateway_result_seen = True
        self._remove_skeleton()
        for r in self.list_rows:
            self.list_box.remove(r)
        self.list_rows = []

        if not convs:
            # A4: empty-state StatusPage with a New Message pill. Renders
            # ONLY when a real gateway result has been seen AND it is empty
            # — the skeleton stays authoritative pre-gateway (never fake an
            # empty result).
            self._show_empty_state()
        else:
            self._remove_empty_state()
            for conv in convs:
                row = self._make_row(conv)
                self.list_box.append(row)
                self.list_rows.append(row)

        self.main_window.update_dm_badge()

    def _show_empty_state(self):
        self._remove_empty_state()
        page = Adw.StatusPage(
            icon_name="mail-unread-symbolic",
            title="No messages yet",
            description="Start a conversation — tap New Message.",
        )
        pill = Gtk.Button(label="New Message", css_classes=["pill", "suggested-action"])
        pill.connect("clicked", lambda b: self.main_window.show_dm_recipient())
        page.set_child(pill)
        self._empty_page = page
        self.scroll.set_child(page)

    def _remove_empty_state(self):
        if self._empty_page is not None:
            self._empty_page = None
        self.scroll.set_child(self.clamp)

    def _make_row(self, conv):
        pk = conv["peer_pk"]
        prof = self.main_window.db.get_profile(pk) or {}
        name = prof.get("display_name") or prof.get("name") or pk[:8]
        npub = hex_to_npub(pk) or pk
        row = Adw.ActionRow()
        row.set_activatable(True)
        row.set_size_request(-1, ROW_MIN_HEIGHT)
        row.pubkey = pk

        # GNOSTR-DMNAV: the identity block (avatar + name + npub) is a
        # button that opens the counterparty's profile — strangers in DMs
        # must be reachable. Long-press (touch) / right-click (desktop) on
        # the row or the identity opens the peer menu (View Profile /
        # Copy npub / Copy pubkey). Row tap elsewhere still opens the
        # thread (unchanged).
        pa = PeerActions(self.main_window, pk)
        pic = prof.get("picture")
        if pic:
            from ..renderer import ContentRenderer

            if ContentRenderer.is_video_url(pic):
                pic = None
        row.add_prefix(make_identity_button(pa, name, npub, pic))
        pa.attach(row)
        row._peer_actions = pa

        # Unread dot (prefix, after the identity) — only for unread conversations.
        if conv.get("unread_count"):
            dot = Gtk.Label(label="●")
            dot.add_css_class("dm-unread-dot")
            dot.set_valign(Gtk.Align.CENTER)
            row.add_prefix(dot)

        preview = Gtk.Label(label=(conv.get("preview") or "")[:80])
        preview.add_css_class("dim-label")
        preview.set_ellipsize(Pango.EllipsizeMode.END)
        preview.set_max_width_chars(24)
        preview.set_xalign(0)
        row.add_suffix(preview)

        ts = Gtk.Label(label=format_relative_time(conv.get("last_ts")))
        ts.add_css_class("dim-label")
        ts.add_css_class("caption")
        ts.set_valign(Gtk.Align.CENTER)
        row.add_suffix(ts)

        # Kick off metadata fetch (TTL-cached) so name/avatar fill in live.
        self.main_window.client.fetch_profile(pk)
        return row

    # ------------------------------------------------------------------
    # signals
    # ------------------------------------------------------------------

    def _on_row_activated(self, list_box, row):
        pa = getattr(row, "_peer_actions", None)
        if pa is not None and pa.long_pressed():
            # Release right after a long-press: the peer menu owns this tap.
            return
        pk = getattr(row, "pubkey", None)
        if pk:
            self.main_window.show_dm_thread(pk)

    def _on_dm_updated(self, client, peer_pk):
        # A popped view stays connected to the client signal; skip work when
        # this view is no longer in the widget tree.
        if self.get_parent() is None:
            return
        # One signal per updated conversation; a DM flood (spam bursts hit
        # many peers) would reload the whole row list per signal — same
        # O(N^2) churn the FYP pack list had (FLX1 report). Coalesce.
        self._schedule_reload()

    def _on_mute_updated(self, client=None, peer_pk=None):
        # mute-ux-v1 §4.1: the mute list changed — re-apply the muted-peer
        # hide (and refresh the badge, which excludes muted conversations).
        if self.get_parent() is None:
            return
        self._schedule_reload()

    def _schedule_reload(self):
        if getattr(self, "_reload_pending", False):
            return
        self._reload_pending = True

        def _do():
            self._reload_pending = False
            self.reload()
            return False

        GLib.idle_add(_do)
