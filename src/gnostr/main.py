#!/usr/bin/env python3
import json
import os
import sys
import threading
import time
import traceback

import gi

import gnostr

from . import failure_copy, media_resolver, proxy_env, video_policy, vocab
from . import yt_cookies
from .client import NostrClient
from .database import Database
from .dialogs import LoginDialog, RelayPreferencesWindow
from .key_manager import (
    KeyManager,
    load_key_for_async,
    migrate_legacy_key,
    run_off_main,
)
from .renderer import ContentRenderer, ImageLoader, VideoPlayer, _vlog
from .service.feed_model import follow_set_is_empty
from .ui import nav as nav_util
from .ui.feed_view import FeedView
from .ui.image_stage import ImageViewStage
from .ui.post_widget import CWStubWidget, PostWidget, TrustStubWidget
from .ui.sidebar import Sidebar
from .ui.video_stage import VideoStage
from .util import collapse as collapse_util

# Ensure package imports work when run as __main__
if __name__ == "__main__":
    # Add parent directory to sys.path so `import gnostr` works
    parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if parent not in sys.path:
        sys.path.insert(0, parent)

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango


class _GlibTimer:
    """AppDataStore timer_factory handle (NIPW1207-P1): wraps a GLib timeout
    so the store's timer.cancel() actually cancels — a raw source id has no
    .cancel(), and a stale debounce timer would fire publish_now early and
    then again when its replacement fires (duplicate publish)."""

    def __init__(self, delay, callback):
        self._callback = callback
        self._id = GLib.timeout_add(max(1, int(delay * 1000)), self._fire)

    def _fire(self):
        self._id = None
        cb, self._callback = self._callback, None
        if cb is not None:
            cb()
        return False

    def cancel(self):
        if self._id is not None:
            GLib.source_remove(self._id)
            self._id = None
        self._callback = None


