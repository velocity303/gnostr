# src/ui/sidebar.py
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk, Pango

from .. import vocab


class Sidebar(Gtk.Box):
    """Sidebar (spec relays-and-settings-v1 §C, trimmed): navigation menu +
    signer row + a compact footer status row of same-size symbolic
    icons [tor] [network] [filter toggle] | [logout], horizontally centered
    (spec update 8def2ab: the FLX1 rounded bottom bezel clips a left-aligned
    cluster).

    The Relay Activity expander, key-health label, Back Up Key button and
    Logout text button were REMOVED here: relay activity and key backup now
    live in Settings (RELSET-3), key-health warnings ride an AdwBanner on
    the main window (tux Q5), and logout is the footer icon + an
    Adw.AlertDialog confirmation (tux Q3)."""

    def __init__(self, main_window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.main_window = main_window

        # Header Bar
        h = Adw.HeaderBar()
        h.set_show_end_title_buttons(False)
        # Settings gear. emblem-system-symbolic is gone from current
        # Adwaita/Papirus (GNOME renamed the emblem set); preferences-system-
        # symbolic resolves in the org.gnome.Platform runtime AND host
        # themes (tier-2 probe-verified 2026-12).
        sb = Gtk.Button(icon_name="preferences-system-symbolic")
        sb.connect("clicked", self.on_settings_clicked)
        h.pack_end(sb)
        self.append(h)

        # Navigation Menu
        self.menu_list = Gtk.ListBox(css_classes=["navigation-sidebar"])
        self.menu_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.menu_list.set_activate_on_single_click(True)
        self.menu_list.connect("row-activated", self.on_menu_selected)

        self.rows = {}
        items = [
            ("following", "My Feed", "system-users"),
            ("global", "Global Feed", "gnostr-globe"),
            ("profile", "Profile", "avatar-default"),
            # Find your people (nipw-find-your-people-v1): share card +
            # friend-add + opt-in interest packs.
            ("find_people", "Find your people", "contact-new"),
            ("search", "Search User", "system-search"),
            ("followers", "Follows", "network-transmit-receive"),
            ("messages", "Messages", "mail-unread"),
            # GNOSTR-FILES: file shelf (NIP-96). Always visible — the avatar-URL
            # friction it removes hits every new account, so it is not opt-in.
            # Bare base "folder": the loop below appends "-symbolic", so the
            # old "folder-symbolic" value built "folder-symbolic-symbolic" and
            # drew the broken glyph (GNOSTR-ICON pass 2026-12).
            ("files", "My Files", "folder"),
            ("groups", "Communities", "network-workgroup"),
            # NIPW P1 longform: opt-in Articles section (kind 30023).
            # Opening it opens the 30023 live sub; closing detaches it —
            # the kind-1 feeds are never affected (agentic-flood posture).
            ("articles", "Articles", "text-x-generic"),
            # NIPW1123-P3 zap-goals: opt-in Goals section (NIP-75 kind
            # 9041) — same posture as Articles (own live sub on open).
            # gnostr-goal, not money-symbolic: the loop below appends
            # "-symbolic" to these bases, so the old value built
            # "money-symbolic-symbolic" — unresolvable (and bare
            # money-symbolic is absent from the GNOME runtime too;
            # GNOSTR-ICON pass 2026-12, app-local glyph, ATTRIBUTION.md).
            ("goals", "Goals", "gnostr-goal"),
            # LN-WALLET (ln-wallet-ux-v1 §1.1): always visible — the
            # not-configured state is a first-class onboarding page.
            # gnostr-zap: app-local glyph (bare "money" stem has no
            # symbolic counterpart in the runtime, see goals note).
            ("wallet", "Wallet", "gnostr-zap"),
        ]

        for r_id, title, icon in items:
            r = Adw.ActionRow(title=title, icon_name=f"{icon}-symbolic")
            r.set_activatable(True)
            self.menu_list.append(r)
            self.rows[r_id] = r

        # NIPW P1 C2 opt-in gate: the Articles row starts HIDDEN (Librem5
        # sense: no empty-section noise). MainWindow reveals it via
        # set_articles_visible() once the user follows at least one author
        # that has a 30023 in the local DB, or a live 30023 from a followed
        # author arrives.
        self.rows["articles"].set_visible(False)
        # NIPW1123-P3 C-gate: the Goals row starts HIDDEN too — MainWindow
        # reveals it via set_goals_visible() (DB 9041 evidence from a
        # followed author, or a live 9041 arrival).
        self.rows["goals"].set_visible(False)

        # Unread-DM badge on the Messages row (hidden at 0). MainWindow
        # refreshes it via update_dm_badge() off gateway queries.
        self.dm_badge = Gtk.Label(label="0")
        self.dm_badge.add_css_class("badge")
        self.dm_badge.add_css_class("accent")
        self.dm_badge.hide()
        self.rows["messages"].add_suffix(self.dm_badge)

        # GNOSTR-SIDEBAR-SCROLL: with Articles/Goals revealed the row list
        # exceeds the Librem 5's height (1080x1440), so the pinned bottom
        # widgets (account button, footer) were clipped off-screen. The nav
        # list lives in a ScrolledWindow: hscroll NEVER, vscroll AUTOMATIC
        # (desktop shows no scrollbar chrome until the list actually
        # overflows). Touch drag + kinetic scrolling is native to
        # GtkScrolledWindow (built-in GtkTouchScrollGesture; kinetic is on
        # by default). GtkListBox is NOT GtkScrollable in GTK4 (GTK3 was),
        # so ScrolledWindow auto-wraps it in a GtkViewport — transparent for
        # row styling and reveal-gating (verified tier-2). vexpand replaces the old spacer Box: the
        # scroll region absorbs slack, keeping the account button and
        # status footer pinned at the bottom exactly as before.
        self.nav_scroll = Gtk.ScrolledWindow()
        self.nav_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.nav_scroll.set_hexpand(True)
        self.nav_scroll.set_vexpand(True)
        self.nav_scroll.set_child(self.menu_list)
        self.append(self.nav_scroll)

        # Account switcher (multi-account-switching-v1 §E): the signed-in
        # identity as a MenuButton above the footer. The popover lists every
        # registry account (tap = switch) plus Add account / Log out, and is
        # rebuilt on every open so it can never show a stale registry. Built
        # full-width so it stays tappable at phone width (~360 px).
        self.account_button = Gtk.MenuButton()
        self.account_button.set_hexpand(True)
        self.account_button.add_css_class("flat")
        self.account_button.set_tooltip_text("Switch account")
        _acct = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.account_avatar = Gtk.Image.new_from_icon_name("avatar-default-symbolic")
        self.account_name = Gtk.Label(label="Account")
        self.account_name.set_ellipsize(Pango.EllipsizeMode.END)
        self.account_name.set_hexpand(True)
        self.account_name.set_xalign(0)
        _acct.append(self.account_avatar)
        _acct.append(self.account_name)
        self.account_button.set_child(_acct)
        self.account_popover = Gtk.Popover()
        self.account_popover.set_child(Gtk.Box())
        self.account_button.set_popover(self.account_popover)
        # GtkMenuButton is NOT a GtkToggleButton in GTK 4.20+ (runtime 51):
        # "toggled" does not exist there (crash on startup, phone-found 2026-12-29).
        # House signal for active-state is notify::active (same as Adw.SwitchRow,
        # see dialogs.py relay Enabled switch).
        self.account_button.connect("notify::active", self._on_account_button_toggled)
        self._account_rows = {}  # ActionRow -> pubkey (popover is rebuilt often)
        self.append(self.account_button)

        # Connected remote signer (NIP-46, P2 #15) — hidden unless a bunker
        # backend is active. Shows which signer holds the key + disconnect.
        self.signer_row = Adw.ActionRow(title="Signer", subtitle="remote signer")
        self.signer_row.set_visible(False)
        disc = Gtk.Button(label="Disconnect", valign=Gtk.Align.CENTER)
        disc.connect("clicked", self.on_disconnect_signer_clicked)
        self.signer_row.add_suffix(disc)
        self.menu_list.append(self.signer_row)

        # Footer status row: [tor icon] [network status icon] [logout icon].
        # All same-size symbolic icons; the cluster is CENTERED (spec update
        # 8def2ab) and does not reserve slots — with the tor icon hidden the
        # remaining two icons re-center rather than leaving a gap.
        self.status_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.status_row.set_halign(Gtk.Align.CENTER)
        self.tor_icon = Gtk.Image.new_from_icon_name(self._tor_icon_name())
        self.tor_icon.set_visible(False)
        self.status_row.append(self.tor_icon)
        # Network status: a themed symbolic icon (was a colored emoji). State
        # is carried by CSS classes, same pattern as the tor icon — the emoji
        # glyphs rendered identically in B/W themes and could not be themed.
        self.status_icon = Gtk.Image.new_from_icon_name(
            self._net_icon_name("DISCONNECTED")
        )
        self.status_icon.add_css_class("warning")
        self.status_icon.set_tooltip_text(
            vocab.text("net_status", state="disconnected")
        )
        self.status_row.append(self.status_icon)
        # FILTER-ICON (keyword-filter-v1 §8): word-filter reveal toggle,
        # moved off the feed status bar (chip crowded the mobile header).
        # Sits in the network status area next to the connection glyph.
        # FeedView.update_filter_toggle() pushes the per-feed count here;
        # hidden while nothing is filtered. Tap flips the session reveal
        # (never persisted) — same semantics the chip had.
        # view-reveal/view-conceal are runtime-verified glyphs (see
        # tests/runtime-icons-51.txt) that read at 16-24px on 720p.
        self.filter_button = Gtk.Button(icon_name="view-conceal-symbolic")
        self.filter_button.add_css_class("flat")
        self.filter_button.set_size_request(44, 44)  # Librem 5 touch target
        self.filter_button.set_visible(False)
        self.filter_button.connect("clicked", self.on_filter_toggle_clicked)
        self.status_row.append(self.filter_button)
        # GNOSTR-RELAYSTATUS: relay health indicator. Reuses the network-server
        # glyph the Global Feed used to carry (the feed now shows a globe). This
        # is the quiet, on-demand replacement for the recurring top-of-window
        # relay-sync/failure toasts: normal = dim/neutral, warning = colored +
        # a corner badge when any relay has an error; hover tooltip summarizes,
        # click opens a popover listing each relay's error + last publish state
        # so users troubleshoot without UX interference. Same status-area slot +
        # 44px touch target as the filter toggle (the muted-posts precedent).
        self.relay_button = Gtk.MenuButton()
        self.relay_button.add_css_class("flat")
        self.relay_button.set_size_request(44, 44)  # Librem 5 touch target
        self.relay_button.set_tooltip_text("All relays connected")
        _relay_ov = Gtk.Overlay()
        self.relay_icon = Gtk.Image.new_from_icon_name("network-server-symbolic")
        self.relay_icon.add_css_class("dim-label")
        _relay_ov.set_child(self.relay_icon)
        # dialog-warning-symbolic is runtime-verified (tests/runtime-icons-51.txt).
        self.relay_badge = Gtk.Image.new_from_icon_name("dialog-warning-symbolic")
        self.relay_badge.add_css_class("warning")
        self.relay_badge.set_halign(Gtk.Align.END)
        self.relay_badge.set_valign(Gtk.Align.END)
        self.relay_badge.set_visible(False)
        _relay_ov.add_overlay(self.relay_badge)
        self.relay_button.set_child(_relay_ov)
        self.relay_popover = Gtk.Popover()
        # GNOSTR-RELAYSTATUS-FIX: seed the popover with the healthy row so it
        # can never open blank — an empty Gtk.Box was the default until the
        # first status refresh landed, and any refresh miss left the user
        # clicking an empty panel.
        self._rebuild_relay_popover([])
        self.relay_button.set_popover(self.relay_popover)
        self.status_row.append(self.relay_button)
        # Logout (tux Q3): a real button (not a bare icon), visually
        # separated from the informational status glyphs by the group
        # spacing, tooltip "Log out". Click opens the confirm dialog on
        # MainWindow — never logs out directly.
        sep = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        sep.set_margin_top(6)
        sep.set_margin_bottom(6)
        self.status_row.append(sep)
        self.logout_button = Gtk.Button(icon_name="system-log-out-symbolic")
        self.logout_button.set_tooltip_text("Log out")
        self.logout_button.add_css_class("flat")
        self.logout_button.set_size_request(44, 44)
        self.logout_button.connect("clicked", self.on_logout_clicked)
        self.status_row.append(self.logout_button)
        self.append(self.status_row)
        # STATUS-LONGPRESS: hover tooltips are unreachable on touch-only
        # devices, so a long-press anywhere on the status cluster (tor /
        # network glyphs, empty row space) opens a summary popover: network
        # state, Tor, signer, relay health. The row's buttons (filter /
        # relay / logout) consume their own presses, so the gesture never
        # competes with them.
        self._relay_issues = []
        self._status_info_popover = Gtk.Popover()
        self._status_info_popover.set_parent(self.status_row)
        _status_long = Gtk.GestureLongPress.new()
        _status_long.connect("pressed", self._on_status_long_press)
        self.status_row.add_controller(_status_long)

    @staticmethod
    def _tor_icon_name():
        # A.0/C2 resolve_icon pattern; last candidate is the guaranteed
        # fallback. Single resolved name across states — state is carried
        # by CSS class + tooltip (no new icon assets shipped).
        TOR_ICON_CANDIDATES = (
            "network-vpn-symbolic",
            "network-server-symbolic",
        )
        try:
            from .icons import resolve_icon

            return resolve_icon(TOR_ICON_CANDIDATES)
        except Exception:
            return TOR_ICON_CANDIDATES[-1]

    @staticmethod
    def _net_icon_name(state):
        # Same resolve_icon pattern as the tor icon / FAB icon (house rule:
        # never hard-code a glyph that can be absent on Phosh). State is
        # carried by CSS class + tooltip, so one resolved name serves all.
        NET_ICON_CANDIDATES = (
            "network-transmit-receive-symbolic",
            "network-wireless-symbolic",
            "network-server-symbolic",
        )
        try:
            from .icons import resolve_icon

            return resolve_icon(NET_ICON_CANDIDATES)
        except Exception:
            return NET_ICON_CANDIDATES[-1]

    def update_tor_icon(
        self, state, proxy_enabled, onion_count, reason="ok", host="", port=0
    ):
        """Tor-state indicator (spec §A.2.3). state is the TorState value
        string; called from MainWindow on tor-state-changed and at startup."""
        from gnostr.util.tor_state import TorState

        visible = proxy_enabled or onion_count > 0
        self.tor_icon.set_visible(visible)
        if not visible:
            return
        self.tor_icon.remove_css_class("dim-label")
        self.tor_icon.remove_css_class("warning")
        if state == TorState.REACHABLE.value:
            self.tor_icon.set_tooltip_text(f"Tor proxy reachable ({host}:{port})")
        elif state == TorState.DOWN.value:
            self.tor_icon.add_css_class("warning")
            if reason == "auth":
                tip = "SOCKS proxy requires authentication (unsupported)"
            else:
                tip = vocab.text("tor_tip_down")
            self.tor_icon.set_tooltip_text(tip)
        else:  # DISABLED
            self.tor_icon.add_css_class("dim-label")
            self.tor_icon.set_tooltip_text(vocab.text("tor_tip_off"))

    def update_filter_toggle(self, count, reveal):
        """FILTER-ICON: FeedView pushes the per-feed word-filter count here
        (network status area). States: count <= 0 -> hidden; mute active ->
        eye-with-slash; reveal on -> plain eye. The tooltip carries the
        count so the number stays reachable without the bulky chip."""
        if count <= 0:
            self.filter_button.set_visible(False)
            return
        if reveal:
            self.filter_button.set_icon_name("view-reveal-symbolic")
            self.filter_button.set_tooltip_text("Showing filtered posts — tap to hide")
        else:
            self.filter_button.set_icon_name("view-conceal-symbolic")
            self.filter_button.set_tooltip_text(
                f"{count} posts filtered — tap to show them"
            )
        self.filter_button.set_visible(True)

    def on_filter_toggle_clicked(self, _btn):
        """Flip the session reveal (keyword-filter-v1 §8: never persisted,
        gone on restart) and let MainWindow rebind the feed. getattr-guarded
        so duck-typed FakeWindow harnesses keep working (house rule)."""
        from .. import shield_settings as cs

        cs.set_word_reveal(not cs.get_word_reveal())
        handler = getattr(self.main_window, "on_word_reveal_toggle", None)
        if callable(handler):
            handler()

    # --- GNOSTR-RELAYSTATUS relay health indicator -------------------------

    def set_relay_status(self, issues):
        """Relay-status indicator in the footer status row.

        `issues` is a list of dicts {relay, error, last_publish} describing the
        relays currently in a failed/degraded state (empty = healthy). Normal
        state is a dim neutral glyph; any issue flips it to the warning color
        plus a corner badge and summarizes the count in the tooltip. The
        popover lists every relay's error + last publish state so the user can
        troubleshoot on demand. This is the quiet replacement for the old
        top-of-window relay-sync/failure toasts (GNOSTR-RELAYSTATUS).
        """
        issues = [i for i in (issues or []) if i]
        self._relay_issues = issues
        warning = bool(issues)
        # Clear both state classes first (same discipline as update_status) so a
        # healthy glyph never keeps a stale warning color after recovery.
        self.relay_icon.remove_css_class("dim-label")
        self.relay_icon.remove_css_class("warning")
        if warning:
            self.relay_icon.add_css_class("warning")
            self.relay_badge.set_visible(True)
            n = len(issues)
            self.relay_button.set_tooltip_text(
                f"{n} relay problem{'s' if n != 1 else ''} — tap for details"
            )
        else:
            self.relay_icon.add_css_class("dim-label")
            self.relay_badge.set_visible(False)
            self.relay_button.set_tooltip_text("All relays connected")
        self._rebuild_relay_popover(issues)

    def _rebuild_relay_popover(self, issues):
        """Rebuild the click popover from the current issue list. Rebuilt on
        every state change (like the account popover) so it can never show a
        stale failure set. Long wss:// hosts wrap on the phone (G13 wrap
        contract: WORD_CHAR + max_width_chars(1)).

        NOTE: build the replacement child *before* touching the popover.
        set_child() unparents the previous child itself; a manual
        old.unparent() beforehand left the popover holding a dangling
        pointer whenever anything below raised (Gtk.Clamp doesn't exist —
        it's Adw.Clamp), and the next rebuild then unparented whatever
        widget had reused that memory — FeedView's box, blanking the feed.
        """
        clamp = Adw.Clamp()
        clamp.set_maximum_size(320)
        clamp.set_orientation(Gtk.Orientation.HORIZONTAL)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(12)
        box.set_margin_end(12)
        if not issues:
            ok = Gtk.Label(label="All relays connected")
            ok.add_css_class("dim-label")
            ok.set_xalign(0)
            box.append(ok)
        else:
            for it in issues:
                box.append(self._relay_issue_row(it))
        clamp.set_child(box)
        self.relay_popover.set_child(clamp)
        clamp.show()

    def _relay_issue_row(self, it):
        """One relay's detail row: host (heading), error, last publish state."""
        row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        host = Gtk.Label(xalign=0)
        host.add_css_class("heading")
        host.set_wrap(True)
        host.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        host.set_max_width_chars(1)
        host.set_text(str(it.get("relay") or "Relay"))
        row.append(host)
        err = Gtk.Label(xalign=0)
        err.set_wrap(True)
        err.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        err.set_max_width_chars(1)
        err.set_text(str(it.get("error") or "Error"))
        row.append(err)
        pub = it.get("last_publish")
        if pub:
            publbl = Gtk.Label(xalign=0)
            publbl.add_css_class("dim-label")
            publbl.set_wrap(True)
            publbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            publbl.set_max_width_chars(1)
            publbl.set_text(f"Last publish: {pub}")
            row.append(publbl)
        return row

    # --- STATUS-LONGPRESS: touch-reachable status summary -------------------

    def _on_status_long_press(self, gesture, x, y):
        self._rebuild_status_info_popover()
        self._status_info_popover.popup()

    def _rebuild_status_info_popover(self):
        """Fresh summary on every open (same no-stale-data discipline as the
        relay popover): network state, Tor, signer, relay health. Long hosts
        wrap per the G13 wrap contract (WORD_CHAR + max_width_chars(1))."""
        clamp = Adw.Clamp()
        clamp.set_maximum_size(320)
        clamp.set_orientation(Gtk.Orientation.HORIZONTAL)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(12)
        box.set_margin_end(12)

        def _row(title, value, dim=True):
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            t = Gtk.Label(label=title)
            t.add_css_class("heading")
            t.set_xalign(0)
            row.append(t)
            v = Gtk.Label(xalign=1)
            v.set_wrap(True)
            v.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            v.set_max_width_chars(1)
            v.set_hexpand(True)
            if dim:
                v.add_css_class("dim-label")
            v.set_text(str(value))
            row.append(v)
            return row

        box.append(
            _row("Network", self.status_icon.get_tooltip_text() or "unknown")
        )
        if self.tor_icon.get_visible():
            box.append(_row("Tor", self.tor_icon.get_tooltip_text() or "active"))
        if self.signer_row.get_visible():
            box.append(_row("Signer", self.signer_row.get_subtitle() or ""))
        issues = getattr(self, "_relay_issues", [])
        if issues:
            n = len(issues)
            box.append(_row("Relays", f"{n} problem{'' if n == 1 else 's'}", dim=False))
            for it in issues:
                box.append(self._relay_issue_row(it))
        else:
            box.append(_row("Relays", "all connected"))
        clamp.set_child(box)
        self._status_info_popover.set_child(clamp)
        clamp.show()

    def append_relay_log(self, line):
        """No-op shim (spec §C): the Relay Activity log moved to the
        Settings → Relays page (RELSET-3), which subscribes to
        `relay-log-updated` directly. main.py keeps routing the signal here
        so the sidebar class API stays stable for existing callers/tests."""
        return None

    def on_settings_clicked(self, b):
        self.main_window.on_settings_clicked()

    def on_menu_selected(self, listbox, row):
        for r_id, row_obj in self.rows.items():
            if row == row_obj:
                self.main_window.on_menu_selected(r_id)
                break

    def on_logout_clicked(self, b):
        # Confirmation lives on MainWindow (it owns the transient parent for
        # the Adw.AlertDialog); the sidebar never logs out directly.
        self.main_window.confirm_logout()

    def on_disconnect_signer_clicked(self, b):
        self.main_window.on_disconnect_signer()

    def set_signer_status(self, label):
        """Show/hide the connected-signer row (P2 #15). label=None hides."""
        if label is None:
            self.signer_row.set_visible(False)
        else:
            self.signer_row.set_subtitle(label)
            self.signer_row.set_visible(True)

    # --- account switcher (multi-account-switching-v1 §E) -------------------

    @staticmethod
    def _npub_stub(pk):
        """npub prefix…suffix label (spec §E fallback identity)."""
        try:
            from ..nostr_utils import hex_to_npub

            npub = hex_to_npub(pk or "")
        except Exception:
            npub = None
        if npub:
            return f"{npub[:12]}…{npub[-6:]}"
        return (pk or "")[:12]

    def update_account_identity(self):
        """Refresh the switcher button from the active account. Called by
        MainWindow after every login / switch / logout; safe when logged
        out (falls back to the generic label)."""
        pk = getattr(self.main_window.client, "my_pubkey", None)
        self.account_avatar.set_from_icon_name("avatar-default-symbolic")
        if not pk:
            self.account_name.set_text("Account")
            return
        name = ""
        pic = None
        try:
            for acc in self.main_window.client.list_accounts():
                if acc.get("pubkey") == pk:
                    name = (acc.get("display_name") or acc.get("name") or "").strip()
                    pic = acc.get("picture")
                    break
        except Exception:
            pass
        self.account_name.set_text(name or self._npub_stub(pk))
        if pic:
            try:
                from ..renderer import ImageLoader

                ImageLoader.load_avatars(pic, self.account_avatar.set_custom_image)
            except Exception:
                pass

    def _on_account_button_toggled(self, button, *args):
        # Rebuild on open: the registry changes at any time (add / remove /
        # switch) and the popover must never go stale.
        if button.get_active():
            self._rebuild_account_popover()

    def _rebuild_account_popover(self):
        mw = self.main_window
        try:
            accounts = mw.client.list_accounts()
        except Exception:
            accounts = []
        current = getattr(mw.client, "my_pubkey", None)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_size_request(260, -1)  # phone-width friendly, never cramped
        lst = Gtk.ListBox()
        lst.set_selection_mode(Gtk.SelectionMode.NONE)
        lst.set_activate_on_single_click(True)
        self._account_rows = {}
        for acc in accounts:
            pk = acc.get("pubkey") or ""
            name = (acc.get("display_name") or acc.get("name") or "").strip()
            row = Adw.ActionRow(
                title=name or self._npub_stub(pk), subtitle=self._npub_stub(pk)
            )
            row.set_activatable(True)
            av = Gtk.Image.new_from_icon_name("avatar-default-symbolic")
            pic = acc.get("picture")
            if pic:
                try:
                    from ..renderer import ImageLoader

                    ImageLoader.load_avatars(pic, av.set_custom_image)
                except Exception:
                    pass
            # Adw.ActionRow has add_prefix()/add_suffix(), never set_* —
            # set_prefix raised AttributeError and the popover stayed blank
            # (phone-found 2026-12-29, same pass as the MenuButton fix).
            row.add_prefix(av)
            if pk == current:
                row.add_suffix(Gtk.Image.new_from_icon_name("object-select-symbolic"))
            self._account_rows[row] = pk
            lst.append(row)
        lst.connect("row-activated", self._on_account_row_activated)
        box.append(lst)
        box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        add_btn = Gtk.Button(label="Add account", css_classes=["flat"])
        add_btn.connect("clicked", self._on_account_add_clicked)
        box.append(add_btn)
        out_btn = Gtk.Button(label="Log out", css_classes=["flat"])
        out_btn.connect("clicked", self._on_account_logout_clicked)
        box.append(out_btn)
        self.account_popover.set_child(box)

    def _on_account_row_activated(self, _lst, row):
        pk = self._account_rows.get(row)
        self.account_button.set_active(False)
        if pk:
            self.main_window.switch_to_account(pk)

    def _on_account_add_clicked(self, _btn):
        self.account_button.set_active(False)
        # Reuses the existing LoginDialog flow (spec §E 'Add account');
        # perform_login tail registers the new account + makes it current.
        self.main_window.on_login_clicked(None)

    def _on_account_logout_clicked(self, _btn):
        self.account_button.set_active(False)
        self.main_window.confirm_logout()

    def update_status(self, state):
        """Network status icon state. `state` is the connection status string
        (CONNECTED / WARNING / DISCONNECTED / unknown). Color comes from CSS
        classes (registered by the GnostrApp CSS provider), tooltip from the
        plain-text state — the emoji this replaced could not be themed."""
        css = {"CONNECTED": "success", "WARNING": "warning"}.get(state, "error")
        self.status_icon.remove_css_class("success")
        self.status_icon.remove_css_class("warning")
        self.status_icon.remove_css_class("error")
        self.status_icon.add_css_class(css)
        self.status_icon.set_tooltip_text(vocab.text("net_status", state=state.lower()))

    def update_dm_badge(self, count):
        """Show the unread-DM count on the Messages row; hidden at 0."""
        if count > 0:
            self.dm_badge.set_text(str(count))
            self.dm_badge.show()
        else:
            self.dm_badge.hide()

    def set_articles_visible(self, visible):
        """Reveal/hide the opt-in Articles row (NIPW P1 C2 gate). Hidden
        until the user follows at least one 30023 author — MainWindow
        computes the evidence in _refresh_articles_row / live arrivals."""
        row = self.rows.get("articles")
        if row is not None:
            row.set_visible(bool(visible))

    def set_goals_visible(self, visible):
        """Reveal/hide the opt-in Goals row (NIPW1123-P3 gate, same posture
        as set_articles_visible): hidden until the user follows at least
        one 9041 author (DB evidence / live arrival)."""
        row = self.rows.get("goals")
        if row is not None:
            row.set_visible(bool(visible))