def _glib_timer(delay, callback):
    """GLib-based timer factory: appdata publishes land on the main loop."""
    return _GlibTimer(delay, callback)


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.set_title("gnostr")
        self.set_default_size(950, 700)

        self.db = Database()
        self.client = NostrClient(self.db)
        # VID-CODEC: one-shot runtime codec probe (cached in the client_state
        # kv store under the runtime-signature key); the yt-dlp format chain
        # is built from the ranked policy. Never blocks startup — the
        # renderer falls back to a lazy in-memory probe if this fails.
        # Gst.init already ran in do_activate before this window exists.
        try:
            video_policy.init(kv_get=self.db._kv_get, kv_set=self.db._kv_set)
        except Exception as e:
            print(f"video_policy init failed: {e}")
        # VID-COOKIES: yt-dlp cookies-file setting rides the same kv store.
        # Never blocks startup; without init the renderer simply never adds
        # --cookies (cookies_args degrades to no args).
        try:
            yt_cookies.init(kv_get=self.db._kv_get, kv_set=self.db._kv_set)
        except Exception as e:
            print(f"yt_cookies init failed: {e}")
        # VID-CODEC: play-site toast for yt-dlp/mux failures (was silent).
        VideoPlayer.set_error_reporter(self._video_error_toast)
        # NIP-29 groups (spec nipw-communities-v1 §4): persistence behind the
        # groups-enabled GSettings flag (default TRUE — the feature is
        # additive; flag-off leaves no groups tables touched).
        if self._groups_enabled():
            try:
                self.client.get_groups_gateway()
            except Exception:
                pass
        self.client.connect("event-received", self.on_event_received)
        self.client.connect("quote-event-received", self.on_quote_event_received)
        self.client.connect("status-changed", self.on_status_changed)
        self.client.connect("contacts-updated", self.on_contacts_updated)
        self.client.connect("profile-updated", self.on_profile_updated)
        self.client.connect("metrics-updated", self.on_metrics_updated)
        # EMOJI-TALLY (audit t_f330cafe item 3): emoji reactions now ride
        # their own per-emoji signal instead of the heart integer.
        self.client.connect("reactions-updated", self.on_reactions_updated)
        self.client.connect("zap-received", self.on_zap_received)
        self.client.connect("publish-result", self.on_publish_result)
        self.client.connect("relay-log-updated", self.on_relay_log_updated)
        self.client.connect("dm-unreachable", self.on_dm_unreachable)
        # NIPW-UA 3.7 (spec legible-failures-v1 §4/§3): the failure card owns
        # these two channels; publish failures ride the existing
        # publish-result signal already connected above.
        self.client.connect("subscribe-failed", self.on_subscribe_failed)
        self.client.connect("device-queue-updated", self.on_device_queue_updated)
        # relay-roles-v2 §5: repeated blocked refusals => suggest removing the
        # relay from Write (client emits once per relay per session).
        self.client.connect("relay-write-suggest", self.on_relay_write_suggest)
        # RELAY-AUTOSYNC: the periodic drift reconcile held back at least
        # one destructive merge (it never guesses) — one toast per distinct
        # conflict set, the manual Import stays the user's override.
        self.client.connect("relay-sync-conflicts", self.on_relay_sync_conflicts)
        # GNOSTR-RELAYSTATUS: a relay re-establishing clears its stale advisory
        # so the status-bar indicator recovers (the client clears its own
        # last-error on CONNECTED; this clears the MainWindow-side note).
        self.client.connect("relay-connected", self.on_relay_connected)
        # NIPW-P1 (NIP-B7/BUD-03): read-side Blossom recovery for dead
        # content-addressed media. The resolver is fed by the client's
        # kind-10063 relay traffic and consulted from the media loaders'
        # worker threads — the UI thread is never blocked by it.
        media_resolver.configure(self.client.fetch_blossom_servers)
        self.client.connect("blossom-servers-updated", media_resolver.on_blossom_event)
        # tor-v1-status (spec §A.2): sidebar icon + one-time toasts.
        self.client.connect("tor-state-changed", self.on_tor_state_changed)
        # A.2.1 item 2: any proxy-* GSettings change re-probes immediately.
        # Keep the Gio.Settings ref on self — a dropped ref unregisters the
        # signal handler.
        from gnostr import proxy_settings as _ps

        self._proxy_settings = _ps.watch_changes(self.client.on_proxy_setting_changed)
        # trust-shield-v1 §7: trust-shield-* GSettings changes reset client
        # session state (provider switch purges other providers' ranks).
        from gnostr import trust_settings as _ts

        def _trust_changed(key=None):
            self.client.on_trust_setting_changed(key)
            # GNOSTR-CURATE-P1: scoring on/off changes whether the raw/
            # filtered pill applies at all — keep it honest live.
            fv = getattr(self, "feed_view", None)
            if fv is not None:
                fv.update_raw_pill()

        self._trust_settings = _ts.watch_changes(_trust_changed)
        # Community Shield (proposal P1): community-shield GSettings change
        # re-runs the flag-gated client pull; feed rebind happens here when the
        # ACTIVE set membership actually changes (flag-off stays inert).
        from gnostr import shield_settings as _cs

        self._shield_settings = _cs.watch_changes(self._on_shield_flag_changed)
        self._shield_state = None  # (own_state, active_records); rebuilt on demand
        self._shield_signature = None  # active coord tuple (rebind trigger)
        # GNOSTR-MAINSTALL: mute-sets recompute runs off the main loop —
        # debounce coalescer + single-flight guard (see _on_mute_sets_signal).
        self._shield_recompute_pending = False
        self._shield_recompute_inflight = False
        self._shield_rebind_pending = False
        self.client.connect("mute-list-updated", self._on_mute_list_updated)
        self.client.connect("mute-sets-updated", self._on_mute_sets_signal)
        # Mute Carrier Bridge (proposal P3): friend 10000 landings rebind the
        # same feed filter path (flag-gated inside the handler).
        self.client.connect("friend-lists-updated", self._on_mute_sets_signal)
        # Toast dedup flag (A.2.4): one toast per DOWN/DISABLED episode,
        # re-armed only by a transition back to REACHABLE.
        self._tor_toast_shown = False
        # NOTE: backfill-done is connected AFTER feed_view is constructed below —
        # referencing self.feed_view here crashed MainWindow.__init__ at startup.
        # Poll-delivered DMs must move the sidebar badge even while the user
        # sits on the feed (inbox/thread views only refresh while visible).
        self.client.connect(
            "dm-conversations-updated", lambda *_: self.update_dm_badge()
        )

        self.priv_key = None
        self.pub_key = None
        self.active_feed_type = "following"
        # GNOSTR-CURATE-P1 (spec §5 S2): Global Feed raw/filtered toggle —
        # session state, client-side only (no REQ when flipped).
        self._global_raw = False
        self.event_widgets = {}
        # GNOSTR-CWFILTER: session-persistent revealed ids for collapsed
        # content-warning cards (rebuilt widgets stay expanded until relaunch).
        self._cw_revealed = set()
        self.active_profile_pubkey = None

        # 1. Root: Toast Overlay
        self.toast_overlay = Adw.ToastOverlay()
        self.set_content(self.toast_overlay)

        # Key-health banner (tux Q5, spec §C follow-up): replaces the
        # sidebar key-health label the §C trim removed. Sits above the
        # stack so it is visible on every app page; hidden when the key is
        # healthy (or the signer is remote — NIP-49 backup is local-only).
        self._root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.key_banner = Adw.Banner(
            title="Your key isn't backed up",
            button_label="Back up",
        )
        self.key_banner.set_revealed(False)
        self.key_banner.connect("button-clicked", self._on_key_banner_backup)
        self._root_box.append(self.key_banner)
        # VID-S1: VideoStage overlay — the in-app expand covers the whole
        # window content (root_box is its child); toasts live in the outer
        # ToastOverlay so they always stay above the stage. Hidden until
        # enter(); the exit button routes through VideoPlayer.stage_exit.
        self.stage_overlay = Gtk.Overlay()
        self.stage_overlay.set_child(self._root_box)
        self.video_stage = VideoStage(
            on_exit=lambda: VideoPlayer.stage_exit(self),
            # VID-S3: play/pause moved to the stage chrome button — it
            # drives the same toggle_play path the card frame tap used.
            on_toggle_play=lambda: VideoPlayer.stage_toggle_play(self),
        )
        self.stage_overlay.add_overlay(self.video_stage)

        # IMGZOOM: fullscreen image viewer — same overlay slot as the video
        # stage (added after it so it paints on top), hidden until a tap on
        # an inline image opens it.
        self.image_stage = ImageViewStage()
        self.stage_overlay.add_overlay(self.image_stage)
        self.toast_overlay.set_child(self.stage_overlay)
        # VID-S2: idle-inhibit bookkeeping — MainWindow owns the single IDLE
        # inhibit while the stage shows a playing video (screen must not
        # blank mid-playback). Renderer calls _sync_video_idle_inhibit on
        # stage enter/exit and staged play/pause transitions.
        self._video_inhibit_held = False
        self._video_inhibit_token = None

        # 2. Main Stack (inside the root box, below the banner)
        # vexpand is REQUIRED: Gtk.Box gives slack space only to vexpand
        # children, so without it the stack renders at natural height and
        # the bottom of the window stays blank (footer icons stranded
        # mid-screen, feed half-height). Before the banner wrapper the
        # stack was the ToastOverlay's direct child and filled by default.
        self.main_stack = Adw.ViewStack()
        self.main_stack.set_vexpand(True)
        self._root_box.append(self.main_stack)
        # NIPW-UA 3.7 (spec legible-failures-v1 §1): the plain-language failure
        # card — docked above the content stack so it is visible on every page,
        # carries every publish/subscribe failure, and starts hidden. Raw
        # OK/CLOSED frames move into its Details drawer: same information,
        # lower prominence (power users lose nothing).
        from gnostr.ui.failure_card import FailureCard

        self.failure_card = FailureCard(self)
        self.failure_card.set_retry_handler(self._on_failure_retry)
        # insert_child_above() is GTK 4.16 and crashes the phone's older
        # Platform; iterate to the sibling before main_stack and insert
        # failure_card there (GTK 4.0 portable).
        _prev = None
        for _child in self._root_box:
            if _child is self.main_stack:
                break
            _prev = _child
        self._root_box.insert_child_after(self.failure_card, _prev)

        # FAB Button — place on the split view's content page via its own overlay.
        # "edit-create-symbolic" is NOT in Adwaita/Phosh (verified: absent from
        # symbolic/actions/), so the FAB rendered with the wrong/fallback glyph.
        # Standard compose-new glyph in GNOME is the pencil-on-paper
        # document-edit-symbolic; document-new-symbolic is the + fallback.
        self.fab_post = Gtk.Button(
            icon_name=self._resolve_fab_icon(),
            css_classes=["suggested-action", "pill"],
        )
        self.fab_post.set_valign(Gtk.Align.END)
        self.fab_post.set_halign(Gtk.Align.END)
        self.fab_post.set_margin_bottom(20)
        self.fab_post.set_margin_end(20)
        self.fab_post.connect("clicked", self.on_fab_post_clicked)
        self.fab_post.set_visible(False)

        # 3. App View: Split View
        self.split_view = Adw.NavigationSplitView()
        bp = Adw.Breakpoint.new(
            Adw.BreakpointCondition.new_length(
                Adw.BreakpointConditionLengthType.MAX_WIDTH, 800, Adw.LengthUnit.SP
            )
        )
        bp.add_setter(self.split_view, "collapsed", True)
        self.add_breakpoint(bp)

        # UI Components
        self.sidebar = Sidebar(self)
        self.sidebar_page = Adw.NavigationPage(title="Menu", tag="sidebar")
        self.sidebar_page.set_child(self.sidebar)
        self.split_view.set_sidebar(self.sidebar_page)
        # GNOSTR-RELAYSTATUS: transient relay advisories (sync conflict /
        # sub-limit / write-suggest) merged with the client's own per-relay
        # error map to drive the status-bar indicator. Keyed by relay url, or
        # the "__sync__" sentinel for the global autosync-conflict note.
        self._relay_notes = {}
        self._refresh_relay_indicator()

        self.feed_view = FeedView(self)
        # Expose the feed's touch-activation cooldown to widgets via the window
        # ref so renderer/post_widget can consult it with a getattr guard (None
        # on non-feed pages keeps their handlers inert). Reset on feed switch.
        self.scroll_gate = None
        self.feed_view._scroll_gate.reset()
        self.scroll_gate = self.feed_view._scroll_gate
        # Must come after FeedView exists (see note above the client wiring).
        self.client.connect("backfill-done", self.feed_view.on_backfill_done)
        self.content_nav = Adw.NavigationView()

        # Overlay wraps the navigation view, FAB floats on top
        self.content_overlay = Gtk.Overlay()
        self.content_overlay.set_child(self.content_nav)
        self.content_overlay.add_overlay(self.fab_post)
        # The FAB composes a NEW post — it is noise on every other page (DM
        # thread/inbox, profile, thread detail). Drive visibility from the
        # nav stack: only the root feed page shows it. notify::visible-page
        # fires on push AND pop, so back-navigation restores it automatically.
        self.content_nav.connect("notify::visible-page", self._update_fab_visibility)

        # NavigationPage contains the overlay — split_view expects a NavigationPage
        self.feed_page = Adw.NavigationPage(title="Content", child=self.content_overlay)
        self.content_nav.push(self.feed_view)
        self.split_view.set_content(self.feed_page)

        # 4. Login View
        self.login_page = Adw.StatusPage(
            title="Welcome", icon_name="avatar-default-symbolic"
        )
        lb = Gtk.Button(label="Login", css_classes=["pill", "suggested-action"])
        lb.connect("clicked", self.on_login_clicked)
        bx = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=18,
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
        )
        # multi-account-switching-v1 §E: registry accounts unlock with a tap
        # (per-account keyring slot — no nsec re-typing). The manual Login
        # entry below stays as the fallback for lost/missing keys.
        self.saved_accounts_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=6,
            halign=Gtk.Align.CENTER,
        )
        bx.append(self.saved_accounts_box)
        bx.append(lb)
        ca = Gtk.Button(label="Create account", css_classes=["pill"])
        ca.connect("clicked", self.on_create_account_clicked)
        bx.append(ca)
        cs = Gtk.Button(label="Connect Signer (bunker)", css_classes=["pill"])
        cs.connect("clicked", self.on_connect_signer_clicked)
        bx.append(cs)
        # P3 #16: NIP-06 is `unrecommended` by its own NIP — the entry point
        # is labelled power-user and the dialog repeats the warning.
        dv = Gtk.Button(
            label="Derive from seed phrase (power user)", css_classes=["flat"]
        )
        dv.connect("clicked", self.on_derive_key_clicked)
        bx.append(dv)
        self._refresh_saved_accounts()
        self.login_page.set_child(bx)

        # 5. Assemble Stack
        self.main_stack.add_named(self.login_page, "login")
        self.main_stack.add_named(self.split_view, "app")

        self.detect_display_metrics()
        # Startup keyring lookup runs OFF the main thread (startup-hang fix):
        # Secret.password_lookup_sync blocks the GTK main loop until the D-Bus
        # secret service answers — multi-second on cold boot, INDEFINITELY on a
        # locked keyring, worse through the Flatpak portal. The login page is
        # the neutral startup state; a saved key switches to the app view from
        # the completion callback (_on_startup_key).
        self.main_stack.set_visible_child_name("login")
        # Double-activation guard: a manual login started while the lookup is
        # in flight wins — the late callback must not clobber it.
        self._startup_login_superseded = False
        self._startup_keyring_lookup()

        GLib.idle_add(self.client.connect_all)
        # tor-v1: paint the icon at startup (no tor-state-changed fires when
        # the state never changes, e.g. proxy disabled with onion relays
        # configured — A.2.4 wants the DISABLED toast once per session).
        self._refresh_tor_icon()
        self.on_tor_state_changed(self.client, self.client.tor_state.value)
        GLib.timeout_add_seconds(300, self.on_auto_refresh)
        # Surface publishes that never got a relay OK (~30s expiry, sweep every 15s).
        GLib.timeout_add_seconds(15, self._sweep_publishes)
        # req-budget-v1 §3.1/§4.3: expire TTL'd queued subs and timed-out parked
        # subs (drop + surface via §6) and admit any that now fit. 10s cadence
        # so a parked mandatory sub's bounded wait (30s) and a queued search's
        # TTL (60s) are honoured even with no other relay activity.
        GLib.timeout_add_seconds(10, self._sweep_sub_budgets)

        # Populate the feed from the DB right away so Back never lands on a blank
        # feed (the startup subscribe is a no-op until relays connect; on_status_changed
        # re-runs switch_feed once the first relay is live).
        self._feed_live = False
        # Startup feed-freshness state (spec Phase B): the hold window routes
        # gap-fill events to the pill instead of flushing inline; the pulled
        # flag guards "exactly one freshness REQ per startup".
        self._freshness_hold = 0.0
        self._freshness_pulled = False

    def _sync_video_idle_inhibit(self):
        """VID-S2: hold a Gtk.Application IDLE inhibit while the VideoStage
        is showing a live, playing video, and release it whenever the stage
        is hidden, the video is paused, or its pipeline is gone.

        Idempotent — safe to call from every staged play/pause transition
        (renderer routes them here via video._video_state_cb). Phosh uses
        the same Application-level inhibit, so phone screen-blank policy is
        covered without any platform-specific branch.
        """
        app = self.get_application()
        if app is None:
            return
        stage = getattr(self, "video_stage", None)
        playing = False
        if stage is not None and stage.is_staged():
            video = stage.staged_video()
            if (
                video is not None
                and getattr(video, "_pipeline", None) is not None
                and getattr(video, "_is_playing", False)
            ):
                playing = True
        if playing and not self._video_inhibit_held:
            # inhibit() returns an opaque token; uninhibit() takes THAT
            # token (GTK4 signature: uninhibit(token), not
            # uninhibit(window, flags)) — keep it for the release path.
            self._video_inhibit_token = app.inhibit(
                self, Gtk.ApplicationInhibitFlags.IDLE, "video playing"
            )
            self._video_inhibit_held = True
            _vlog("🎬 [VID-S2] idle inhibit HELD (video playing)")
        elif not playing and self._video_inhibit_held:
            app.uninhibit(self._video_inhibit_token)
            self._video_inhibit_token = None
            self._video_inhibit_held = False
            _vlog("🎬 [VID-S2] idle inhibit RELEASED")

    def detect_display_metrics(self):
        is_phone = False
        try:
            display = Gdk.Display.get_default()
            monitors = display.get_monitors()
            if monitors.get_n_items() > 0:
                monitor = monitors.get_item(0)
                geo = monitor.get_geometry()
                scale = monitor.get_scale_factor()
                if geo.width < 600:
                    is_phone = True
                    target_width = geo.width * scale
                    ImageLoader.MAX_WIDTH = int(target_width)
                    # Phone form factor (phosh): the 950x700 default gets
                    # clamped to a partial-height window, leaving a blank
                    # band under the app (footer icons appeared mid-screen).
                    # Maximize so the sidebar footer sits at the screen edge.
                    self.maximize()
                else:
                    ImageLoader.MAX_WIDTH = 800
        except Exception:
            ImageLoader.MAX_WIDTH = 800
        # VID-S3 (strategy Option D): detach-to-window is a desktop-only
        # affordance — Phosh never sees the button. Same form-factor signal
        # the vocab defaults below use. Guarded because this method is
        # ast-extracted onto minimal stubs in tests (and stays robust if
        # metrics are ever probed before the stage is built).
        stage = getattr(self, "video_stage", None)
        if stage is not None:
            stage.set_detach_available(not is_phone)
        # NIPW-UA vocabulary pass: first-run form-factor defaults
        # (desktop ON / mobile OFF), applied exactly once per install.
        vocab.ensure_defaults(is_phone=is_phone)

    def on_settings_clicked(self):
        win = RelayPreferencesWindow(self.client, self)
        # Key-health banner (tux Q5): a backup made from Settings → Account
        # must clear the banner when the window closes.
        win.connect("close-request", lambda *_: (self._refresh_key_banner(), False)[0])
        win.present()

    def confirm_logout(self):
        """Logout confirmation (spec §C / tux Q3): single AdwAlertDialog,
        default focus Cancel, destructive 'Log out'. Cancel keeps the
        session; only the logout response runs the existing flow.
        'Delete account data' (spec nipw-accounts-v1 §2) additionally wipes
        every local row owned by this account (kv buckets, outbox, group
        membership, following, DMs, relay config bucket)."""
        dialog = Adw.AlertDialog(
            heading="Log out of gnostr?",
            body=(
                "Your feed cache stays on this device; you'll need your "
                "key or password to sign back in."
            ),
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("purge", "Delete account data")
        dialog.add_response("logout", "Log out")
        dialog.set_response_appearance("purge", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_response_appearance("logout", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _resp(d, response):
            if response == "logout":
                self.on_logout_clicked()
            elif response == "purge":
                self.on_logout_clicked(purge=True)

        dialog.connect("response", _resp)
        dialog.present(self)

    def _refresh_key_banner(self):
        """Key-health banner (tux Q5): shown whenever a LOCAL key is loaded
        and no backup has ever been verified. Replaces the sidebar key-health
        label the §C trim removed; 'Back up' opens Settings → Account.
        BACKUP-DISMISS: the per-account 'Ignore backup warning' opt-out
        silences this nag (never the manual Back Up Key action)."""
        from . import key_health

        ignore = bool(getattr(self.client, "ignore_backup_warning", False))
        self.key_banner.set_revealed(
            key_health.backup_warning_needed(
                self.pub_key, key_health.last_backup_verified(), ignore
            )
        )

    def _on_key_banner_backup(self, _banner):
        win = RelayPreferencesWindow(self.client, self)
        win.connect("close-request", lambda *_: (self._refresh_key_banner(), False)[0])
        try:
            win.set_visible_page(win.account_page)
        except Exception:
            pass
        win.present()

    def on_menu_selected(self, r_id):
        if r_id in ("global", "following"):
            # NAV-BACKBUTTON: selecting a feed must land the user ON the feed.
            # A pushed page (article, thread, ...) used to survive the switch
            # and stay on top — on desktop with no way back, that read as a
            # dead click. Pop the nav stack back to the feed root first.
            self._pop_to_feed_root()
            self.switch_feed(r_id)
        elif r_id == "profile":
            if self.pub_key:
                self.show_profile(self.pub_key)
        elif r_id == "find_people":
            self.show_find_people()
        elif r_id == "search":
            self.show_search_dialog()
        elif r_id == "followers":
            if self.pub_key:
                self.show_follows(self.pub_key)
        elif r_id == "messages":
            if self.pub_key:
                self.show_dm_inbox()
        elif r_id == "groups":
            self.show_groups()
        elif r_id == "articles":
            self.show_articles()
        elif r_id == "goals":
            self.show_goals()
        elif r_id == "files":
            if self.pub_key:
                self.show_my_files()
        elif r_id == "wallet":
            # LN-WALLET: not pub_key-gated — the onboarding page must
            # render for logged-out users too (ln-wallet-ux-v1 §1.2).
            self.show_wallet()
        self.split_view.set_show_content(True)

    def _push_page(self, title, view):
        """Push a page on content_nav with the guaranteed back affordance.

        EVERY pushed page goes through here (NAV-BACKBUTTON): toolbar-less
        views are wrapped in an AdwToolbarView so the NavigationView injects
        its automatic back button + the page title — on desktop that header
        is the ONLY back affordance (phones also have the edge-swipe). The
        automatic back is the only back: pushed views must never construct a
        manual go-previous button (DM-2 two-backs discipline). Contract lives
        in ui/nav.make_nav_page.
        """
        page = nav_util.make_nav_page(title, view)
        self.content_nav.push(page)
        return page

    def _pop_to_feed_root(self):
        """Pop content_nav back to the root feed page (see ui/nav.pop_to_root)."""
        nav_util.pop_to_root(self.content_nav, self.feed_view)

    @staticmethod
    def _groups_enabled():
        try:
            from gi.repository import Gio

            # Missing-schema probe before Settings.new: an absent compiled
            # schema aborts GLib fatally, not catchable (see util/collapse).
            source = Gio.SettingsSchemaSource.get_default()
            if (
                source is None
                or source.lookup("tech.livingonlinux.gnostr", True) is None
            ):
                return True  # same hard fallback as the except branch
            return Gio.Settings.new("tech.livingonlinux.gnostr").get_boolean(
                "groups-enabled"
            )
        except Exception:
            return True

    def show_articles(self):
        """Open the opt-in Articles section (NIPW P1 longform, kind 30023).

        Opening this row IS the opt-in: the live 30023 sub opens when the
        page maps and closes when it detaches — the kind-1 feed subs are
        never broadened (agentic-flood posture).
        """
        try:
            from gnostr.ui.articles_page import ArticlesPage
        except ImportError:
            from .ui.articles_page import ArticlesPage

        view = ArticlesPage(self)
        self._push_page("Articles", view)

    def show_article_reader(self, card):
        """Push the long-form reader for one ArticleCard (kind 30023)."""
        try:
            from gnostr.ui.articles_page import ArticleReaderPage
        except ImportError:
            from .ui.articles_page import ArticleReaderPage

        view = ArticleReaderPage(self, card)
        title = getattr(card, "title", None) or "Article"
        self._push_page(title, view)

    def open_article_address(self, coordinate: str) -> bool:
        """MOBILE-ART-P2 (mobile-articles-v1 §4.3): deep-link seam — open the
        reader for one article address ``30023:<pubkey>:<d>``.

        The seam only: notification delivery and gnostr: URI registration are
        Phase 3. A DB hit parses and pushes the reader immediately; a miss
        issues exactly ONE one-shot REQ (same pattern as the renderer.py
        nlogpost backfill) and the reader opens on arrival via
        on_quote_event_received. Malformed input returns False silently;
        relay-offline leaves the seam silent (a caller may toast — this
        seam never does).
        """
        parts = coordinate.split(":", 2) if isinstance(coordinate, str) else []
        if len(parts) != 3 or parts[0] != "30023":
            return False
        pk, d = parts[1], parts[2]
        # 64 lowercase hex, same acceptance as longform._HEX64 (uppercase hex
        # would never match stored pubkeys on hit or REQ). Constant inlined:
        # ast-extract harnesses exec this body without main.py's imports.
        if len(pk) != 64 or not d or any(c not in "0123456789abcdef" for c in pk):
            return False
        address = f"30023:{pk}:{d}"
        pending = getattr(self, "_deeplink_pending", None)
        if pending is None:
            pending = self._deeplink_pending = set()
        try:
            ev = self.db.get_event_by_a(30023, pk, d)
        except Exception:
            ev = None  # db unavailable counts as a miss -> REQ path
        if ev is not None:
            try:
                from gnostr.longform import parse_article_event
            except ImportError:
                from .longform import parse_article_event
            card = parse_article_event(ev)
            if card is None:
                return False  # stored row is not a parseable article
            self.show_article_reader(card)
            return True
        if address in pending:
            return True  # one REQ already in flight for this address
        pending.add(address)
        try:
            self.client.request_once(
                f"deeplink_{d[:8]}",
                {"kinds": [30023], "authors": [pk], "#d": [d], "limit": 1},
            )
        except Exception as e:
            print(f"[Deeplink] article REQ error: {e}")
            pending.discard(address)
            return False
        return True

    def show_drafts(self):
        """Open the read-only drafts list (NIP-37 31234; no composer in P1)."""
        try:
            from gnostr.ui.articles_page import DraftsPage
        except ImportError:
            from .ui.articles_page import DraftsPage

        view = DraftsPage(self)
        self._push_page("Drafts", view)

    def show_my_posts(self):
        """Push the signed-in user's own published 30023 list."""
        try:
            from gnostr.ui.articles_page import AuthorArticlesPage
        except ImportError:
            from .ui.articles_page import AuthorArticlesPage

        view = AuthorArticlesPage(self, self.pub_key, "My Posts")
        self._push_page("My Posts", view)

    def show_author_articles(self, pubkey):
        """Push one author's published 30023 list (profile Articles entry)."""
        try:
            from gnostr.ui.articles_page import AuthorArticlesPage
        except ImportError:
            from .ui.articles_page import AuthorArticlesPage

        view = AuthorArticlesPage(self, pubkey, "Articles")
        self._push_page("Articles", view)

    def show_tracked_articles(self):
        """Push the curated tracked-author merged feed. The tracked list
        is read here (MainWindow owns the GSettings key; the page never
        names GSettings itself)."""
        try:
            from gnostr.ui.articles_page import AuthorArticlesPage
        except ImportError:
            from .ui.articles_page import AuthorArticlesPage

        view = AuthorArticlesPage(
            self, None, "Tracked", tracked_list=self.get_tracked_authors()
        )
        self._push_page("Tracked", view)

    @staticmethod
    def _tracked_settings():
        """Gio.Settings for the app schema, or None when the compiled schema
        is absent — a missing schema aborts GLib fatally, not catchable, so
        probe first (same discipline as _groups_enabled)."""
        try:
            from gi.repository import Gio

            source = Gio.SettingsSchemaSource.get_default()
            if (
                source is None
                or source.lookup("tech.livingonlinux.gnostr", True) is None
            ):
                return None
            return Gio.Settings.new("tech.livingonlinux.gnostr")
        except Exception:
            return None

    def get_tracked_authors(self):
        """Curated tracked pubkeys (GSettings string array, [] on any
        failure — the Tracked page degrades to an empty list)."""
        settings = self._tracked_settings()
        if settings is None:
            return []
        try:
            return [str(x) for x in (settings.get_strv("tracked-authors") or [])]
        except Exception:
            return []

    def set_tracked_authors(self, pubkeys):
        settings = self._tracked_settings()
        if settings is None:
            return
        try:
            settings.set_strv(
                "tracked-authors", [str(x) for x in (pubkeys or [])]
            )
        except Exception:
            pass

    def show_goals(self):
        """Open the opt-in Goals section (NIPW1123-P3, NIP-75 kind 9041).

        Opening this row IS the opt-in: GoalsPage opens the live 9041
        section sub on map and CLOSEs it on unmap (the longform
        open/close_article_section contract); the kind-1 feed subs are
        never broadened.
        """
        try:
            from gnostr.ui.goals_page import GoalsPage
        except ImportError:
            from .ui.goals_page import GoalsPage

        view = GoalsPage(self)
        self._push_page("Goals", view)

    def show_groups(self):
        """Open the Communities page (NIP-29 group registry)."""
        try:
            from gnostr.ui.groups_page import GroupsPage
        except ImportError:
            from .ui.groups_page import GroupsPage

        view = GroupsPage(self)
        self._push_page("Communities", view)

    def show_wallet(self):
        """Open the Wallet page (LN-WALLET, ln-wallet-ux-v1): NWC balance,
        budget meter, paste/scan-invoice pay with per-payment confirm.
        Same push pattern as the files page; the page itself switches
        onboarding / connecting / connected states."""
        try:
            from gnostr.ui.wallet_page import WalletPage
        except ImportError:
            from .ui.wallet_page import WalletPage

        view = WalletPage(self)
        self._push_page("Wallet", view)

    def show_my_files(self):
        """Open the My Files shelf (GNOSTR-FILES: NIP-96 upload/list/delete).

        The file server (nip96-server-url, default nostrcheck.me) turns a
        local picture into a hosted URL in one flow — profile editor and
        composer both consume the same nip96 module.
        """
        try:
            from gnostr.ui.my_files_page import MyFilesPage
        except ImportError:
            from .ui.my_files_page import MyFilesPage

        view = MyFilesPage(self)
        self._push_page("My Files", view)

    def show_group_detail(self, relay, group_id, name=None, invite=None):
        """Open one community (preview-gated join flow lives in the page)."""
        try:
            from gnostr.ui.groups_page import GroupDetailPage
        except ImportError:
            from .ui.groups_page import GroupDetailPage

        view = GroupDetailPage(self, relay, group_id, name=name, invite=invite)
        self._push_page(name or group_id, view)

    def sync_follows(self):
        """Push the DB following list to relays (kind-3) — the behavior the
        old sidebar 'Follow Sync' row had. Shared by own-profile surfaces
        (ProfileView button + FollowsListView sync button)."""
        if not self.client.sync_followers():
            self.add_toast(Adw.Toast(title="Follow Sync: not logged in"))
        else:
            self.add_toast(Adw.Toast(title=vocab.text("follow_sync_toast")))

    def show_follows(self, owner_pubkey):
        """Open the Follows list for any owner (own or foreign profile)."""
        try:
            from gnostr.ui.followers_list_view import FollowersListView
        except ImportError:
            from .ui.followers_list_view import FollowersListView

        is_own = owner_pubkey == self.pub_key
        view = FollowersListView(self, owner_pubkey, is_own=is_own)
        self._push_page("Follows", view)

    def show_muted(self):
        """Muted users manager (mute-ux-v1 §2.3): pushed page on content_nav
        (entered from Settings → Network → Muting → Manage)."""
        try:
            from gnostr.ui.muted_list_view import MutedListView
        except ImportError:
            from .ui.muted_list_view import MutedListView

        view = MutedListView(self)
        self._push_page(vocab.text("muted_users_row_title"), view)

    def _register_dm_thread(self, view):
        """mute-ux-v1 §5: MainWindow tracks live DM thread views so muting a
        peer from their profile can pop an open conversation back to the
        inbox (the thread is hidden from the inbox now)."""
        live = [v for v in getattr(self, "_open_dm_threads", []) if v is not view]
        live.append(view)
        self._open_dm_threads = live

    def _unregister_dm_thread(self, view):
        self._open_dm_threads = [
            v for v in getattr(self, "_open_dm_threads", []) if v is not view
        ]

    def pop_past_dm_thread(self, peer_pk):
        """mute-ux-v1 §5: mute from a profile while a DM thread with that peer
        is open → pop back to the inbox (the conversation is hidden there
        now; messages are never deleted). The usual arrival path is thread →
        profile, so pop the profile then the thread; if the thread is not
        directly under the profile (profile opened from the feed), stop after
        one pop — the inbox hides the conversation on its next reload."""
        thread = next(
            (
                v
                for v in getattr(self, "_open_dm_threads", [])
                if v.peer_pubkey == peer_pk and v.get_parent() is not None
            ),
            None,
        )
        if thread is None:
            return
        try:
            self.content_nav.pop()
        except Exception:
            return
        page = self.content_nav.get_visible_page()
        if page is not None and page.get_child() is thread:
            self.content_nav.pop()

    def show_find_people(self):
        """Find your people (spec nipw-find-your-people-v1 §9): share card +
        friend-add + opt-in interest packs, one NavigationPage (phosh
        posture — never a modal)."""
        try:
            from gnostr.ui.find_people import FindPeopleView
        except ImportError:
            from .ui.find_people import FindPeopleView

        view = FindPeopleView(self)
        self._push_page(vocab.text("fyp_title"), view)
        # Close the collapsed sidebar so the page is actually visible when
        # this is invoked outside on_menu_selected (which closes it for menu
        # taps). Harmless no-op when content is already shown.
        self.split_view.set_show_content(True)

    def show_dm_inbox(self):
        """Open the DM inbox (Messages page)."""
        try:
            from gnostr.ui.dm_inbox_view import DMInboxView
        except ImportError:
            from .ui.dm_inbox_view import DMInboxView

        view = DMInboxView(self)
        self._push_page("Messages", view)

    def show_dm_recipient(self):
        """Open the New Message recipient picker (spec Phase A2). Mirrors
        show_dm_inbox: a NavigationPage on content_nav, never a dialog —
        every DM surface here is a nav page (modals lose the shared back
        contract on Phosh)."""
        try:
            from gnostr.ui.dm_recipient_view import DmRecipientView
        except ImportError:
            from .ui.dm_recipient_view import DmRecipientView

        view = DmRecipientView(self)
        self._push_page("New Message", view)

    def show_dm_thread(self, peer_pubkey):
        """Open the DM conversation with one peer (from an inbox row)."""
        try:
            from gnostr.ui.dm_thread_view import DMThreadView
        except ImportError:
            from .ui.dm_thread_view import DMThreadView

        view = DMThreadView(self, peer_pubkey)
        self._push_page("DM", view)

    def update_dm_badge(self):
        """Refresh the sidebar unread-DM badge from the gateway.
        mute-ux-v1 §4.1: muted peers' conversations are excluded — the badge
        must not count messages from people the inbox hides."""
        gw = getattr(self.client, "dm_gateway", None)
        count = 0
        if gw is not None:
            try:
                count = gw.total_unread(exclude_peers=self._muted_pks())
            except Exception:
                count = 0
        self.sidebar.update_dm_badge(count)

    def _muted_pks(self):
        """Own mute list p set (mute-ux-v1). Empty when logged out or no
        mutes; never raises (badge/inbox paths run on hot UI moments)."""
        try:
            return set(self.db.get_mute_state().get("p") or ())
        except Exception:
            return set()

    def on_login_clicked(self, btn):
        self._startup_login_superseded = True
        LoginDialog(self.client, self).present()

    def on_connect_signer_clicked(self, btn):
        self._startup_login_superseded = True
        from .dialogs import ConnectSignerWindow

        ConnectSignerWindow(self.client, self).present()

    # --- multi-account-switching-v1 §E: startup / login list / switch ------

    def _startup_keyring_lookup(self):
        """Startup keyring scheduling (spec multi-account-switching-v1 §E).

        Registry present -> unlock current_account's per-account slot.
        Empty registry -> one-time legacy single-key migration on a worker
        thread, then unlock whatever it migrated. Both paths complete on the
        main thread via _on_startup_key; no sync Secret call ever touches the
        main loop (the startup-hang guarantee is unchanged)."""
        reg = getattr(self.client, "accounts_registry", None) or {}
        if reg:
            pk = getattr(self.client, "current_account", None) or next(iter(reg), None)
            if pk:
                load_key_for_async(pk, self._on_startup_key)
                return

        def _migrate():
            try:
                return migrate_legacy_key(
                    getattr(self.client, "accounts_registry", None) or {},
                    self.client.add_account,
                )
            except Exception:
                traceback.print_exc()
                return None

        run_off_main(_migrate, self._on_legacy_migrated)

    def _on_legacy_migrated(self, pk):
        """Migration completion: a migrated key unlocks immediately (its
        per-account slot was just written); nothing to migrate means the
        fresh-install (or bunker-only) path — same completion as no key."""
        if pk:
            load_key_for_async(pk, self._on_startup_key)
        else:
            self._on_startup_key(None)

    # -- GNOSTR-DEVICEHOOK: test-only navigation hook -----------------------
    # Armed only from GnostrApp.do_activate when the hidden --open-page /
    # --dump-page flags (or GNOSTR_TEST_DUMP_PAGE) are set; production runs
    # never call arm_test_hook. The tick waits for auto-login to land the
    # app view (the keyring read is async), then navigates once via the
    # same menu-row path a tap would use, then prints the visible page id
    # so a remote harness can verify which page is showing.

    def arm_test_hook(self, open_page, dump_page):
        """Poll for the app view, then dispatch/dump exactly once.

        Polls on a short timeout instead of hooking the login tail so the
        login flow stays untouched. Gives up navigating after 20 s: a
        logged-out device just dumps "login" so the harness sees why
        nothing opened."""
        self._hook_open_page = open_page
        self._hook_dump_page = dump_page
        self._hook_deadline = time.monotonic() + 20.0
        GLib.timeout_add(150, self._test_hook_tick)

    def _test_hook_tick(self):
        on_app = self.main_stack.get_visible_child_name() == "app"
        if not on_app and time.monotonic() < self._hook_deadline:
            return True
        if on_app and self._hook_open_page:
            self.test_open_page(self._hook_open_page)
        if self._hook_dump_page:
            print(f"GNOSTR_TEST_PAGE {self.test_page_id()}", flush=True)
        return False

    def test_open_page(self, page):
        """Navigate like a menu-row tap: reuses on_menu_selected so the
        hook can never drift from the real tap path."""
        if page == "menu":
            # Collapsed (phone) layout: sidebar becomes the visible pane.
            # On wide layouts both panes show anyway.
            self.split_view.set_show_content(False)
        elif page == "feed":
            self.on_menu_selected("following")
        elif page == "global":
            self.on_menu_selected("global")

    def test_page_id(self):
        """Visible-page id for the remote harness (GNOSTR-DEVICEHOOK)."""
        name = self.main_stack.get_visible_child_name()
        if name != "app":
            return name
        if not self.split_view.get_show_content():
            return "menu"
        if self.content_nav.get_visible_page() is self.feed_view:
            return self.active_feed_type
        return "app"

    def _refresh_saved_accounts(self):
        """Login-page saved-account list (spec §E): every registry account
        gets a one-tap unlock row (avatar + display name, npub stub
        fallback). Rebuilt whenever the login page is (re)shown — logout and
        failed unlocks change the set. Empty registry hides the section."""
        box = self.saved_accounts_box
        child = box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt
        try:
            accounts = self.client.list_accounts()
        except Exception:
            accounts = []
        if not accounts:
            box.set_visible(False)
            return
        box.set_visible(True)
        box.append(Gtk.Label(label="Saved accounts", css_classes=["dim-label"]))
        for acc in accounts:
            pk = acc.get("pubkey") or ""
            btn = Gtk.Button(css_classes=["pill"])
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            av = Gtk.Image.new_from_icon_name("avatar-default-symbolic")
            pic = acc.get("picture")
            if pic:
                try:
                    ImageLoader.load_avatars(pic, av.set_custom_image)
                except Exception:
                    pass
            row.append(av)
            row.append(Gtk.Label(label=self._saved_account_label(acc), xalign=0))
            btn.set_child(row)
            btn.connect("clicked", lambda _b, p=pk: self.on_saved_account_clicked(p))
            box.append(btn)

    @staticmethod
    def _saved_account_label(acc):
        """Display name from kind-0, npub prefix…suffix fallback (spec §E)."""
        name = (acc.get("display_name") or acc.get("name") or "").strip()
        if name:
            return name
        npub = gnostr.nostr_utils.hex_to_npub(acc.get("pubkey") or "")
        if npub:
            return f"{npub[:12]}…{npub[-6:]}"
        return (acc.get("pubkey") or "")[:12]

    def on_saved_account_clicked(self, pubkey):
        """One-tap unlock from the login page (spec §E): the keyring read
        runs off the main thread; the completion runs the normal login tail.
        Supersede flag: a startup lookup still in flight must not clobber
        this explicit user choice."""
        self._startup_login_superseded = True
        load_key_for_async(pubkey, self._on_saved_account_unlock)

    def _on_saved_account_unlock(self, nsec):
        if not nsec:
            # Slot gone (keyring reset): fall back to the manual entry.
            self.add_toast(Adw.Toast(title="Could not unlock — enter your key instead"))
            return
        self.perform_login(nsec)
        GLib.idle_add(lambda: self.switch_feed(self.active_feed_type))

    def switch_to_account(self, pubkey):
        """In-app account switch (spec multi-account-switching-v1 §E). The
        order is the contract:

        1. flush the OUTGOING account's debounced kind-10002 first (R2) —
           after unbind there is no signer left to publish with;
        2. tear the render + read state down (end_feed drops every widget,
           set_keys(None, None) stops the DM poll and unbinds the stores)
           so account B can never show A's rows;
        3. unlock the new key off the main thread; the completion runs the
           perform_login tail on the main thread (§E.2/§E.3)."""
        pk = (pubkey or "").strip().lower()
        if not pk or pk == getattr(self.client, "my_pubkey", None):
            return
        try:
            self.client.flush_relay_list_publish()
        except Exception:
            traceback.print_exc()
        self._teardown_account_ui()
        self.client.set_keys(None, None)
        self.priv_key = None
        self.pub_key = None
        load_key_for_async(pk, self._on_switch_key)

    def _teardown_account_ui(self):
        """Render-side teardown (§E.1): pop pushed pages back to the feed
        root, drop every feed widget, zero the DM badge and the sidebar
        identity. The read side (store unbind + DM poll stop) is
        set_keys(None, None) in the caller."""
        try:
            self._pop_to_feed_root()
        except Exception:
            traceback.print_exc()
        try:
            self.feed_view.end_feed()
        except Exception:
            traceback.print_exc()
        self.event_widgets.clear()
        self.sidebar.update_dm_badge(0)
        self.sidebar.update_account_identity()

    def _on_switch_key(self, nsec):
        """Main-thread completion of the switch unlock. perform_login owns
        the shared tail (set_keys registers/touches/sets current, rebinds
        the stores, opens DMs, shows the app view)."""
        if not nsec:
            self.main_stack.set_visible_child_name("login")
            self._refresh_saved_accounts()
            self.add_toast(Adw.Toast(title="Could not unlock account — enter your key"))
            return
        self.perform_login(nsec)
        # §D pull, FORCED (decision: direct fetch, not a relay reconnect):
        # relays stay CONNECTED across an in-app switch, so the CONNECTED
        # edge that _relay_pull_pending waits on never fires — open the own
        # kind-10002 collect window directly instead of tearing down every
        # socket (R3: newest-across-relays reconcile, not a blind replace).
        # fetch_contacts + mute list reload the follows/mute views
        # for the new account (set_keys re-scoped the stores; the live REQ
        # refills them).
        try:
            self.client.pull_relay_list("login")
            self.client.fetch_contacts()
            self.client.fetch_own_mute_list()
        except Exception:
            traceback.print_exc()
        # §E.3: land on the following feed, rebuilt for the new account.
        GLib.idle_add(lambda: self.switch_feed("following"))

    def _on_startup_key(self, saved):
        """Main-thread completion of the async startup keyring lookup
        (startup-hang fix). With a saved key: log in and schedule the feed
        load. Without one: the login page stays up and a saved bunker session
        gets its chance. Double-activation guard: a manual login started while
        the lookup was in flight (or any key already loaded) wins — this late
        callback must never clobber it."""
        if self._startup_login_superseded or self.pub_key or self.priv_key:
            return
        if saved:
            self.perform_login(saved)
            # Populate the feed from the DB right away so Back never lands on a
            # blank feed (the startup subscribe is a no-op until relays
            # connect; on_status_changed re-runs switch_feed on first relay).
            GLib.idle_add(lambda: self.switch_feed(self.active_feed_type))
        else:
            self._try_restore_bunker_session()

    def _try_restore_bunker_session(self):
        """Startup restore (P2 #15): a saved bunker session reconnects without
        user interaction. The libsecret read runs INSIDE the worker thread
        (startup-hang fix: a sync lookup here would block the main loop on a
        locked keyring) — the handshake needs live relays, and relays connect
        asynchronously. Failure is silent: the login view simply stays up."""

        def _worker():
            from .key_manager import BunkerSessionManager
            from .signer import reconnect_from_session

            session = BunkerSessionManager.load_session()
            if not session:
                return
            try:
                backend = reconnect_from_session(
                    self.client,
                    session,
                    on_sign_request=self.confirm_sign_request,
                    timeout=20.0,
                )
            except Exception as e:
                print(f"⚠️ bunker session restore failed: {e}")
                return
            GLib.idle_add(self.perform_bunker_login, backend)

        import threading

        threading.Thread(target=_worker, daemon=True).start()

    def perform_bunker_login(self, backend, session_saved=True):
        """Switch to the app view with a connected BunkerBackend (P2 #15)."""
        self.priv_key = None
        self.pub_key = backend.get_public_key()
        self.client.set_signer(backend)
        self.main_stack.set_visible_child_name("app")
        self.sidebar.update_status("CONNECTED")
        # multi-account-switching-v1 §E: the switcher identity follows every
        # login path (startup, one-tap unlock, switch, bunker).
        self.sidebar.update_account_identity()
        # Remote signer: no local key to back up (NIP-49 is local-only).
        self._refresh_key_banner()
        self.sidebar.set_signer_status(f"bunker {self.pub_key[:8]}…")
        self._update_fab_visibility()
        GLib.idle_add(self.client.connect_all)
        if not session_saved:
            self.add_toast(
                Adw.Toast(title="Signed in — session NOT saved (keyring save failed)")
            )

    def on_disconnect_signer(self):
        """Sidebar Disconnect: logout RPC + destroy session, back to login."""
        backend = getattr(self.client, "signer", None)
        from .signer import BunkerBackend

        if isinstance(backend, BunkerBackend):
            try:
                backend.disconnect()
            except Exception:
                pass
        from .key_manager import BunkerSessionManager

        BunkerSessionManager.delete_session()
        self.client.set_keys(None, None)
        self._stop_appdata_sync()
        self.priv_key = None
        self.pub_key = None
        self.sidebar.set_signer_status(None)
        self._refresh_key_banner()
        self.main_stack.set_visible_child_name("login")

    def confirm_sign_request(self, kind, preview):
        """Per-sign-request approval (P2 #15), called from the signer worker
        thread. Shows the prompt on the UI thread and blocks the worker until
        the user answers. Default-deny: no answer within 60s rejects."""
        import threading

        answer = {"ok": False}
        done = threading.Event()

        def _show():
            dialog = Adw.MessageDialog(
                transient_for=self,
                modal=True,
                heading=f"Sign request: kind {kind}",
                body=(preview or "(empty)")[:200] or "(empty)",
            )
            dialog.add_response("deny", "Deny")
            dialog.add_response("allow", "Allow")
            dialog.set_default_response("deny")
            dialog.set_close_response("deny")

            def _resp(d, r):
                answer["ok"] = r == "allow"
                done.set()

            dialog.connect("response", _resp)
            dialog.present()
            return False

        GLib.idle_add(_show)
        done.wait(60.0)
        return answer["ok"]

    def on_create_account_clicked(self, btn):
        self._startup_login_superseded = True
        from .ui.onboarding import CreateAccountWindow

        CreateAccountWindow(self.client, self).present()

    def on_logout_clicked(self, purge=False):
        pk = getattr(self.client, "my_pubkey", None) or ""
        # §D push (R2): the debounced kind-10002 must go out while the
        # outgoing account can still sign — after set_keys(None, None) there
        # is no signer left to publish with.
        try:
            self.client.flush_relay_list_publish()
        except Exception:
            traceback.print_exc()
        if purge and pk:
            # Destructive 'Remove account' path (spec multi-account-
            # switching-v1 §E): the old purge semantics — key + registry row
            # + local rows all go. Plain logout KEEPS the key and the
            # registry row: the login page offers the saved account for
            # one-tap unlock (delete_key covers the legacy slot).
            try:
                KeyManager.delete_key()
                KeyManager.delete_key_for(pk)
            except Exception:
                traceback.print_exc()
            try:
                self.client.remove_account_row(pk)
            except Exception:
                traceback.print_exc()
        # spec nipw-welcome-wizard-v1 §2.1: deleting the account resets the
        # wizard sentinel so a fresh create on this install is offered again.
        try:
            from .ui.welcome import welcome_set

            welcome_set("welcome-stage", 0)
        except Exception:
            pass
        self.main_stack.set_visible_child_name("login")
        self.client.set_keys(None, None)
        if purge and pk:
            # spec nipw-accounts-v1 §2: wipe everything this account owns
            # locally (after unbind so no path rewrites the bucket).
            try:
                self.client.purge_account(pk)
            except Exception:
                traceback.print_exc()
        self._stop_appdata_sync()
        self._refresh_key_banner()
        self.sidebar.update_account_identity()
        # The account just logged out is now a one-tap unlock row (§E).
        self._refresh_saved_accounts()

    # -- welcome wizard + reveal (spec nipw-welcome-wizard-v1 §3.2) ----------

    def arm_welcome(self):
        """H1+H2 entry: called by CreateAccountWindow._finish right after the
        profile bootstrap dialog is presented. H1 sets the runtime flag +
        stage sentinel (stage bookkeeping runs even when the kill switch is
        off, §2.3); H2 arms the wizard for the profile dialog's close."""
        self.created_this_launch = True
        self._welcome_pending = False
        try:
            from .ui.welcome import (
                welcome_get,
                welcome_set,
                wizard_should_show,
            )

            stage_before = welcome_get("welcome-stage")
            enabled = welcome_get("welcome-wizard-enabled")
            welcome_set("welcome-stage", 1)
            self._welcome_pending = wizard_should_show(stage_before, True, enabled)
        except Exception:
            pass
        dlg = self._find_profile_dialog()
        if dlg is not None:
            # EditProfileDialog is an Adw.Window: its Save button calls
            # close(), which HIDES it (emits close-request, never destroy).
            # A destroy-only connect meant the wizard never presented in
            # production — device evidence phase A caught this. Deferred via
            # idle_add so the wizard presents after the close completes;
            # _welcome_present's pending flag makes double-fire a no-op.
            # The handler MUST return False: a truthy close-request return
            # would veto the close (GLib.idle_add returns a truthy source id).
            def _defer_present(*_a):
                GLib.idle_add(self._welcome_present)
                return False

            dlg.connect("destroy", _defer_present)
            dlg.connect("close-request", _defer_present)
        else:
            self._welcome_present()

    def _find_profile_dialog(self):
        """The EditProfileDialog CreateAccountWindow._finish just presented:
        a modal transient of this window. Located via the toplevel list so
        onboarding.py needs no change beyond its single appended line."""
        try:
            from .dialogs import EditProfileDialog

            # PyGObject returns a plain Python list here (not a Gio.ListModel)
            tops = Gtk.Window.list_toplevels()
            for w in tops:
                if isinstance(w, EditProfileDialog) and w.get_transient_for() is self:
                    return w
        except Exception:
            pass
        return None

    def _welcome_present(self):
        """H2: present the wizard only when the V1 predicate passed at arm
        time. When wizard_should_show is False nothing is constructed."""
        if not getattr(self, "_welcome_pending", False):
            return
        self._welcome_pending = False
        try:
            from .ui import welcome as welcome_mod

            win = welcome_mod.WelcomeWizard(self)
            win.present()
        except Exception:
            pass

    def _evaluate_reveal(self):
        """H4 (one-shot, ~60 s after login): the reveal card, at most once
        per install. Counters are client-side only (events/following tables,
        no network). Returns False so the timer never repeats."""
        try:
            from .ui.welcome import RevealWindow, reveal_eligible, welcome_get

            if welcome_get("reveal-shown"):
                return False
            db = getattr(self, "db", None)
            pub_key = getattr(self, "pub_key", None)
            if db is None or not pub_key:
                return False
            follows = len(db.get_following_list(pub_key))
            posts = db.count_own_posts(pub_key)
            replies = db.count_replies_to_mine(pub_key)
            if not reveal_eligible(
                welcome_get("session-count"), follows, posts, replies, False
            ):
                return False
            win = RevealWindow(self.client, self)
            win.present()
        except Exception:
            pass
        return False

    def on_export_key_clicked(self):
        from .dialogs import ExportKeyDialog

        ExportKeyDialog(self).present()

    def on_derive_key_clicked(self, btn):
        self._startup_login_superseded = True
        from .ui.derive_key import DeriveKeyDialog

        DeriveKeyDialog(self.client, self).present()

    @staticmethod
    def _resolve_fab_icon():
        """Pick the compose-FAB icon against the ACTIVE icon theme.

        edit-create-symbolic (the old hard-coded name) does not exist in
        Adwaita/Phosh, so the button fell back to the theme's broken/missing
        glyph. Preference order, first hit wins — the probe itself is the
        shared ui.icons.resolve_icon helper (A1 factoring).
          document-edit-symbolic  — pencil-on-paper, GNOME's compose glyph
          document-new-symbolic   — plus-on-paper
          list-add-symbolic       — guaranteed-present fallback
        """
        try:
            from gnostr.ui.icons import resolve_icon
        except ImportError:
            from .ui.icons import resolve_icon
        return resolve_icon(
            (
                "document-edit-symbolic",
                "document-new-symbolic",
                "list-add-symbolic",
            )
        )

    def _update_fab_visibility(self, *args):
        """FAB shows only on the root feed page (see content_nav connect)."""
        on_feed = self.content_nav.get_visible_page() is self.feed_view
        self.fab_post.set_visible(bool(on_feed and self.pub_key))

    def on_fab_post_clicked(self, button):
        from gnostr.dialogs import ComposeWindow

        def handle_post(text, media_tags=None):
            if self.client.publish_post(text, extra_tags=media_tags):
                self.add_toast(Adw.Toast(title="Post Published"))
            else:
                # NIPW-UA 3.7 §2: composer failure without a signer is a
                # key/signer problem, not a network one — the doctrine's
                # "your key" bucket, rendered as the same card everywhere.
                card = getattr(self, "failure_card", None)
                if card is not None:
                    card.show_signer_failure()
                else:
                    self.add_toast(Adw.Toast(title="Failed to Publish Post"))

        win = ComposeWindow(self, handle_post)
        win.present()

    def add_toast(self, toast):
        # t_9776bfb7: clamp long titles before the toast reaches the
        # overlay. A long title (or a long unbreakable token inside it)
        # inflates AdwToastOverlay's width request past the 540 px FLX1
        # viewport ("requested 650 px, 540 px available", 2026-12-12).
        # Pure helper in toast_text.py (gi-free, unit-tested).
        try:
            from gnostr.toast_text import clamp_toast_title

            title = toast.get_title()
            if title:
                clamped = clamp_toast_title(title)
                if clamped != title:
                    toast.set_title(clamped)
        except Exception:
            pass
        self.toast_overlay.add_toast(toast)

    def _video_error_toast(self, reason):
        """VID-CODEC: play-site toast for yt-dlp/mux failures (was silent).

        Installed as VideoPlayer._error_reporter; invoked on the main loop
        via GLib.idle_add with a short reason (timeout / stderr last line).
        add_toast clamps the title for the 540 px FLX1 viewport.
        """
        self.add_toast(Adw.Toast(title=f"Video failed: {reason}"))

    def on_dm_unreachable(self, client, peer_pk, event_id):
        # Spec docs/specs/nip44-nip17-dms.md 'Relay targeting' step 3: the
        # recipient has no kind-10050, the DM was NOT published. Toast only —
        # never a modal dialog (UI contract).
        self.add_toast(Adw.Toast(title="Recipient is not reachable for DMs"))

    def on_refresh_clicked(self):
        self.client.check_connections()
        page = self.content_nav.get_visible_page()
        if page == self.feed_view:
            self.switch_feed(self.active_feed_type)
        self.add_toast(Adw.Toast(title="Refreshing..."))

    def on_empty_feed_autopull(self):
        """GNOSTR-EMPTYFEED-PULL (t_cc5753e9): a feed page (My or Global)
        opened rendering ZERO posts — pull once automatically instead of
        leaving a blank page until the user finds the refresh button. Same
        path as the manual refresh button (check_connections + switch_feed:
        re-reads the DB — which already holds the buffered 'N new posts'
        events, so they render — and re-fires the feed REQ), minus the
        'Refreshing...' toast: an unasked-for toast on app start is noise.
        FeedView's one-shot arm bounds this to one call per open;
        _autopull_in_progress stops the switch_feed it performs from
        re-arming that arm (loop guard)."""
        self._autopull_in_progress = True
        try:
            self.client.check_connections()
            self.switch_feed(self.active_feed_type)
        finally:
            self._autopull_in_progress = False

    def on_auto_refresh(self):
        self.client.check_connections()
        return True

    def show_profile(self, pubkey):
        try:
            from gnostr.ui.profile_view import ProfileView
        except ImportError:
            from .ui.profile_view import ProfileView
        view = ProfileView(self, pubkey)
        self._push_page(f"Profile {pubkey[:8]}", view)
        # Opening a profile must trigger the kind-0 REQ itself — previously only
        # post widgets fetched, so a profile reached via search/npub paste
        # stayed empty forever (NIP-05 badge never appeared even when valid).
        self.client.fetch_profile(pubkey)

    def refresh_profile(self, pubkey):
        # Manual profile refresh: re-fetch metadata, then re-push a fresh
        # ProfileView so posts reload from the DB. ttl=0 bypasses the TTL
        # cache — a manual refresh must always hit the relays.
        self.client.check_connections()
        self.client.fetch_profile(pubkey, ttl=0)
        self.content_nav.pop()
        self.show_profile(pubkey)

    def show_thread(self, event_id, pubkey, content, tags=[]):
        try:
            from gnostr.ui.thread_view import ThreadView
        except ImportError:
            from .ui.thread_view import ThreadView
        # Prefer the DB-cached event so the hero renders accurate post data even
        # when the feed copy was stale/incomplete (e.g. quote cards opened with
        # "Loading...").
        cached = self.db.get_event_by_id(event_id)
        if cached:
            pubkey = cached["pubkey"]
            content = cached["content"]
            tags = cached.get("tags", [])
        view = ThreadView(self, event_id, pubkey, content, tags)
        self._push_page("Thread", view)
        # Fetch thread data including reactions
        self.client.fetch_thread(event_id)

    def show_search_dialog(self):
        from gnostr.dialogs import SearchDialog

        SearchDialog(self).present()

    def on_event_received(self, client, eid, pubkey, content, tags_json):
        import json

        tags = json.loads(tags_json)

        # If we are on the feed and this post belongs here, add it
        if self.content_nav.get_visible_page() == self.feed_view:
            # Model-driven feed: the client persisted this event to the DB
            # before emitting (client.py saves, then emits), so hydrate the
            # full row and let FeedModel decide: buffer for the "N new
            # posts" pill, or flush inline when the user is at the top.
            if self.feed_view.feed_model is not None:
                # GNOSTR-FLX3 C: the live burst used to do one
                # get_event_by_id per event on the main thread (device
                # stall dump: 3.2 s). The first event of a burst still
                # reads synchronously (instant for the common lone event);
                # events that keep arriving inside the coalescing window
                # are collected and flushed with ONE get_events_by_ids IN
                # query (pattern: has_events #176 / get_profiles_bulk
                # #187). getattr guard on timeout_add: extracted-method
                # harnesses stub GLib with idle_add only. The single-event
                # decision stays inline in this method (ast-extraction
                # harnesses bind ONLY this method onto fakes).
                pending = getattr(self, "_live_pending", None)
                if pending is not None:
                    pending.add(eid)
                    if not getattr(self, "_live_timer_armed", False):
                        self._live_timer_armed = True
                        GLib.timeout_add(800, self._live_flush)
                    return
                self._live_pending = set()
                row = self.db.get_event_by_id(eid)
                # The subscription can be broader than the feed (global
                # sub on the 'me' feed): the source decides membership.
                # A model without a source (legacy/test fake) accepts all.
                src = getattr(self.feed_view.feed_model, "source", None)
                if row is not None and (src is None or src.accepts(row)):
                    # Backfill history (older than the window tail) is NOT
                    # a "new post" — the two-tier backfill pages it in from
                    # the DB; a pill here would bump the viewport mid-scroll.
                    # A model without is_live (test fake) is treated live.
                    is_live = getattr(self.feed_view.feed_model, "is_live", None)
                    if is_live is None or is_live(row):
                        inserted = self.feed_view.feed_model.prepend_new([row])
                        if inserted:
                            # UX-STABILITY: live posts NEVER move the
                            # viewport on their own — they always surface
                            # as the "N new posts" pill and the user
                            # chooses when to see them (pill tap or scroll
                            # to top). The old at_top inline flush pushed
                            # the posts being read down on every arrival;
                            # the flush itself is additionally gated on a
                            # good-faith engagement fetch (FeedView).
                            self.feed_view.buffered_new(inserted)
                arm = getattr(GLib, "timeout_add", None)
                if arm is not None and not getattr(self, "_live_timer_armed", False):
                    self._live_timer_armed = True
                    arm(800, self._live_flush)
                return
            # Legacy inline feed (global / me): dedup against posts already
            # rendered: the live subscription re-delivers DB-backfilled
            # events (persisted from a prior session) that would otherwise
            # render twice.
            child = self.feed_view.posts_box.get_first_child()
            while child is not None:
                if getattr(child, "event_id", None) == eid:
                    return
                child = child.get_next_sibling()
            # trust-shield-v1 §3.1: live-inserted posts obey the same policy.
            # nipw-bot-guard-v1 + spam-rungs-v1: pass the persisted row (the
            # client persisted it before emitting) so both the reply-timing
            # and duplicate rungs see its content.
            if (
                not (self.active_feed_type == "global" and self._global_raw)
                and self.client.trust_shield_decide(
                    pubkey, event=self.db.get_event_by_id(eid)
                )
                == "collapse"
            ):
                w = TrustStubWidget(self, pubkey, content, eid)
            else:
                w = PostWidget(
                    self,
                    pubkey,
                    content,
                    eid,
                    tags,
                    collapse_cap=collapse_util.collapse_chars(),
                )
            # Slot into the correct time position (newest-at-top), not a blind
            # prepend — backfilled/older posts keep the feed in time order.
            PostWidget.insert_time_sorted(self.feed_view.posts_box, w)

    def _live_accept_prepend(self, rows):
        """GNOSTR-FLX3 C: the shared decision path for live rows (single sync
        read or batched flush) — the rules the per-event dispatcher used:
        the subscription can be broader than the feed (source decides
        membership; a model without a source accepts all), backfill history
        older than the window tail is NOT a new post (is_live), and
        UX-STABILITY: accepted live rows ALWAYS surface as the pill — they
        never move the viewport on their own (pill tap / anchored near-top
        flush are the only ways new posts enter the view)."""
        feed_model = self.feed_view.feed_model
        kept = []
        for row in rows:
            src = getattr(feed_model, "source", None)
            if src is not None and not src.accepts(row):
                continue
            is_live = getattr(feed_model, "is_live", None)
            if is_live is not None and not is_live(row):
                continue
            kept.append(row)
        if not kept:
            return
        inserted = feed_model.prepend_new(kept)
        if inserted:
            # UX-STABILITY: always buffer to the pill (see
            # on_event_received) — live posts never move the viewport.
            self.feed_view.buffered_new(inserted)

    def _live_flush(self):
        """GNOSTR-FLX3 C: close the live burst with ONE get_events_by_ids
        IN-query for every id collected after the burst's first event
        (returns False: the timer source is consumed; the next event
        re-arms)."""
        self._live_timer_armed = False
        ids = getattr(self, "_live_pending", None)
        self._live_pending = None
        if not ids or self.feed_view.feed_model is None:
            return False
        try:
            rows = list(self.db.get_events_by_ids(list(ids)).values())
        except Exception:
            rows = []
        # Newest first, matching per-event arrival order (each prepend
        # lands above the previous one).
        rows.sort(key=lambda r: r.get("created_at") or 0, reverse=True)
        self._live_accept_prepend(rows)
        return False

    def on_quote_event_received(self, client, event_json):
        """Populate pending quote/naddr cards when their event arrives.
        Fires for ALL kinds (addressable events never hit event-received)."""
        try:
            ev = json.loads(event_json)
        except Exception:
            return
        eid = ev.get("id")
        kind = ev.get("kind")
        pubkey = ev.get("pubkey")
        tags = ev.get("tags", [])

        if kind == 30023:
            # NIPW P1 C2: first-article-arrival evidence. A live 30023 from
            # a FOLLOWED author reveals the opt-in Articles row (section
            # sub or quote backfill); kind-1 routing is untouched.
            # getattr guard: handlers get bound onto duck-typed windows in
            # tests (FakeWindow); partial windows must not break routing.
            reveal = getattr(self, "_reveal_articles_for_author", None)
            if callable(reveal):
                reveal(pubkey)

        if kind == 9041:
            # NIPW1123-P3 goals gate, same contract (C2-style): a live 9041
            # from a FOLLOWED author reveals the opt-in Goals row. GoalsPage
            # itself listens to this signal for its list boundary.
            reveal = getattr(self, "_reveal_goals_for_author", None)
            if callable(reveal):
                reveal(pubkey)

        # Addressable coordinate for naddr cards: kind:pubkey:d-tag.
        d_tag = ""
        for t in tags:
            if len(t) >= 2 and t[0] == "d":
                d_tag = t[1]
                break
        coordinate = f"{kind}:{pubkey}:{d_tag}" if d_tag else None

        if kind == 30023 and coordinate:
            # MOBILE-ART-P2 (mobile-articles-v1 §4.3): arrival side of the
            # open_article_address seam — a pending deep-link REQ opens its
            # reader exactly once on arrival (30023s reach the UI only
            # through this pump). getattr guard: duck-typed FakeWindow test
            # windows carry no pending set and stay untouched.
            pending = getattr(self, "_deeplink_pending", None)
            if pending is not None and coordinate in pending:
                pending.discard(coordinate)
                try:
                    from gnostr.longform import parse_article_event
                except ImportError:
                    from .longform import parse_article_event
                card = parse_article_event(ev)
                if card is not None:
                    self.show_article_reader(card)

        for w in self.event_widgets.values():
            for match_key, quote_box in getattr(w, "quote_widgets", None) or ():
                mtype, mval = match_key
                matched = False
                if mtype == "id" and mval == eid:
                    matched = True
                elif mtype == "a" and coordinate and mval == coordinate:
                    matched = True
                elif mtype == "article" and coordinate and mval == coordinate:
                    # NLOG-BLOGPOST: pending nlog reference (raw text holder).
                    matched = True
                if not matched:
                    continue
                # Clear the "Loading Quoted Event..." label, then render content.
                child = quote_box.get_first_child()
                while child is not None:
                    quote_box.remove(child)
                    child = quote_box.get_first_child()
                if mtype == "article":
                    # NLOG-BLOGPOST: swap the raw nlog reference text for the
                    # full blog card (frame + reader handoff).
                    ContentRenderer._append_article_card(quote_box, ev, self)
                elif kind == 30023:
                    # naddr long-form: article-aware fill (author/title/summary)
                    # instead of the generic 140-char content dump.
                    ContentRenderer._build_article_quote_content(quote_box, ev, self)
                else:
                    ContentRenderer._build_quote_content(quote_box, ev, self)

    def on_status_changed(self, client, status):
        # §C trim: the sidebar footer carries state as a themed symbolic
        # icon + CSS class (success/warning/error), not a colored emoji.
        self.sidebar.update_status(status)
        # GNOSTR-RELAYSTATUS: the per-relay error map self-clears on CONNECTED,
        # so re-derive the status-bar relay indicator on every transition.
        self._refresh_relay_indicator()
        # First relay connection -> re-run switch_feed so the feed subscribes live
        # (the startup switch_feed ran before relays connected, so its subscribe
        # was a no-op).
        if status == "CONNECTED" and not self._feed_live:
            self._feed_live = True
            GLib.idle_add(lambda: self.switch_feed(self.active_feed_type))
            # Pull reconciliation: ask relays for our newest kind-3 so the DB
            # following table matches what the relays actually have (follows
            # that only hit the DB locally get corrected here).
            if self.pub_key:
                GLib.idle_add(self.client.fetch_contacts)
            # Community Shield (P1): pull own kind-10026 + resolve already-
            # subscribed sets at first connect. Inert unless the flag is ON —
            # NostrClient.fetch_subscribed_mute_sets short-circuits on a
            # community-shield OFF read, so flag-off keeps this path exactly
            # as it was before the feature.
            if self.pub_key:
                GLib.idle_add(self.client.fetch_subscribed_mute_sets)
            # Mute Carrier Bridge (P3): per-friend kind-10000 snapshot REQs
            # at first connect. Inert unless friend-mute-bridge is ON —
            # NostrClient.fetch_friend_mute_lists short-circuits on a
            # friend-mute-bridge OFF read (flag-off stays byte-for-byte the
            # pre-feature app).
            if self.pub_key:
                GLib.idle_add(self.client.fetch_friend_mute_lists)
            # Startup feed-freshness (spec Phase B1): exactly one bounded
            # freshness REQ for the following feed, chained AFTER the
            # switch_feed idle hop (GLib runs idle handlers in add order)
            # so the newest cached created_at is read from the freshly
            # loaded FeedModel. request_once bypasses subscribe(), so the
            # live sub_following is never CLOSEd.
            GLib.idle_add(self._pull_feed_freshness)

    def _pull_feed_freshness(self):
        """One bounded freshness REQ per startup (spec Phase B1).

        The startup feed render is the local SQLite cache; when relays come
        up this pull fills the gap between the newest cached post and now,
        bounded by a 7 d floor so it is a gap-fill, not a re-sync. The 60 s
        overlap below the newest cached post absorbs relay clock skew and
        makes the FeedModel echo-back dedup load-bearing. Events land via
        prepend_new and surface as the 'N new posts' pill while the hold
        window is active (Phase B2b) — never an inline viewport jump.
        """
        if not self.pub_key or self._freshness_pulled:
            return
        contacts = self.db.get_following_list(self.pub_key)
        if not contacts:
            return  # deferred: re-armed on own contacts-updated (Phase B3)
        self._freshness_pulled = True
        newest = 0
        m = self.feed_view.feed_model
        if m is not None and m.top_key:
            newest = m.top_key[0]  # newest cached created_at
        since = max(newest - 60, int(time.time()) - 7 * 86400)
        self._freshness_hold = time.monotonic() + 5.0  # pill-hold window (B2b)
        self.client.request_once(
            f"fresh_following_{int(time.time())}",
            {"kinds": [1], "authors": contacts[:300], "since": since, "limit": 50},
        )

    def _refresh_articles_row(self):
        """Opt-in Articles row gate (NIPW P1 C2).

        Revealed only when the user follows at least one author that already
        has a 30023 in the local DB — offline evidence only, never a new REQ
        (relay economy; live 30023 arrivals reveal via
        _reveal_articles_for_author). Librem5 sense: no empty-section noise.
        """
        show = False
        try:
            if self.pub_key:
                following = set(self.db.get_following_list(self.pub_key) or [])
                if following:
                    # Author-scoped probe, NOT a capped newest-N scan:
                    # stranger-flood 30023s bury followed-author evidence
                    # below any fixed cut (live miss 2026-12-29).
                    show = self.db.has_kind_from_authors(30023, following)
        except Exception:
            pass
        try:
            self.sidebar.set_articles_visible(show)
        except Exception:
            pass

    def _reveal_articles_for_author(self, pubkey):
        """First-arrival reveal (NIPW P1 C2): a live 30023 from a FOLLOWED
        author (section sub or quote backfill) reveals the Articles row.
        Arrivals from non-followed authors never reveal it."""
        try:
            if not self.sidebar or not self.pub_key or not pubkey:
                return
            if pubkey in (self.db.get_following_list(self.pub_key) or []):
                self.sidebar.set_articles_visible(True)
        except Exception:
            pass

    def _probe_article_evidence(self):
        """Fresh-DB reveal (fix 2026-12-29): the DB-evidence gate is dead
        code on a new device — 30023s only arrive via the section sub, which
        needs the row visible first (chicken-and-egg). One bounded probe REQ
        per login (client.probe_article_evidence) settles it against the
        relays directly. The gate methods stay DB-only
        (test_gate_never_opens_new_req); this is a separate, armed-once path.
        """
        try:
            if getattr(self, "_articles_probe_armed", False) or not self.pub_key:
                return
            following = list(self.db.get_following_list(self.pub_key) or [])
            if not following:
                return
            self._articles_probe_armed = True

            def _reveal(ok):
                try:
                    if ok and self.sidebar:
                        self.sidebar.set_articles_visible(True)
                except Exception:
                    pass

            self.client.probe_article_evidence(following, _reveal)
        except Exception:
            pass

    def _refresh_goals_row(self):
        """Opt-in Goals row gate (NIPW1123-P3).

        Revealed only when the user follows at least one author that already
        has a 9041 goal in the local DB — offline evidence only, never a new
        REQ (relay economy; live 9041 arrivals reveal via
        _reveal_goals_for_author). Mirrors _refresh_articles_row exactly.
        """
        show = False
        try:
            if self.pub_key:
                following = set(self.db.get_following_list(self.pub_key) or [])
                if following:
                    # Author-scoped probe (same flood-blindness fix as the
                    # articles gate): never a capped newest-N scan.
                    show = self.db.has_kind_from_authors(9041, following)
        except Exception:
            pass
        try:
            self.sidebar.set_goals_visible(show)
        except Exception:
            pass

    def _reveal_goals_for_author(self, pubkey):
        """First-arrival reveal (NIPW1123-P3): a live 9041 from a FOLLOWED
        author reveals the Goals row. Non-followed arrivals never reveal it."""
        try:
            if not self.sidebar or not self.pub_key or not pubkey:
                return
            if pubkey in (self.db.get_following_list(self.pub_key) or []):
                self.sidebar.set_goals_visible(True)
        except Exception:
            pass

    def on_contacts_updated(self, client, pubkey):
        # An owner's following list was reconciled (own or foreign kind-3).
        # Open FollowsListView widgets self-refresh via the signal; nothing
        # else needs updating here — except the freshness re-arm (Phase B3):
        # our own kind-3 arriving with no freshness pull yet means the
        # following table was empty at CONNECTED time (first-ever login),
        # so fire the one bounded pull now.
        if pubkey == self.pub_key and not self._freshness_pulled:
            self._pull_feed_freshness()
        # Zap subscription follows the follow list (spec §1.4): a new follow
        # means receipts for that recipient must start arriving live.
        if pubkey == self.pub_key:
            self.client.subscribe_zaps(
                self.db.get_following_list(self.pub_key) + [self.pub_key]
            )
            # Mute Carrier Bridge (P3): the follow set just churned — refresh
            # the per-friend 10000 snapshot REQs (#77 refresh machinery;
            # flag-gated + debounced inside, inert when the bridge is off).
            GLib.idle_add(self.client.fetch_friend_mute_lists)
            # NIPW P1 C2: the follow set just changed — re-evaluate the
            # opt-in Articles row gate (DB evidence only, no new REQ).
            refresh = getattr(self, "_refresh_articles_row", None)
            if callable(refresh):
                refresh()
            # NIPW1123-P3: same re-evaluation for the Goals row gate.
            refresh_goals = getattr(self, "_refresh_goals_row", None)
            if callable(refresh_goals):
                refresh_goals()
            # Fresh-DB reveal: a new follow may be a 30023 author the local
            # DB knows nothing about. Armed-once guard keeps this at one
            # probe REQ per login.
            probe = getattr(self, "_probe_article_evidence", None)
            if callable(probe):
                probe()
            # GNOSTR-EMPTYFEED (t_7d656db9): our follow set just churned —
            # flip the feed root between the model feed and the discovery
            # swap when shown state and the predicate disagree. Guarded per
            # the shared-handler rule (tier-1 ducktypes lack the helper).
            reconcile = getattr(self, "_reconcile_emptyfeed_state", None)
            if callable(reconcile):
                reconcile()

    def on_profile_updated(self, client, pubkey):
        # Profile metadata (kind 0) arrived — refresh avatars/names in existing
        # post widgets so previously-missing profile pics/names actually appear.
        # GNOSTR-FLX2: drop the cache entry (often a cached None from the
        # pre-arrival read) before reading the fresh row. save_profile already
        # invalidates on write; this is the signal-side contract and covers
        # any writer that bypasses it. Guarded: tier-1 fakes duck-type db.
        inv = getattr(self.db, "invalidate_profile_cache", None)
        if callable(inv):
            inv(pubkey)
        prof = self.db.get_profile(pubkey)
        if not prof:
            return
        name = prof.get("display_name") or prof.get("name") or pubkey[:8]
        pic = prof.get("picture")
        for w in self.event_widgets.values():
            if getattr(w, "pubkey", None) == pubkey:
                if name:
                    w.lbl_name.set_label(name)
                if pic:
                    ImageLoader.load_avatars(
                        pic, lambda t, w=w: w.avatar.set_custom_image(t)
                    )
            # Update inline @mention labels that reference this pubkey.
            for lbl in getattr(w, "inline_mention_labels", None) or ():
                if not hasattr(lbl, "mention_fragments"):
                    continue
                new_frags = []
                changed = False
                for pk, frag in lbl.mention_fragments:
                    if pk == pubkey:
                        nm = prof.get("display_name") or prof.get("name") or pk[:8]
                        disp = (
                            f'<span weight="bold">@{GLib.markup_escape_text(nm)}</span>'
                        )
                        new_frags.append((pk, f'<a href="nostr:{pk}">{disp}</a>'))
                        changed = True
                    else:
                        new_frags.append((pk, frag))
                if changed:
                    lbl.mention_fragments = new_frags
                    lbl.set_label("".join(frag for _, frag in new_frags))

    def on_metrics_updated(self, client, eid, likes, reposts, replies):
        # Update labels on PostWidgets by event_id. TrustStubWidgets have no
        # footer labels — a metrics update for a collapsed author is a no-op.
        widget = self.event_widgets.get(eid)
        if widget is None or not hasattr(widget, "lbl_likes"):
            return
        widget.lbl_likes.set_label(str(likes))
        widget.lbl_reposts.set_label(str(reposts))
        widget.lbl_replies.set_label(str(replies))

    def on_reactions_updated(self, client, eid, rx_json):
        # EMOJI-TALLY (audit item 3): rx_json is the current {emoji: count}
        # map for the target event; render it on the card's chip. TrustStub
        # widgets (collapsed authors) have no chip — no-op.
        try:
            rx = json.loads(rx_json)
        except Exception:
            return
        widget = self.event_widgets.get(eid)
        if widget is None or not hasattr(widget, "set_reactions"):
            return
        widget.set_reactions(rx)

    def on_zap_received(self, client, info_json):
        # A §1.4-verified 9735 landed (client already persisted it). Update
        # the zap chip on the target card with the per-event sats total.
        try:
            info = json.loads(info_json)
        except Exception:
            return
        eid = info.get("target_e")
        if not eid or eid not in self.event_widgets:
            return
        widget = self.event_widgets[eid]
        if not hasattr(widget, "set_zap_total"):
            return  # TrustStubWidget: no zap chip
        totals = self.db.zap_totals_for_events([eid])
        widget.set_zap_total(totals.get(eid, 0) // 1000)
        # Our own receipt landing: highlight the consolidated zap button
        # (covers zaps sent from another device/session too).
        if info.get("sender") == self.pub_key and hasattr(widget, "mark_zapped"):
            widget.mark_zapped()

    def _sweep_publishes(self):
        # Callback for GLib.timeout_add_seconds — returns True to keep repeating.
        self.client.sweep_pending_publishes()
        # NIPW-UA 3.7 (spec legible-failures-v1 §3): ride the same 15s clock
        # for the device queue — unreachable-class rejections get a bounded
        # automatic round; policy rejections never auto-refire (see
        # flush_device_queue).
        flush = getattr(self.client, "flush_device_queue", None)
        if callable(flush):
            try:
                flush()
            except Exception:
                pass
        return True

    def _sweep_sub_budgets(self):
        # req-budget-v1 §3.1/§4.3: expire TTL'd queued subs and timed-out parked
        # subs (drop + surface via §6) and admit any that now fit. Callback for
        # GLib.timeout_add_seconds — returns True to keep repeating. getattr
        # guard: ast-extracted FakeClients in the suites predate the hook.
        sweep = getattr(self.client, "sweep_sub_budgets", None)
        if callable(sweep):
            try:
                sweep()
            except Exception:
                pass
        return True

    def on_publish_result(self, client, event_id, accepted, message, relay_url, label):
        # Feedback for whether likes/follows/reposts/replies reached a relay.
        if accepted:
            card = getattr(self, "failure_card", None)
            if card is not None:
                card.dismiss_for(event_id)
            if (label or "") == "Mute list":
                # mute-ux-v1 Q3: the mute action already shows its own
                # "Muted @name" toast (profile pill / manager row). A second
                # generic "Mute list ✓" toast per mute is noise — one toast
                # per mute action (pinned by tests/test_mute_ux.py). The
                # FAILURE path above is untouched: a mute that never lands
                # still surfaces the failure card (acceptance §8.4).
                return
            self.add_toast(Adw.Toast(title=f"{label} ✓"))
            return
        # GNOSTR-RELAYSTATUS-FIX: a publish no sync server answered is
        # recurring CONNECTION noise, not a verdict on the user's own event.
        # The client already parked the event in the device outbox and replays
        # it on reconnect, so it rides the status-bar indicator instead of the
        # window-disrupting card — an offline device must never re-paint a
        # failure card on every auto-retry round. A genuine policy rejection
        # of the user's event (blocked / not allowed / payment …) still gets
        # the card below, with Retry now / Later.
        if failure_copy.is_connection_shaped(str(message or "")):
            self._relay_notes["__publish__"] = (
                "Couldn't reach your sync servers — your post is saved on this device"
            )
            self._refresh_relay_indicator()
            return
        # NIPW-UA 3.7 (spec legible-failures-v1 §2): the plain-language card
        # replaces the old "{label} failed: <raw OK message>" toast. Nothing
        # is lost — the raw frames stay one tap away in the card's Details
        # drawer (and in the Settings relay log), the doctrine just lowers
        # their prominence for a first-time user.
        stats = {}
        try:
            stats = (getattr(client, "publish_stats", None) or {}).get(event_id) or {}
        except Exception:
            pass
        queued = 0
        count_fn = getattr(client, "device_queue_count", None)
        if callable(count_fn):
            try:
                queued = count_fn()
            except Exception:
                queued = 0
        card = getattr(self, "failure_card", None)
        if card is None:
            # Duck-typed window fakes in the older suites predate the card —
            # they keep the original toast path so their assertions hold.
            self.add_toast(Adw.Toast(title=f"{label} failed: {message}"))
            return
        frames = []
        try:
            frames = list(client.relay_log)[-8:]
        except Exception:
            pass
        card.show_publish_failure(
            label=label or "Post",
            message=str(message or ""),
            relay_url=relay_url or "",
            sent=int(stats.get("sent") or 0),
            total=int(stats.get("total") or 0),
            queued=int(queued),
            frames=frames,
            event_id=event_id,
        )

    # --- NIPW-UA 3.7 failure-card channels (spec legible-failures-v1 §2-§4) ---

    def on_subscribe_failed(self, client, sub_id, relay_url, reason):
        # req-budget-v1 §6.2: a sub_limit event (a 'too many concurrent REQs'
        # NOTICE, a local budget drop, or a parked sub) is honest degradation,
        # not a connection failure — one throttled toast naming the relay, NOT
        # the generic 'Couldn't reach your sync servers' card (that storm is
        # what this spec kills). The client already applied the shared 10-min
        # per-relay window before emitting.
        if str(reason) == "sub_limit":
            host = str(relay_url or "").split("//")[-1].split("/")[0] or relay_url
            # GNOSTR-RELAYSTATUS: routine sub-limit degradation is recurring
            # relay noise — it now rides the quiet status-bar indicator (click
            # for details) instead of a top-of-window toast. The client already
            # throttled this to one event per relay per window.
            self._relay_notes[str(relay_url or host)] = (
                "Subscriptions limited — some content may be missing"
            )
            self._refresh_relay_indicator()
            return
        # GNOSTR-RELAYSTATUS-FIX: a refused live subscription is recurring
        # connection/sync noise, not the user's own action — the client
        # replays live subscriptions on reconnect, so there is nothing to
        # retry by hand. It rides the status-bar indicator (click for the
        # plain-language reason) instead of the window-disrupting failure
        # card; the raw CLOSED line stays in the Settings relay log.
        host = str(relay_url or "").split("//")[-1].split("/")[0] or relay_url
        self._relay_notes[str(relay_url or host)] = failure_copy.subscribe_note(reason)
        self._refresh_relay_indicator()

    def on_device_queue_updated(self, client, count):
        # The queue line lives on the failure card; 0 hides it (and the card
        # if nothing else is pending on it). GNOSTR-RELAYSTATUS-FIX: a bare
        # backlog no longer paints the card by itself (see FailureCard.
        # set_queue_count) — waiting posts are connection noise and ride the
        # status-bar indicator, so an offline device stays quiet.
        card = getattr(self, "failure_card", None)
        if card is not None:
            card.set_queue_count(count if isinstance(count, int) else 0)

    def on_relay_write_suggest(self, _client, url):
        """relay-roles-v2 §5: a relay has repeatedly refused posts.
        GNOSTR-RELAYSTATUS: this recurring failure now surfaces as a status-bar
        advisory (click for details) instead of a toast — the indicator is the
        notification, and it points at the switch that stops the fan-out."""
        self._relay_notes[str(url)] = (
            "Keeps blocking your posts — turn off Write for it in Settings → Relays"
        )
        self._refresh_relay_indicator()

    def on_relay_connected(self, _client, url):
        """GNOSTR-RELAYSTATUS: a relay re-established — drop its stale advisory
        (the client clears its own last-error on CONNECTED) and refresh the
        indicator so the warning clears once relays are healthy again."""
        self._relay_notes.pop(str(url), None)
        self._refresh_relay_indicator()

    def on_relay_sync_conflicts(self, _client, summary):
        """RELAY-AUTOSYNC: the periodic reconcile refused to guess on at least
        one relay (kept local). GNOSTR-RELAYSTATUS: this routine sync noise now
        rides the status-bar indicator's warning state (click for details)
        instead of a top-of-window toast; the manual Import stays the override."""
        if not summary:
            self._relay_notes.pop("__sync__", None)
        else:
            self._relay_notes["__sync__"] = summary
        self._refresh_relay_indicator()

    def _relay_issue_list(self):
        """Merge the client's live per-relay error map with MainWindow's
        transient advisories into the list the sidebar indicator renders. Each
        entry is {relay, error, last_publish}. Read-only: never mutates client
        state, and getattr-guarded so duck-typed window fakes keep working."""
        client = getattr(self, "client", None)
        last_err = getattr(client, "relay_last_error", None) or {}
        last_pub = getattr(client, "relay_last_publish", None) or {}
        # Pseudo-relay advisories (not tied to one server) get a plain heading
        # so the popover never shows a raw "__sync__"-style key as a hostname.
        friendly = {"__sync__": "Relay sync", "__publish__": "Publishing"}
        issues = []
        for url, err in last_err.items():
            issues.append(
                {
                    "relay": str(url),
                    "error": str(err or "Connection error"),
                    "last_publish": str(last_pub.get(url, "") or ""),
                }
            )
        for url, note in getattr(self, "_relay_notes", {}).items():
            issues.append(
                {
                    "relay": friendly.get(str(url), str(url)),
                    "error": str(note),
                    "last_publish": str(last_pub.get(url, "") or ""),
                }
            )
        return issues

    def _refresh_relay_indicator(self):
        """Push the current relay issue list to the status-bar indicator.
        getattr-guarded so duck-typed window fakes (no sidebar / no method) are
        inert rather than crashing."""
        sidebar = getattr(self, "sidebar", None)
        fn = getattr(sidebar, "set_relay_status", None)
        if callable(fn):
            try:
                fn(self._relay_issue_list())
            except Exception:
                pass

    def _on_failure_retry(self):
        # The card's "Retry now" (spec §3/§4): re-fire every queued event
        # (attempt budget reset — the user asked for this round), then re-REQ
        # subscriptions that were refused.
        flush = getattr(self.client, "flush_device_queue", None)
        if callable(flush):
            try:
                flush(manual=True)
            except Exception:
                pass
        retry_subs = getattr(self, "client", None)
        if retry_subs is not None:
            fn = getattr(retry_subs, "retry_failed_subscriptions", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass

    def on_relay_log_updated(self, client, line):
        # The Settings → Relays page owns the log now (§C trim); it
        # subscribes to this signal directly. The sidebar call is a no-op
        # shim kept for API stability.
        self.sidebar.append_relay_log(line)

    # --- tor-v1-status (spec gnostr-tor-onion-support-v1 §A.2.3/A.2.4) ---

    def _refresh_tor_icon(self):
        from gnostr import proxy_settings as ps
        from gnostr.util.tor_state import host_is_onion

        onion_count = sum(1 for u in self.client.relay_urls if host_is_onion(u))
        self.sidebar.update_tor_icon(
            self.client.tor_state.value,
            ps.proxy_get("proxy-enabled"),
            onion_count,
            reason=getattr(self.client, "_tor_probe_reason", "ok"),
            host=ps.proxy_get("proxy-host"),
            port=ps.proxy_get("proxy-port"),
        )

    def on_tor_state_changed(self, client, state):
        self._refresh_tor_icon()
        from gnostr.util.tor_state import host_is_onion

        n = sum(1 for u in client.relay_urls if host_is_onion(u))
        if state == "reachable":
            # Re-arm the skip toast for the next DOWN episode (A.2.4).
            self._tor_toast_shown = False
            if n:
                self.add_toast(Adw.Toast(title=vocab.text("tor_toast_conn"), timeout=5))
        elif state in ("down", "disabled") and n:
            # One-time toast per episode: never per-relay, never per-probe.
            if not self._tor_toast_shown:
                self._tor_toast_shown = True
                self.add_toast(
                    Adw.Toast(
                        title=vocab.text("tor_toast_down", n=n),
                        timeout=5,
                    )
                )

    def _start_appdata_sync(self):
        """NIPW1207-P1 (nipw-shield-sync-v1): NIP-78 app-data sync for the
        shield namespace. Needs the LOCAL privkey (NIP-44 self-encryption) —
        a NIP-46-only signer keeps sync off (hard-fallback: no coordinator,
        settings still work locally)."""
        if not self.priv_key or not self.pub_key:
            return
        from gnostr.appdata import AppDataStore
        from gnostr.shield_sync import ShieldSync

        try:
            store = AppDataStore(
                self.client,
                self.pub_key,
                self.priv_key,
                db=self.db,
                timer_factory=_glib_timer,
            )
        except ValueError as e:
            print(f"⚠️ appdata sync unavailable: {e}")
            return
        self._shield_sync = ShieldSync(store)
        # client hook: _handle_event routes own kind-30078 here (getattr'd,
        # invisible to ast-bound fakes); dialogs' write callbacks publish
        # through it too.
        self.client._shield_sync = self._shield_sync
        store.hydrate_from_db()
        store.start()
        # Apply what survived from the last session (restart path); fresh
        # relay state lands via ingest -> apply on the main thread.
        try:
            self._shield_sync.apply()
        except Exception as e:
            print(f"⚠️ shield sync apply failed: {e}")

    def _stop_appdata_sync(self):
        ss = getattr(self, "_shield_sync", None)
        if ss is not None:
            try:
                ss.store.close()
            except Exception:
                pass
        self._shield_sync = None
        self.client._shield_sync = None

    def perform_login(self, priv_hex):
        # The keyring stores the nsec (see KeyManager.save_key) and the startup
        # path hands it straight here, while the login dialog passes hex. Accept
        # both: DMService/get_public_key need hex or they raise on "nsec…".
        if isinstance(priv_hex, str) and priv_hex.startswith("nsec"):
            priv_hex = gnostr.nostr_utils.nsec_to_hex(priv_hex)
        self.priv_key = priv_hex
        self.pub_key = gnostr.nostr_utils.get_public_key(priv_hex)
        # Push keys to the client — the fresh-login dialog path also calls
        # set_keys, so the saved-key startup path must too or publish_* (like,
        # repost, reply, follow) silently no-ops with "No private key loaded".
        self.client.set_keys(self.pub_key, self.priv_key)
        # curator-key-ops-v1 §1: first-run defaults — slurs-v1 and
        # sexual-content-v1 auto-enable exactly once (local-only flag; never
        # re-enables after the user disables them; shock stays off). Runs
        # before the mute recheck so the new words are stamped immediately.
        try:
            from . import keyword_presets as _kp

            if _kp.apply_first_run_defaults(self.db):
                GLib.idle_add(self.client.emit, "mute-sets-updated", "")
        except Exception:
            pass
        # GNOSTR-FLX3 A: the verify worker stamps precomputed mute verdicts
        # at ingest (off-thread); it needs the mute-snapshot hook plus a
        # rebind callback for the bounded recheck loop. Installed per login
        # (the version counter is account-scoped); the initial recheck
        # re-stamps legacy rows that predate the feature. getattr guards:
        # ast-bound fakes lack the hooks.
        snap = getattr(self, "_mute_snapshot_for_worker", None)
        if callable(snap):
            self.client._mute_snapshot_fn = snap
            self.client._mute_recheck_done_fn = getattr(
                self, "_schedule_shield_rebind", None
            )
            recheck = getattr(self.client, "request_mute_recheck", None)
            if callable(recheck):
                recheck()
        # algofeed-v1 §6.3: login / account switch re-owns the owner-relative
        # scores - bump the decay sweep worker (idempotent; the first pass
        # runs the §12 backfill when post_stats was just introduced).
        sweep = getattr(self.client, "request_rank_sweep", None)
        if callable(sweep):
            sweep()
        # Build the DM gateway + service and open the kind-4 subscription at
        # login (not lazily on first rumor) so the inbox/thread views can
        # connect to dm-decrypted immediately.
        self.client.ensure_dm()
        # NIPW1207-P1: NIP-78 app-data sync (shield namespace) — subscribe +
        # hydrate + apply after keys are live.
        self._start_appdata_sync()
        self.main_stack.set_visible_child_name("app")
        self.sidebar.update_status("CONNECTED")
        # multi-account-switching-v1 §E: the switcher identity follows every
        # login path (startup, one-tap unlock, switch, bunker).
        self.sidebar.update_account_identity()
        self._refresh_key_banner()
        self._update_fab_visibility()
        self.update_dm_badge()
        GLib.idle_add(self.client.connect_all)
        # NIPW P1 C2: warm DB evidence (follows + any 30023 persisted by an
        # earlier session) decides the Articles row at login — no REQ here;
        # a first-ever login reveals later via on_contacts_updated/arrival.
        refresh = getattr(self, "_refresh_articles_row", None)
        if callable(refresh):
            GLib.idle_add(refresh)
        # Fresh-DB reveal (fix 2026-12-29): one bounded 30023 probe REQ per
        # login so a new device can discover the section at all (the DB gate
        # above stays evidence-only).
        probe = getattr(self, "_probe_article_evidence", None)
        if callable(probe):
            GLib.idle_add(probe)
        # NIPW1123-P3: same login-time evidence scan for the Goals row.
        refresh_goals = getattr(self, "_refresh_goals_row", None)
        if callable(refresh_goals):
            GLib.idle_add(refresh_goals)
        # H3 (spec nipw-welcome-wizard-v1 §3.2): one meaningful session per
        # login; the counter resets when the signed-in account changes.
        try:
            from .ui.welcome import welcome_get, welcome_set

            if welcome_get("session-account") != self.pub_key:
                welcome_set("session-account", self.pub_key)
                welcome_set("session-count", 1)
            else:
                welcome_set("session-count", welcome_get("session-count") + 1)
        except Exception:
            pass
        # H4 (spec §3.2): one-shot reveal evaluation ~60 s after login, armed
        # once per app start (re-evaluated on the next start if it misses).
        if not getattr(self, "_reveal_timer_armed", False):
            self._reveal_timer_armed = True
            try:
                GLib.timeout_add_seconds(60, self._evaluate_reveal)
            except Exception:
                pass

    def on_raw_toggle(self, _btn=None):
        """GNOSTR-CURATE-P1 (spec §5 S2): raw/filtered toggle for the Global
        Feed. Client-side only — flips the collapse gate and rebuilds the
        visible widgets from the FeedModel window (FeedView.refilter); no
        REQ, no resubscribe, no relay traffic."""
        self._global_raw = not self._global_raw
        self.feed_view.set_raw_mode(self._global_raw)
        self.feed_view.refilter()

    def on_word_reveal_toggle(self):
        """keyword-filter-v1 §8: the filter toggle (sidebar network status
        area, FILTER-ICON) was tapped. The flag already flipped in
        shield_settings (session-only, never persisted); rebind
        the current feed so word-hit rows page back in under the relaxed
        query (p/e/t hits stay excluded). switch_feed re-reads
        _shield_hide_muted() per page, so no source plumbing is needed."""
        feed_type = getattr(self, "active_feed_type", None)
        if feed_type:
            self.switch_feed(feed_type)

    def switch_feed(self, feed_type):
        self.active_feed_type = feed_type
        # GNOSTR-CURATE-P1: the raw/filtered pill only applies to the Global
        # Feed with scoring active (label mirrors the session flag).
        self.feed_view.update_raw_pill()
        # keyword-filter-v1 §8 / FILTER-ICON: reveal counts are
        # per-feed-scope; pushed to the sidebar network status area.
        self.feed_view.update_filter_toggle()
        # Every feed is model-driven (infinite-scroll phase 1): FeedModel
        # owns the window, keyset cursors, and live buffer for following,
        # global and me alike — the FeedSource picks the DB query per kind.
        if feed_type == "following" and self.pub_key:
            contacts = self.db.get_following_list(self.pub_key)
            if contacts:
                # GNOSTR-OUTBOX: entry point moved into the client so the
                # flat vs outbox fan-out decision (with its socket budget)
                # lives next to the resolver it uses. Outbox OFF: identical
                # authors-filter REQ to every read relay.
                self.client.subscribe_following(contacts, limit=50)
            # Zap receipts for everyone in the feed + self (spec §1.4
            # subscription). Runs even with no contacts: own zaps still land.
            self.client.subscribe_zaps(contacts + [self.pub_key])
        elif feed_type == "global":
            # limit matches the model page size so the DB has a full
            # first page (and one backfill page) to paginate over.
            self.client.subscribe(
                "sub_global", {"kinds": [1], "limit": 50}, snapshot=True
            )
        elif feed_type == "me" and self.pub_key:
            self.client.subscribe(
                "sub_me", {"kinds": [1], "authors": [self.pub_key], "limit": 50}
            )
        else:
            return
        self.feed_view.end_feed()
        # GNOSTR-EMPTYFEED (t_7d656db9): a zero-follow account gets the
        # find-your-people view swapped into the feed area in-place instead
        # of a dead-end empty timeline. Feed state, not modal: switching
        # feeds restores the scroll area (end_feed), and
        # _reconcile_emptyfeed_state flips back the moment the follow set
        # goes non-empty. Follows > 0 with an empty feed keeps the normal
        # 'all caught up' empty state — the predicate is the follow set.
        if feed_type == "following" and follow_set_is_empty(contacts):
            self._show_following_discovery()
            return
        # GNOSTR-EMPTYFEED-PULL (t_cc5753e9): arm one automatic pull for
        # this open — if the page lands rendering zero posts, FeedView
        # re-fires this same pull path once (see FeedView._autopull_check).
        # The auto-pull itself re-enters switch_feed; the in-progress flag
        # keeps that pass from re-arming, so a still-empty landing can
        # never loop into a REQ storm.
        self.feed_view.arm_empty_autopull(
            not getattr(self, "_autopull_in_progress", False)
        )
        self.feed_view.start_model_feed(feed_type)

    def _show_following_discovery(self):
        """GNOSTR-EMPTYFEED (t_7d656db9): present the merged find-your-people
        surface (ui/find_people.py, spec nipw-find-your-people-v1 §9) inside
        the feed root page. One instance is cached and re-parented — the same
        component the sidebar row pushes, so the wizard deck and this swap
        never fork the UI. The instance owns client signal connections for
        the window's lifetime (its destroy handler cleans them up), which is
        also what keeps a reattach free of re-REQ churn."""
        try:
            from gnostr.ui.find_people import FindPeopleView
        except ImportError:
            from .ui.find_people import FindPeopleView

        view = getattr(self, "_emptyfeed_discovery", None)
        if view is None:
            view = FindPeopleView(self)
            self._emptyfeed_discovery = view
        self.feed_view.show_discovery(view)

    def _reconcile_emptyfeed_state(self):
        """GNOSTR-EMPTYFEED (t_7d656db9): follow-set transition hook (called
        from on_contacts_updated for OUR key only). While the 'following'
        feed is the active feed, the shown state must match the predicate:
        0 follows -> discovery swap; >= 1 follow -> normal feed (exactly one
        follow counts — no loop, switch_feed itself re-establishes the
        match). A no-op whenever state and predicate already agree, so
        unrelated contacts-updated churn never re-subscribes."""
        if self.active_feed_type != "following" or not self.pub_key:
            return
        showing = bool(getattr(self.feed_view, "discovery_active", lambda: False)())
        empty = follow_set_is_empty(self.db.get_following_list(self.pub_key))
        if showing == empty:
            return
        self.switch_feed("following")

    # --- Community Shield (NIPW-2026-12-03 proposal P1: 10026 -> 30029) ---
    # Flag-gated end to end. community-shield OFF (the gschema default) makes
    # every method below return before a db read or a REQ, so the app stays
    # byte-for-byte the pre-feature build (spec: flag-off assertion).

    def _shield_read_state(self):
        """Raw shield inputs: (coords, records, disabled, friends) or None
        when both flags are off. Pure DB reads (lock-guarded) — safe to call
        from a worker thread. GNOSTR-MAINSTALL split so the off-thread
        recompute shares exactly the main-thread read path."""
        from gnostr import shield_settings as cs

        shield_on = cs.shield_get("community-shield")
        bridge_on = cs.shield_get("friend-mute-bridge")
        if not shield_on and not bridge_on:
            return None
        return (
            self.db.get_subscribed_mute_sets() if shield_on else [],
            self.db.get_mute_sets() if shield_on else {},
            self.db.get_disabled_mute_sets() if shield_on else [],
            self.db.get_friend_mute_lists() if bridge_on else {},
        )

    def _shield_signature_of(self, coords, records, disabled, friends):
        """Applied-membership signature (subscription order, disabled
        toggles, each set's created_at, each friend list's id)."""
        return (
            tuple(coords),
            tuple(sorted(disabled)),
            tuple(records.get(c, {}).get("created_at", 0) for c in coords),
            tuple(
                sorted(
                    (lid, r.get("created_at", 0), r.get("id", ""))
                    for lid, r in friends.items()
                )
            ),
        )

    def _shield_overlay_of(self, coords, records, disabled, friends):
        """Overlay active records: subscribed sets then friend lists (house
        priority order), through the total-cap guard."""
        from gnostr import nip51

        ordered = [records[c] for c in coords if c in records]
        if friends:
            ordered += [friends[lid] for lid in sorted(friends)]
        active, _dropped, _total = nip51.overlay_sets(ordered, disabled)
        # KWV1 pre-warm: normalize each active set's word list once here
        # (the result is memoized with the overlay signature) instead of
        # once per event per word in the feed filter / verdict stamping.
        return [
            dict(r, state=nip51.state_with_word_snapshot(r.get("state") or {}))
            for r in active
        ]

    def _shield_compute_state(self):
        """Full recompute as (state, signature) — or (None, None) when both
        flags are off. Touches no memo fields, so GNOSTR-MAINSTALL runs it
        on a worker thread; the Database lock makes the reads safe."""
        raw = self._shield_read_state()
        if raw is None:
            return None, None
        coords, records, disabled, friends = raw
        signature = self._shield_signature_of(coords, records, disabled, friends)
        active = self._shield_overlay_of(coords, records, disabled, friends)
        from gnostr import nip51

        state = (
            (nip51.state_with_word_snapshot(self.db.get_mute_state()), active)
            if active
            else None
        )
        return state, signature

    def _mute_snapshot_for_worker(self):
        """FLX3 A: (version, own_state, active_overlay_records) for the
        verify worker's verdict stamping and the bounded recheck loop.
        Worker-safe by construction — these are exactly the reads
        _shield_compute_state already runs off-main since GNOSTR-MAINSTALL
        (Database lock makes them safe). The version is the account-scoped
        mute-version counter: rows stamped at an older version are
        re-evaluated lazily after every mute-set change."""
        state, _sig = self._shield_compute_state()
        from gnostr import nip51

        own = nip51.state_with_word_snapshot(self.db.get_mute_state())
        active = state[1] if state else None
        return (self.db.get_mute_version(), own, active)

    def _shield_active_sets(self):
        """Return (own_mute_state, active_set_records) for the current local
        state, or None when nothing is applied.

        None means "no overlay": both flags are off, or no subscribed set and
        no friend list has resolved/enabled yet — graceful degradation, an
        unresolvable set never hides the feed. Memoised on the
        applied-membership signature (subscription order, disabled toggles,
        each set's created_at, each friend list's id) so FeedModel's per-row
        filter does not re-parse JSON state per row.

        Mute Carrier Bridge (proposal P3): friend kind-10000 lists
        ('friend:<pubkey>' list_ids) join the same overlay list AFTER the
        subscribed sets, so the house priority order (own list first) and the
        total-cap guard (overlay_sets) apply unchanged.
        """
        raw = self._shield_read_state()
        if raw is None:
            return None
        coords, records, disabled, friends = raw
        signature = self._shield_signature_of(coords, records, disabled, friends)
        if signature != self._shield_signature:
            active = self._shield_overlay_of(coords, records, disabled, friends)
            from gnostr import nip51

            self._shield_signature = signature
            self._shield_state = (
                (nip51.state_with_word_snapshot(self.db.get_mute_state()), active)
                if active
                else None
            )
        return self._shield_state

    def shield_feed_filter(self, feed_type=None):
        """FeedView hook (ui/feed_view.py `start_model_feed`): return a
        `row -> True hides the row` callable for FeedModel, or None.

        mute-ux-v1 §4.3 two-tier contract: the OWN mute list is baseline
        NIP-51 behavior and is ALWAYS evaluated (no flag — muting someone
        must hide their posts even with community-shield and the friend
        bridge OFF). The Community Shield / friend-bridge OVERLAY tier
        stays flag-gated and byte-for-byte unchanged inside
        `_shield_active_sets`. None is returned only when there is nothing
        to evaluate at all (empty own list AND no overlay) — the pre-feature
        fast path.

        GNOSTR-CWFILTER: `feed_type` ('following'|'global'|'me') gates the
        OWN tier ONLY on the global feed via the `feed-hide-muted` toggle
        (default True). Toggle off on global => None => muted posts show.
        Following/me feeds ignore the toggle: unchanged behaviour per §4.3.
        feed_view passes it; no-arg calls (older call sites/tests) keep the
        old all-feeds behaviour.
        """
        from gnostr import nip51

        if feed_type == "global":
            from gnostr import shield_settings as cs

            if not cs.shield_get("feed-hide-muted"):
                return None

        own = self.db.get_mute_state()
        own_has = any(own.get(k) for k in ("p", "word", "t", "e"))
        # KWV1 pre-warm, LAZY: the WordSnapshot is built on the first row
        # that actually falls through to live matching, then reused for the
        # rest of the closure's life. Rows stamped with a fresh verdict
        # never trigger it — the FLX3 zero-normalize read path is pinned by
        # tests/test_flx3_mute_verdicts.py::test_flag_read_path_zero_normalize_calls.
        _own_snap = [None]

        def _own_snapped():
            if _own_snap[0] is None:
                _own_snap[0] = nip51.state_with_word_snapshot(own)
            return _own_snap[0]

        state = self._shield_active_sets()
        if state is None:
            if not own_has:
                return None
            active = None
        else:
            # Fresh `own` (not the memoized copy): the own tier always wins
            # and must see the current list even when the overlay signature
            # is unchanged. mute_set_match evaluates own first, then the
            # overlay.
            _own_cached, active = state
        # GNOSTR-FLX3 A: rows stamped with a verdict at the CURRENT mute
        # version read the stored flag — zero normalize_text work on the
        # main thread (the FLX1 stall dumps caught per-row text
        # normalization inside mute_state_match here). Rows without a fresh
        # verdict (legacy rows, or rows predating a mute-set change) fall
        # back to the shipped synchronous match; the bounded worker recheck
        # re-stamps them off-thread and the rebind flips them onto the fast
        # path. getattr guard: ast-bound fakes lack the version counter.
        _get_ver = getattr(self.db, "get_mute_version", None)
        ver = _get_ver() if callable(_get_ver) else None
        # keyword-filter-v1 §8: session reveal (feed chip). Read ONCE per
        # closure — toggling the chip restarts the feed, so a fresh closure
        # always sees the new value; rows inside one closure are consistent.
        try:
            from gnostr import shield_settings as _cs

            _reveal = bool(_cs.get_word_reveal())
        except Exception:
            _reveal = False

        def _filter(row):
            try:
                if row.get("mute_ver") == ver and row.get("mute_flag") is not None:
                    if not row["mute_flag"]:
                        return False
                    if _reveal and str(row.get("mute_reason") or "").endswith(":word"):
                        return False
                    return True
            except Exception:
                pass
            if active is None:
                match = nip51.mute_state_match(
                    _own_snapped(), nip51.event_from_feed_row(row)
                )
            else:
                match = nip51.mute_set_match(
                    _own_snapped(), active, nip51.event_from_feed_row(row)
                )
            if match is None:
                return False
            if _reveal and getattr(match, "tag_type", "") == "word":
                return False
            return True

        return _filter

    def _on_mute_list_updated(self, _client=None, _pubkey=None):
        """Own kind-10000 changed (local mute/unmute publish, or a replace
        from another device via the ingest gate). The own tier is ALWAYS
        evaluated (mute-ux-v1 §4.3), so the feed rebinds regardless of the
        shield flags; the memoized overlay state is dropped so its own-list
        copy refreshes too (signature reset forces a rebuild)."""
        self._shield_state = None
        self._shield_signature = None
        # GNOSTR-FLX3 A: the own list changed — stored verdicts are stale.
        # Bump the version (rows now read as stale) and re-stamp them
        # off-thread, bounded. getattr guards: ast-bound fakes lack the
        # counter / the client hook.
        bump = getattr(self.db, "bump_mute_version", None)
        if callable(bump):
            bump()
        recheck = getattr(getattr(self, "client", None), "request_mute_recheck", None)
        if callable(recheck):
            recheck()
        self._schedule_shield_rebind()

    def _on_mute_sets_signal(self, _client=None, coord=None):
        """own 10026 landed / a subscribed set resolved / a local add-remove-
        toggle happened / a friend 10000 landed (P3). Recompute the applied
        membership and rebind the current feed only when it actually changed
        (a set landing that is not subscribed, or a content-only edit, does
        not churn the feed). Both flags off: return before any db read — the
        signal is inert.

        GNOSTR-MAINSTALL: the recompute used to run HERE on the main thread —
        4-5 DB reads behind the shared Database lock, and the FLX1 stall
        watchdog caught it blocking the loop for seconds during a relay
        write burst. Now the signal only arms a 250 ms debounce (coalesces
        the burst a relay flush produces); the recompute runs on a worker
        thread and the memo install + rebind decision land back on main via
        GLib.idle_add."""
        from gnostr import shield_settings as cs

        if not (
            cs.shield_get("community-shield") or cs.shield_get("friend-mute-bridge")
        ):
            return
        if getattr(self, "_shield_recompute_pending", False) or getattr(
            self, "_shield_recompute_inflight", False
        ):
            return  # coalesce: one recompute armed or in flight at a time
        self._shield_recompute_pending = True

        def _kick():
            self._shield_recompute_pending = False
            self._shield_recompute_async()
            return False

        GLib.timeout_add(250, _kick)

    def _shield_recompute_async(self):
        """Worker-thread recompute (GNOSTR-MAINSTALL): the DB reads happen
        off the main loop; only the memo install and the rebind decision run
        on main via GLib.idle_add."""
        self._shield_recompute_inflight = True

        def _worker():
            try:
                state, signature = self._shield_compute_state()
            except Exception:
                self._shield_recompute_inflight = False
                return

            def _install():
                self._shield_recompute_inflight = False
                if signature is None or signature == self._shield_signature:
                    return False  # nothing changed (or flags flipped off)
                before = (
                    tuple(r.get("coord") for r in self._shield_state[1])
                    if self._shield_state
                    else ()
                )
                self._shield_signature = signature
                self._shield_state = state
                after = tuple(r.get("coord") for r in state[1]) if state else ()
                # GNOSTR-FLX3 A: the overlay moved (membership OR set
                # content — the signature covers both), so stored mute
                # verdicts are stale: bump the version and re-stamp them
                # off-thread, bounded. The feed rebind only matters when
                # the applied membership itself changed. getattr guards:
                # ast-bound fakes lack the counter / the client hook.
                bump = getattr(self.db, "bump_mute_version", None)
                if callable(bump):
                    bump()
                recheck = getattr(
                    getattr(self, "client", None), "request_mute_recheck", None
                )
                if callable(recheck):
                    recheck()
                if after != before:
                    self._schedule_shield_rebind()
                return False

            GLib.idle_add(_install)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_shield_flag_changed(self, key=None):
        """community-shield / friend-mute-bridge switch flipped in Settings.
        ON: pull the own 10026 / friend lists now (client-side, flag-gated
        inside) and rebind so already loaded rows get filtered. OFF: drop the
        cached overlay and rebind to the plain feed."""
        from gnostr import shield_settings as cs

        if key not in ("community-shield", "friend-mute-bridge"):
            return
        self._shield_state = None
        self._shield_signature = None
        if cs.shield_get(key):
            GLib.idle_add(self.client.on_shield_setting_changed, key)
        self._schedule_shield_rebind()

    def shield_hidden_reason(self, row):
        """Hidden-reason attribution label for a feed row ('' when visible).

        Mute Carrier Bridge (proposal P3): the pinned copy is \"hidden by
        word '...' from @petname's mute list\" — friend matches name the
        friend (profile display_name/name, hex prefix fallback), own matches
        stay plain, subscribed sets name the set. Shares #77's ShieldMatch
        provenance so the attribution can never drift from what actually
        hid the row."""
        from gnostr import nip51

        state = self._shield_active_sets()
        if state is None:
            return ""
        own, active = state
        match = nip51.mute_set_match(own, active, nip51.event_from_feed_row(row))
        if match is None:
            return ""
        petname = ""
        if match.origin == "friend":
            try:
                prof = self.db.get_profile(match.set_author) or {}
            except Exception:
                prof = {}
            petname = prof.get("display_name") or prof.get("name") or ""
        return nip51.hidden_reason_label(match, petname)

    def _schedule_shield_rebind(self):
        """Coalesce rebinds: one 10026 plus N resolved sets fire N+1
        mute-sets-updated signals — the feed is rebuilt once, on idle."""
        if self._shield_rebind_pending:
            return
        self._shield_rebind_pending = True

        def _rebind():
            self._shield_rebind_pending = False
            feed_type = getattr(self, "active_feed_type", None)
            if feed_type and getattr(self, "feed_view", None) is not None:
                self.switch_feed(feed_type)
            return False

        GLib.idle_add(_rebind)

    def make_post_widget(self, event_id, event=None, profiles=None):
        """Hydrate a PostWidget for a window id from the DB (the DB is the
        source of truth — FeedModel stores ids, not content). No-op when
        the widget already exists or the row is missing (e.g. a global/me
        event evicted from a feed that doesn't persist it).

        `event` lets batch callers (feed hydration prefetch) hand over the
        already-fetched row so no per-widget query runs (VID-FLX1-FREEZE).
        `profiles` is the same idea for kind-0 metadata (GNOSTR-FLX2): a
        {pubkey: profile} dict from Database.get_profiles_bulk, so a batch
        costs one IN query instead of one get_profile per widget.
        """
        if event_id in self.event_widgets:
            return
        ev = event if event is not None else self.db.get_event_by_id(event_id)
        if ev is None:
            return
        # GNOSTR-FLX2: prefetched author profile when the batch provided one
        # (falsy/missing falls back to the LRU-cached get_profile inside the
        # widget).
        prof = profiles.get(ev["pubkey"]) if profiles else None
        # trust-shield-v1 §3.1: low-rank authors render as a collapsed stub.
        # Flag off (default) => decide() is always 'normal' => untouched path.
        # nipw-bot-guard-v1: the event rides along for the reply-timing rung.
        # GNOSTR-CURATE-P1: the Global Feed raw toggle skips the decision
        # entirely (raw = unfiltered: no collapse, no fetch trigger).
        if (
            not (self.active_feed_type == "global" and self._global_raw)
            and self.client.trust_shield_decide(ev["pubkey"], event=ev) == "collapse"
        ):
            TrustStubWidget(
                self,
                ev["pubkey"],
                ev["content"],
                ev["id"],
                created_at=ev.get("created_at"),
                profile=prof,
            )
            return
        # GNOSTR-CWFILTER: 'content-warning'/'spoiler' tagged notes render as
        # a collapsed Reveal card — global feed only (nip36.should_collapse
        # gates the feed type; following-feed path is byte-for-byte the old
        # PostWidget construction), toggle-gated, and session-revealed ids
        # skip collapsing entirely.
        from gnostr import nip36
        from gnostr import shield_settings as cw_cs

        if nip36.should_collapse(
            ev,
            self.active_feed_type,
            cw_cs.shield_get("feed-hide-content-warnings"),
            self._cw_revealed,
        ):
            CWStubWidget(
                self,
                ev["pubkey"],
                ev["content"],
                ev["id"],
                ev.get("tags", []),
                created_at=ev.get("created_at"),
                profile=prof,
            )
            return
        w = PostWidget(
            self,
            ev["pubkey"],
            ev["content"],
            ev["id"],
            ev.get("tags", []),
            created_at=ev.get("created_at"),
            collapse_cap=collapse_util.collapse_chars(),
            profile=prof,
        )
        # keyword-filter-v1 §8: a revealed word-hit row carries a thin
        # 'filtered' marker naming the matching list (ShieldMatch.set_title).
        # Only reachable while the reveal chip is on — mute_flag=1 rows are
        # otherwise never rendered here. Re-match through the same snapshot
        # the verdict worker uses so the title cannot drift from the hit.
        if ev.get("mute_flag") and str(ev.get("mute_reason") or "").endswith(":word"):
            try:
                from gnostr import nip51 as _nip51
                from gnostr import shield_settings as _cs

                if _cs.get_word_reveal():
                    _fn = getattr(self, "_mute_snapshot_for_worker", None)
                    snap = _fn() if callable(_fn) else None
                    title = ""
                    if snap:
                        _ver, _own, _active = snap
                        m = _nip51.mute_set_match(
                            _own, _active or [], _nip51.event_from_feed_row(ev)
                        )
                        if m is not None and getattr(m, "tag_type", "") == "word":
                            title = m.set_title or ""
                    w.set_filtered_note(f"Filtered — {title or 'your word list'}")
            except Exception:
                pass
        # algofeed-v1 §11: transparency line for ranked feeds, built from
        # the _rank_* aggregates the page query already read (no scoring
        # at render, §13). None for chronological feeds and for live-
        # prepended posts with no stored aggregates yet.
        try:
            why = self._rank_why_text(ev)
            if why:
                w.set_rank_why(why)
        except Exception:
            pass

    def _rank_why_text(self, ev):
        """§11 transparency labels per active ranking:
        pulse: '5 zaps - 2 from people you follow', zero: 'Fresh - no zaps yet'.
        liked: '3 likes', zero: 'Fresh - no reactions yet'.
        circle: '2 of your follows follow this author'.
        filtered/chronological: no label (a filter, not a ranking).
        Aggregates come from the event dict when it carries them, else the
        ranked source's page cache."""
        from gnostr import shield_settings as cs

        ranking = cs.shield_get("feed-ranking")
        if ranking not in ("pulse", "engage", "liked", "circle"):
            return None
        meta = ev
        if not any(k.startswith("_rank_") for k in meta):
            src = getattr(getattr(self, "feed_model", None), "source", None)
            meta = getattr(src, "rank_meta", {}).get(ev["id"])
        if not meta:
            return None
        if ranking == "pulse":
            zc = int(meta.get("_rank_zap_count", 0) or 0)
            if zc <= 0:
                return "Fresh - no zaps yet"
            zf = int(meta.get("_rank_zap_follow_count", 0) or 0)
            if zf > 0:
                return f"{zc} zaps - {zf} from people you follow"
            return f"{zc} zaps"
        if ranking == "engage":
            # engfeed-v1: show what the ranking actually saw. Replies lead
            # (the heaviest weight), then likes, then sats.
            rp = int(meta.get("_rank_replies", 0) or 0)
            rx = int(meta.get("_rank_reactions", 0) or 0)
            zs = int(meta.get("_rank_zap_sats", 0) or 0)
            parts = []
            if rp > 0:
                parts.append(f"{rp} repl{'y' if rp == 1 else 'ies'}")
            if rx > 0:
                parts.append(f"{rx} likes")
            if zs > 0:
                parts.append(f"{zs} sats")
            if not parts:
                return "Fresh - no engagement yet"
            return ", ".join(parts)
        if ranking == "liked":
            rc = int(meta.get("_rank_reactions", 0) or 0)
            if rc <= 0:
                return "Fresh - no reactions yet"
            return f"{rc} likes"
        # circle: bridge count is >= 1 by construction (a zero-bridge post
        # cannot appear in the feed); no label rather than a wrong one.
        bridges = int(meta.get("_rank_bridges", 0) or 0)
        if bridges <= 0:
            return None
        return f"{bridges} of your follows follow this author"

    def trust_reveal(self, author_pk):
        """trust-shield-v1 §3.1 'Show post': reveal instantly (content is
        already hydrated — no refetch) and swap every rendered stub of this
        author for the full card. Session-only: a relaunch re-collapses."""
        self.client.trust_shield_reveal(author_pk)
        for eid, w in list(self.event_widgets.items()):
            if not getattr(w, "is_trust_stub", False) or w.pubkey != author_pk:
                continue
            parent = w.get_parent()
            if parent is None:
                continue
            prev = w.get_prev_sibling()
            ev = self.db.get_event_by_id(eid)
            if ev is None:
                continue
            # (cap computed via a local so the FEED-TRUNC source-pin in
            # test_feed_collapse keeps counting exactly its two feed sites)
            _cap = collapse_util.collapse_chars()
            PostWidget(
                self,
                ev["pubkey"],
                ev["content"],
                ev["id"],
                ev.get("tags", []),
                created_at=ev.get("created_at"),
                collapse_cap=_cap,
            )  # re-registers eid in event_widgets
            # Gtk.Box has no index-based insert (see insert_time_sorted):
            # land the full card after the stub's previous sibling, then
            # drop the stub — the new card occupies the stub's exact slot.
            # (test_cw_filter_gtk_real caught the old parent.insert() call
            # raising AttributeError on a real Box under the mocked tier-1.)
            parent.insert_child_after(self.event_widgets[eid], prev)
            parent.remove(w)

    def cw_reveal(self, event_id):
        """GNOSTR-CWFILTER 'Reveal' on a collapsed content-warning card:
        expand instantly (content is already hydrated — no refetch) and keep
        the event expanded for the session: the id lands in _cw_revealed so
        every later rebuild (feed switch, hydration) builds the full card.
        Session-only like trust_reveal — a relaunch re-collapses."""
        self._cw_revealed.add(event_id)
        w = self.event_widgets.get(event_id)
        if w is None or not getattr(w, "is_cw_stub", False):
            return
        parent = w.get_parent()
        if parent is None:
            return
        prev = w.get_prev_sibling()
        ev = self.db.get_event_by_id(event_id)
        if ev is None:
            return
        # (cap via a local so test_feed_collapse's exact-string source-pin
        # keeps counting exactly its two feed sites — trust_reveal precedent)
        _cap = collapse_util.collapse_chars()
        PostWidget(
            self,
            ev["pubkey"],
            ev["content"],
            ev["id"],
            ev.get("tags", []),
            created_at=ev.get("created_at"),
            collapse_cap=_cap,
        )  # re-registers event_id in event_widgets
        parent.insert_child_after(self.event_widgets[event_id], prev)
        parent.remove(w)


class GnostrApp(Adw.Application):
    # GNOSTR-DEVICEHOOK defaults; main() overwrites both from the hidden
    # CLI flags (see parse_test_hook_args). Production runs never set them.
    _test_open_page = None
    _test_dump_page = False

    def __init__(self, **kwargs):
        super().__init__(
            application_id="tech.livingonlinux.gnostr",
            flags=Gio.ApplicationFlags.FLAGS_NONE,
            **kwargs,
        )

    def do_activate(self):
        # VID-PROXY-MEDIA: apply the proxy env at process start, BEFORE
        # Gst.init and any other Gio network use. GLib pins the default
        # proxy resolver as a per-process singleton at its first lookup,
        # and flatpak injects GIO_USE_PROXY_RESOLVER=portal into the
        # sandbox — binding first means GProxyResolverPortal forever.
        # Applying here (Tor ON at startup ⇒ http_proxy=socks5://...) lets
        # the vendored environment module win even under the portal default
        # (verified in-app: resolver rebinds to GEnvironmentProxyResolver).
        proxy_env.apply_proxy_env()
        # Initialize GStreamer for video/GIF support
        try:
            from gi.repository import Gst

            Gst.init(None)
        except Exception as e:
            print(f"GStreamer init failed: {e}")
        from . import debug_resize

        # Register CSS BEFORE presenting so the first window layout pass sees
        # the toast rule: narrow phones (e.g. Librem 5: 720 px panel at scale
        # 2 = 360 logical px) cannot fit libadwaita's fixed 368 px toast
        # (+margins = 384 px) and warn "AdwToastOverlay exceeds MainWindow
        # width"; min-width:0 releases it (measured on-device: overlay min
        # drops 384 -> 51). GTK CSS has no @media/max-width — plain min-width.
        css = Gtk.CssProvider()
        css.load_from_string(
            ".liked { color: @accent_color; }"
            ".liked image { color: @accent_color; }"
            # Consolidated zap button: highlighted once this user has a
            # verified receipt for the post (mirrors .liked; separate class
            # so zap state never couples to like state).
            ".zap-active { color: @accent_color; }"
            ".zap-active image { color: @accent_color; }"
            ".toast { min-width: 0px; }"
            # DM chat bubbles (contract: 16px radius; 70% max width is
            # enforced in code via set_max_width_chars — GTK CSS has no
            # percentage widths, and background-alpha is not a GTK property)
            ".dm-bubble { border-radius: 16px; padding: 8px 12px; }"
            ".dm-in { background-color: alpha(@card_bg_color, 1); }"
            ".dm-out { background-color: alpha(@accent_bg_color, 1); color: @accent_fg_color; }"
            ".dm-bubble-error { background-color: alpha(@error_bg_color, 0.25); }"
            # trust-shield-v1 §3.1: the 'Low rank' pill on a collapsed stub
            ".pill-low-trust { border-radius: 999px; padding: 2px 10px;"
            " color: @warning_color;"
            " background-color: alpha(@warning_bg_color, 0.18); }"
            # Inbox skeleton shimmer (fixed 64px rows; removed on first
            # gateway result, never on a timer)
            ".dm-skeleton { border-radius: 8px;"
            " background-color: alpha(@text_color, 0.08); }"
            ".dm-unread-dot { color: @accent_color; }"
            # Status-icon state colors (sidebar footer network icon + tor
            # icon carry these classes; the emoji they replaced were colored
            # by the glyph itself, a symbolic icon needs explicit color).
            ".success { color: @success_color; }"
            ".warning { color: @warning_color; }"
            ".error { color: @error_color; }"  # VID-DECODE-UX: the label shown over a video area when decodebin3
            # found no video pad (codec gap or dead/404 media). Brand ink
            # (@text_color), dimmed so it reads as a note, not an error shout.
            ".video-unsupported { color: alpha(@text_color, 0.75);"
            " padding: 8px 12px; font-size: 0.95em; }"
            # VID-S1: VideoStage backdrop — near-opaque black so the expanded
            # video reads as the only content (letterbox bars included).
            ".video-stage-backdrop { background-color: rgba(0, 0, 0, 0.96); }"
            # IMGZOOM: image viewer backdrop — same near-opaque black as the
            # video stage so images read as the only content.
            ".image-stage-backdrop { background-color: rgba(0, 0, 0, 0.96); }"
            # DRAFTS-ACCENT: libadwaita flattens headerbar buttons
            # (button.flat), so a bare .suggested-action there renders
            # white-on-transparent (measured on Librem 5). Re-assert the
            # accent with the higher-specificity headerbar selector. Named
            # theme colors only — follows the user accent picker, light/
            # dark, and high-contrast; a hardcoded hex is off-convention.
            "headerbar button.suggested-action { background-image: none;"
            " background-color: @accent_bg_color;"
            " color: @accent_fg_color; }"
            # NIP-58 badge monogram chip (spec badges-ux-v1 §Q4 ladder step
            # 2): INK circle + warm glyph, used when a definition has no
            # image/thumb. Sizes are set in code (set_size_request).
            ".badge-monogram { background-color: #282620; color: #f5f2ea;"
            " border: 1px solid alpha(#f5f2ea, 0.35); border-radius: 999px;"
            " font-weight: bold; }"
            ".badge-monogram-lg { font-size: 36px; }"
            # link-enrichment-v1 §5.2: LinkCard in the article reader. The
            # card IS a flat Gtk.Button carrying the house .card chrome, so
            # only the radius is restated here. The thumb slot's 120x68 size
            # is ALSO set in code (set_size_request) — the CSS mins are the
            # spec's belt, the code size is the brace that can never be
            # overridden by a theme (G13 overflow class).
            ".link-card { border-radius: 12px; }"
            ".link-card:hover { background-color: alpha(@text_color, 0.06); }"
            # Thumb slot background = the placeholder, visible until slice D
            # swaps in a real texture over the centered service icon.
            ".link-card-thumb { min-width: 120px; min-height: 68px;"
            " border-radius: 8px;"
            " background-color: alpha(@text_color, 0.06);"
            " color: alpha(@text_color, 0.7); }"
            # Service pill: same 999px shape as .pill-low-trust, accent-tinted
            # so it reads as 'this is YouTube', not a warning. Named theme
            # colors only (follows the accent picker + light/dark).
            ".link-card-service { border-radius: 999px; padding: 2px 10px;"
            " background-color: alpha(@accent_bg_color, 0.18);"
            " color: @accent_color; }"
        )
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
        win = self.props.active_window
        if not win:
            win = MainWindow(application=self)
        debug_resize.install(win)
        win.present()
        # GNOSTR-DEVICEHOOK: arm the test-only navigation hook (inert
        # unless the hidden flags were parsed out of argv in main()).
        if self._test_open_page or self._test_dump_page:
            win.arm_test_hook(self._test_open_page, self._test_dump_page)


# GNOSTR-DEVICEHOOK: test-only navigation hook (tests/test_devicehook.py).
# The Librem 5 rig cannot inject touch (the PureOS kernel silently drops
# ABS_MT_POSITION writes, uinput virtual touchscreens are never hotplugged,
# and this GTK build exposes no usable ATK actions), so on-device gates
# drive navigation through these hidden flags instead of taps. They are
# stripped from argv before GApplication sees them and are completely inert
# when absent — zero production behavior change.
TEST_HOOK_PAGES = ("menu", "feed", "global")


def parse_test_hook_args(argv):
    """Pull --open-page <menu|feed|global> and --dump-page out of argv.

    Returns (open_page, dump_page, cleaned_argv) with the flags removed so
    GApplication never rejects them as unknown options. GNOSTR_TEST_DUMP_PAGE=1
    is the env companion for --dump-page. An unknown page name disables the
    hook with a stderr warning — silently showing the wrong page is worse
    than showing none."""
    open_page = None
    dump_page = os.environ.get("GNOSTR_TEST_DUMP_PAGE", "") == "1"
    rest = list(argv[1:])
    cleaned = list(argv[:1])
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--open-page" and i + 1 < len(rest):
            open_page = rest[i + 1]
            i += 2
            continue
        if arg.startswith("--open-page="):
            open_page = arg.split("=", 1)[1]
            i += 1
            continue
        if arg == "--dump-page":
            dump_page = True
            i += 1
            continue
        cleaned.append(arg)
        i += 1
    if open_page is not None and open_page not in TEST_HOOK_PAGES:
        print(
            "gnost: unknown --open-page %r (use: %s)"
            % (open_page, ", ".join(TEST_HOOK_PAGES)),
            file=sys.stderr,
        )
        open_page = None
    return open_page, dump_page, cleaned


def main(version):
    # GNOSTR-DEVICEHOOK: strip the test-only flags before GApplication
    # rejects them (inert no-op when absent — see parse_test_hook_args).
    open_page, dump_page, argv = parse_test_hook_args(sys.argv)
    app = GnostrApp()
    app._test_open_page = open_page
    app._test_dump_page = dump_page
    return app.run(argv)


if __name__ == "__main__":
    main(None)
