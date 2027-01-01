import collections
import threading
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk, Pango

import gnostr.nostr_utils as nostr_utils
from gnostr.key_manager import KeyManager

from . import search_core, vocab
from .util import collapse as collapse_util


def _rel_time(ts, now=None):
    """Compact relative age for the sync-status line ('2 min ago')."""
    now = int(time.time()) if now is None else int(now)
    d = max(0, now - int(ts or 0))
    if d < 60:
        return "just now"
    if d < 3600:
        return f"{d // 60} min ago"
    if d < 86400:
        return f"{d // 3600} hr ago"
    return f"{d // 86400} d ago"


def relay_sync_status_text(client, now=None):
    """RELAYCFG-R5 (spec relay-config-ordering-truth-v1 §4): the one sync-
    status line under the relay page title. Pure (client state in, text out)
    so tier-1 tests can assert every state without a display. Precedence:
    open conflicts > reconcile in flight > queued publish > accepted sync.
    None = nothing to say yet (never published this account)."""
    conflicts = getattr(client, "relay_sync_conflicts", None) or []
    if conflicts:
        return vocab.text("relay_sync_status_conflicts", n=len(conflicts))
    if getattr(client, "_relay_pull", None) is not None:
        return vocab.text("relay_sync_status_syncing")
    try:
        pending = client.relay_list_publish_pending()
    except Exception:
        pending = False
    if pending:
        return vocab.text("relay_sync_status_pending")
    lp = getattr(client, "relay_list_last_publish", None)
    if isinstance(lp, dict) and lp.get("ok"):
        return vocab.text("relay_sync_status_synced", ago=_rel_time(lp.get("ts", 0), now))
    return None


def build_relay_conflict_row(conflict, on_keep, on_accept):
    """RELAYCFG-R5 (spec §4): one persistent conflict row — url + reason and
    the two manual overrides (Keep mine / Accept relay). Module-level so the
    gtk_real harness builds it against real Adw/Gtk; on_keep/on_accept take
    the url. The reconciler never guesses: these buttons are the ONLY way a
    conflict resolves."""
    url = str(conflict.get("url", ""))
    row = Adw.ActionRow(title=url)
    row.set_subtitle(str(conflict.get("reason") or "differs from another device"))
    row.set_activatable(False)
    keep = Gtk.Button(label=vocab.text("relay_conflict_keep"))
    keep.set_valign(Gtk.Align.CENTER)
    keep.connect("clicked", lambda _b, _u=url: on_keep(_u))
    accept = Gtk.Button(label=vocab.text("relay_conflict_accept"))
    accept.set_valign(Gtk.Align.CENTER)
    accept.connect("clicked", lambda _b, _u=url: on_accept(_u))
    row.add_suffix(accept)
    row.add_suffix(keep)
    return row


def _teardown_zap_backend(parent_window):
    """ln-wallet-ux-v1 §1.4: drop the cached zap backend so the next use
    rebuilds from the (possibly changed) stored NWC URI. Without this a
    saved/removed connection keeps zaps and the Wallet page on a stale
    socket (two websockets, split status)."""
    backend = getattr(parent_window, "_zap_backend", None)
    if backend is not None:
        try:
            backend.close()
        except Exception:
            pass
        parent_window._zap_backend = None


def _do_remove_nwc(window):
    """§2.3 Remove flow core (module-level so tier-1 tests drive it with a
    stub window + stub keyring). Keyring delete runs off-main; only on
    success do we clear the rows + label, tear down the cached backend,
    and toast. delete_uri() False => keyring unavailable: toast, change
    nothing else."""
    from gnostr.key_manager import NWCUriManager, run_off_main
    from gnostr.wallet import budget as wallet_budget

    def done(ok):
        if not ok:
            window.add_toast(Adw.Toast(title="Could not remove — keyring unavailable"))
            return
        wallet_budget.wallet_set("nwc-connection-label", "")
        window.nwc_uri_row.set_text("")
        window.nwc_label_row.set_text("")
        _teardown_zap_backend(window.parent_window)
        window.add_toast(Adw.Toast(title="Wallet connection removed"))

    run_off_main(NWCUriManager.delete_uri, done)


def app_version(app=None, version_file="/app/share/gnostr/VERSION"):
    """Release-pipeline-v1 §2.3 (VER-SYNC amendment): the version Settings /
    About show — it mirrors the actual build artifact. Precedence:

    1. ``version_file`` — the VERSION baked into the bundle (meson installs
       the repo-root VERSION beside the modules as /app/share/gnostr/VERSION;
       the canonical deploy script stamps it with
       ``git describe --tags --always --dirty`` and the release workflow
       writes the exact tag). Missing, empty, or unreadable files fall
       through cleanly.
    2. ``Gio.Application.get_application_version()`` — anything that surfaces
       a version onto the application object lands here for free (the §3.4
       ``x-app-version`` ostree metadata is not readable from inside the
       sandbox, so this only serves embedders that set it explicitly).
    3. The in-repo ``__version__`` mirror, which the CI version gate (§3.1)
       keeps equal to the tag for every released build. Lazy import of
       ``__version__`` avoids any package-init ordering question (dialogs is
       imported from main, which __init__ imports).

    ``version_file`` is injectable so tier-1 tests can point it at a tmp
    file; the literal default is evaluated at def time, keeping
    ast-extraction harnesses free of module-level constant requirements.
    """
    try:
        with open(version_file, encoding="utf-8") as fh:
            v = fh.read().strip()
        if v:
            return v
    except OSError:
        v = None  # missing / unreadable: next precedence
    try:
        if app is None:
            app = Gio.Application.get_default()
        v = app.get_application_version() if app is not None else None
    except Exception:
        v = None
    if v:
        return v
    from . import __version__

    return __version__


class RelayPreferencesWindow(Adw.PreferencesWindow):
    """Settings (spec relays-and-settings-v1 §B + settings-ux-v1 §3):
    eight pages — Account / Content filters / Relays & sync / Media /
    Display / Wallet / Network / About (PAGE_IDS below). The Relays page
    shows one AdwExpanderRow per relay entry in preference order — role
    switches and per-relay details live inside the expander, the row
    subtitle carries the role summary, and the suffixes are up/down/remove
    at >=44px (tux Q1). Relay Activity is a collapsed group at the bottom
    of the page with its own horizontal scroll region (tux Q2). The
    last-used page is persisted via client.set_settings_page (AC6 / tux
    change 6)."""

    # settings-ux-v1 §3 page order. SETUX-C1: Content filters is page 2 —
    # the #260 filters hub plus the five filter groups migrated off Network.
    # SETUX-C2: Display (page 5, between media and wallet) + About (page 8,
    # last). The persisted settings_page is an id, not a title (spec M6): a
    # stale value simply fails the `in PAGE_IDS` check and the window opens
    # on Account.
    PAGE_IDS = (
        "account",
        "filters",
        "relays",
        "media",
        "display",
        "wallet",
        "network",
        "about",
    )

    def __init__(self, nostr_client, parent_window):
        super().__init__()
        self.set_transient_for(parent_window)
        self.set_modal(True)
        self.set_title("Settings")
        self.client = nostr_client
        # H5 (spec nipw-welcome-wizard-v1): the Welcome rows route to the
        # main window (wizard + reveal are main-window surfaces).
        self.parent_window = parent_window
        # url -> {"row": ExpanderRow, "switches": {...}, "details": {...}}
        self.relay_rows = {}
        self._log_lines = collections.deque(maxlen=200)

        # Eight pages (SETUX-C1/C2), kept as attributes so the AC6 page
        # persistence can map page <-> id without a lookup table
        # (page_id + "_page").
        self.account_page = Adw.PreferencesPage(
            title="Account", icon_name="avatar-default-symbolic"
        )
        # settings-ux-v1 §3 page 3 + M6/M7 (OQ3 resolved): the page title is
        # a vocab key of its own ("Relays & sync"); the Relays GROUP inside
        # the page keeps relays_page_title ("Relays"). Split because group
        # titles render through Pango markup (AdwPreferencesGroup's title
        # label is use-markup) while page titles render as plain text (the
        # AdwViewSwitcher button label + AdwWindowTitle) — a single shared
        # string cannot be both "Relays & sync" (plain-safe) and markup-safe.
        self.relays_page = Adw.PreferencesPage(
            title=vocab.text("relays_sync_page_title"),
            icon_name="network-server-symbolic",
        )
        self.media_page = Adw.PreferencesPage(
            title="Media", icon_name="image-x-generic-symbolic"
        )
        # settings-ux-v1 §3 page 5 (Display): absorbs Media's Feed display
        # group + the dissolved Advanced group's row from Network. Icon:
        # display-keyboard-symbolic does not resolve under the shipped
        # adwaita-icon-theme (verified absent from the Adwaita icon tree),
        # so the spec's documented fallback is used.
        self.display_page = Adw.PreferencesPage(
            title="Display", icon_name="preferences-desktop-display-symbolic"
        )
        self.wallet_page = Adw.PreferencesPage(
            title="Wallet", icon_name="preferences-other-symbolic"
        )
        # settings-ux-v1 §3 page 7: title change only — Proxy + Tor & Privacy
        # groups stay (Network slimmed to them in C1/C2).
        self.network_page = Adw.PreferencesPage(
            title="Network & privacy", icon_name="network-vpn-symbolic"
        )
        # settings-ux-v1 §3 page 8 (About, R3): zero functional rows (AC3) —
        # the About group moves here from Account + License/Project links.
        self.about_page = Adw.PreferencesPage(
            title="About", icon_name="help-about-symbolic"
        )
        self.add(self.account_page)
        # SETUX-C1 (settings-ux-v1 §3): the content-filters hub (#260) is
        # page 2 — the builder self.add()s it here, between Account and
        # Relays, and "filters" is now a PAGE_IDS entry so last-used-page
        # persistence resolves it.
        self._build_content_filters_page()
        self.add(self.relays_page)
        self.add(self.media_page)
        self.add(self.display_page)
        self.add(self.wallet_page)
        self.add(self.network_page)
        self.add(self.about_page)

        self._build_account_group()
        self._build_welcome_group()
        self._build_about_group()
        self._build_relay_page()
        # settings-ux-v1 §4 R2: 'Import from Profile' moved from Account to
        # the Relays & sync page (Sync group, below the Relays group).
        self._build_relay_sync_group()
        self._build_upload_group(self.media_page)
        # settings-ux-v1 §3 page 5: the Feed display group moved Media ->
        # Display; it also absorbs the Feed ranking row (off Content
        # filters) and the Show technical names row (off the dissolved
        # Advanced group) — see _build_display_ranking_row/_build_display_vocab_row.
        self._build_feed_display_group(self.display_page)
        self._build_wallet_group(self.wallet_page)
        self._build_proxy_group(self.network_page)
        self._build_tor_group(self.network_page)
        # VID-COOKIES: yt-dlp cookies-file row for YouTube's bot-check wall.
        self._build_youtube_group(self.network_page)
        # SETUX-C1 (settings-ux-v1 §4 R1): the five content-filter groups
        # move to the Content filters page — layout-only move, every builder
        # takes its page as a parameter so all callbacks/store wiring is
        # preserved. Group order follows the spec: Muted users, Global feed
        # filters, Trust Shield, Community Shield, Friend lists. Proxy +
        # Tor & Privacy stay on Network (C2 slims it to just those two).
        self._build_muting_group(self.filters_page)
        self._build_feed_filter_group(self.filters_page)  # GNOSTR-CWFILTER
        self._build_trust_group(self.filters_page)
        self._build_shield_group(self.filters_page)
        self._build_friend_bridge_group(self.filters_page)
        self.refresh()
        self.client.connect("relay-list-updated", self.refresh)
        self.client.connect("relay-log-updated", self.on_relay_log_line)
        self.client.connect("status-changed", self._update_details)
        self.client.connect("publish-result", self._on_publish_result)
        # relay-roles-v2 §5: refusal badges refresh live as refusals arrive.
        self.client.connect("relay-refusal", self._on_relay_refusal)
        # tor-v1 §A.2.4: inert-row subtitles must follow the probe result.
        self.client.connect("tor-state-changed", self.refresh)
        # RELAYCFG-R5: the conflict set changed (or cleared) — refresh the
        # persistent section + status line. main.py keeps its toast on the
        # same signal; the two handlers are independent.
        self.client.connect("relay-sync-conflicts", self._on_sync_conflicts)

        # AC6: reopen on the last-used page; persist every page switch.
        # Object-based API (set_visible_page / notify::visible-page): it has
        # existed since Adw 1.0, while visible-page-name is newer than the
        # phone runtime and visible-page-id does not exist at all in the
        # GNOME 50 flatpak runtime — verified against both typelibs.
        last = getattr(self.client, "settings_page", None)
        if last in self.PAGE_IDS:
            self.set_visible_page(self._page_by_id(last))
        self.connect("notify::visible-page", self._on_page_changed)

    def _page_by_id(self, page_id):
        return getattr(self, page_id + "_page")

    def _page_id(self, page):
        for page_id in self.PAGE_IDS:
            if getattr(self, page_id + "_page") is page:
                return page_id
        return None

    def _on_page_changed(self, *_a):
        page_id = self._page_id(self.get_visible_page())
        if page_id in self.PAGE_IDS:
            try:
                self.client.set_settings_page(page_id)
            except Exception:
                pass

    # -- Account page (Sync + key backup moved from the sidebar) ------------

    def _build_account_group(self):
        # settings-ux-v1 §4 R2: the Sync group ('Import from Profile') moved
        # to the Relays & sync page — see _build_relay_sync_group. Account
        # keeps Key Backup + Welcome + About (About itself moved to the
        # About page in C2).
        gk = Adw.PreferencesGroup(
            title="Key Backup",
            description="Encrypted backup of your signing key (NIP-49).",
        )
        self.account_page.add(gk)
        self.key_health_row = Adw.ActionRow(title="Key backup")
        bb = Gtk.Button(
            label="Back Up Key",
            css_classes=["suggested-action"],
            valign=Gtk.Align.CENTER,
        )
        bb.connect("clicked", self.on_backup_key_clicked)
        self.key_health_row.add_suffix(bb)
        gk.add(self.key_health_row)
        # BACKUP-DISMISS: opt-out for users who already keep an encrypted
        # backup elsewhere. Per-account (config.json accounts bucket);
        # silences the banner nag only — the Back Up Key action above stays.
        self.ignore_backup_row = Adw.SwitchRow(
            title="Ignore backup warning",
            subtitle="I keep my key backed up elsewhere — don't warn on this device",
        )
        self.ignore_backup_row.set_active(
            bool(getattr(self.client, "ignore_backup_warning", False))
        )
        # notify:: emits (object, GParamSpec) — a 1-arg handler silently
        # never runs (FLX1 lesson).
        self.ignore_backup_row.connect("notify::active", self._on_ignore_backup_toggled)
        gk.add(self.ignore_backup_row)
        self._refresh_key_health()

    def _on_ignore_backup_toggled(self, row, _pspec):
        """Persist the per-account opt-out and re-evaluate the banner now
        (the Settings window floats over the main window's banner)."""
        self.client.set_ignore_backup_warning(row.get_active())
        refresh = getattr(self.parent_window, "_refresh_key_banner", None)
        if callable(refresh):
            refresh()

    def _build_about_group(self):
        """Release-pipeline-v1 §2.3 + settings-ux-v1 §3 page 8 (R3): the
        About surface. The row shows the version inline and opens the native
        Adw.AboutDialog (libadwaita 1.5+; Platform//51 ships 1.10). SETUX-C2:
        the group moved from Account to the dedicated About page and grew
        the License + Project links rows — zero functional rows (AC3):
        read-only launches only, no toggles or stores."""
        g = Adw.PreferencesGroup(title="About")
        self.about_page.add(g)
        row = Adw.ActionRow(title="About gnostr", subtitle=app_version())
        row.set_activatable(True)
        row.connect("activated", self.on_about_clicked)
        row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        g.add(row)
        # settings-ux-v1 §3 page 8: License row (read-only launch — the
        # AboutDialog carries the license section; no second license file
        # surface to maintain).
        lic = Adw.ActionRow(
            title="License",
            subtitle="MIT — see the About dialog's license section",
        )
        lic.set_activatable(True)
        lic.connect("activated", self.on_about_clicked)
        lic.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        g.add(lic)
        # settings-ux-v1 §3 page 8: Project links row (read-only launch via
        # the existing Gtk.UriLauncher idiom — same pattern as the tor guide
        # row; never mutates state, so AC3 stays satisfied).
        links = Adw.ActionRow(
            title="Project links",
            subtitle="Source repository and issue tracker",
        )
        links.set_activatable(True)
        links.connect("activated", self._on_project_links_clicked)
        links.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        g.add(links)

    def _on_project_links_clicked(self, *_a):
        # Read-only launch (settings-ux-v1 R3): open the source repo. The
        # portal-backed UriLauncher keeps working inside the flatpak sandbox;
        # a failure here must never crash the settings window.
        try:
            Gtk.UriLauncher(uri="https://github.com/velocity303/gnostr").launch(
                self, None, None
            )
        except Exception:
            pass

    def on_about_clicked(self, *_a):
        # Adw.LicenseType is absent on older libadwaita runtimes (live crash
        # 2026-12-30, blade17: AttributeError killed the About button).
        # Omit the property there — the dialog still opens.
        kwargs = {}
        lic = getattr(Adw, "LicenseType", None)
        if lic is not None:
            kwargs["license_type"] = lic.MIT
        dialog = Adw.AboutDialog(
            application_icon="tech.livingonlinux.gnostr",
            application_name="gnostr",
            version=app_version(),
            developer_name="LivingOnLinux",
            website="https://github.com/velocity303/gnostr",
            issue_url="https://github.com/velocity303/gnostr/issues",
            **kwargs,
        )
        dialog.present(self)

    def _refresh_key_health(self):
        """Same copy as the sidebar label had (P3 #16); the sidebar trim
        (RELSET-4) moves this surface here."""
        from . import key_health

        ts = key_health.last_backup_verified()
        if ts is None:
            self.key_health_row.set_subtitle(
                "No backup verified yet — back up your key now."
            )
        else:
            self.key_health_row.set_subtitle(
                "Backup verified: %s. Re-verify if unsure."
                % key_health.format_last_backup(ts)
            )

    def on_backup_key_clicked(self, _b):
        parent = self.get_transient_for()
        if parent is not None and hasattr(parent, "on_export_key_clicked"):
            parent.on_export_key_clicked()
        self._refresh_key_health()

    # -- Welcome group (spec nipw-welcome-wizard-v1 §3.2 H5) ------------------

    def _build_welcome_group(self):
        """Manual re-run + reveal re-view. The wizard is allowed here
        regardless of welcome-stage (explicit user request); closing it
        still persists stage=2 (the wizard owns that bookkeeping)."""
        from .ui.welcome import WELCOME_STRINGS

        g = Adw.PreferencesGroup(title="Welcome")
        self.account_page.add(g)
        r1 = Adw.ActionRow(title=WELCOME_STRINGS["settings_rerun"])
        # AdwPreferencesRow:activatable defaults to FALSE — without this the
        # row never emits 'activated' and clicks/taps do nothing (FLX1:
        # "they both do not respond to my touches").
        r1.set_activatable(True)
        r1.connect("activated", self._on_rerun_welcome)
        # libadwaita does not auto-add a chevron to activatable rows —
        # without a visible affordance these read as static labels
        # (FLX1 report: "buttons seem invisible").
        r1.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        g.add(r1)
        r2 = Adw.ActionRow(title=WELCOME_STRINGS["settings_reveal"])
        r2.set_activatable(True)
        r2.connect("activated", self._on_show_reveal)
        r2.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        g.add(r2)

    def _on_rerun_welcome(self, *_a):
        from .ui.welcome import WelcomeWizard

        wizard = WelcomeWizard(self.parent_window)
        # This settings window is modal (set_modal(True)) and grabs all
        # input on mobile — a window presented while it stays open cannot
        # receive touches (FLX1: wizard options only became selectable
        # after closing settings). Close settings first, then present.
        self.close()
        wizard.present()

    def _on_show_reveal(self, *_a):
        from .ui.welcome import RevealWindow

        reveal = RevealWindow(self.client, self.parent_window)
        self.close()  # modal settings grabs input — see _on_rerun_welcome
        reveal.present()

    # -- Relays & sync page (spec §B.2 + settings-ux-v1 §4 R2) --------------

    def _build_relay_sync_group(self):
        """settings-ux-v1 §4 R2: 'Import from Profile' moved from the Account
        page into a Sync group on the Relays & sync page, below the Relays
        group (sync and relays together, spec §7 AC5). Layout-only move —
        same row, same on_import wiring (spec §7.8)."""
        g1 = Adw.PreferencesGroup(title="Sync")
        self.relays_page.add(g1)
        r1 = Adw.ActionRow(title="Import from Profile")
        b1 = Gtk.Button(label="Import", css_classes=["suggested-action"])
        b1.connect("clicked", self.on_import)
        r1.add_suffix(b1)
        g1.add(r1)

    def _build_relay_page(self):
        # RELAY-GLOBAL-FIX: global relays render INLINE in the single relay
        # list with a 'Global' indicator (they used to move to a separate
        # section and vanish entirely — the row builder never fed it). The
        # never-disabled-on-switch guarantee lives in relay_entries (global
        # entries live outside the account buckets); the per-row Global
        # switch is the surface for that flag.
        self.relay_group = Adw.PreferencesGroup(title=vocab.text("relays_page_title"))
        vocab.attach(self.relay_group, "relays_page_title")
        self.relays_page.add(self.relay_group)
        # RELAYCFG-R5 (spec §4): persistent conflict section. Hidden until a
        # reconcile leaves conflicts open; one row per conflicted url with
        # Keep mine / Accept relay. Manual overrides only — the reconciler
        # never guesses, so nothing here resolves on its own.
        self.conflict_group = Adw.PreferencesGroup(
            title=vocab.text("relay_conflict_section_title")
        )
        vocab.attach(self.conflict_group, "relay_conflict_section_title")
        self.conflict_group.set_visible(False)
        self._conflict_rows = {}
        self.relays_page.add(self.conflict_group)
        # "Add New Relay" is kept as a member and re-appended after every
        # rebuild so it always stays at the bottom (AdwPreferencesGroup has
        # no positional insert).
        r2 = Adw.ActionRow(title=vocab.text("add_relay_row"))
        vocab.attach(r2, "add_relay_row")
        self.add_relay_row = r2
        self.entry = Gtk.Entry(placeholder_text="wss://...")
        b2 = Gtk.Button(icon_name="list-add-symbolic")
        b2.connect("clicked", self.on_add)
        r2.add_suffix(self.entry)
        r2.add_suffix(b2)
        self.relay_group.add(r2)

        # RELAY-ROLES: opt-in search-relay seeds. NEVER added automatically
        # — each row appears only while that relay is not yet an entry, and
        # the + appends it with the search role ALONE (a search-only entry
        # is never advertised in kind-10002, so the user's outbox stays
        # clean; NIP-65 §outbox).
        self.search_seed_group = Adw.PreferencesGroup(
            title="Suggested search relays",
            description="Full-text search (NIP-50). Added only when you tap +.",
        )
        self.relays_page.add(self.search_seed_group)
        self._refresh_seed_rows()

        # Relay Activity (tux Q2): collapsed by default, own horizontal
        # scroll region so a long monospace line can never force the page
        # itself sideways at 360px, ~200-line cap (client.relay_log is
        # already maxlen=200; the local deque mirrors it).
        g3 = Adw.PreferencesGroup()
        self.relays_page.add(g3)
        self.activity_expander = Adw.ExpanderRow(
            title=vocab.text("relay_activity_title")
        )
        vocab.attach(self.activity_expander, "relay_activity_title")
        # collapsed by default; the enable-switch stays hidden (Adw default:
        # show-enable-expansion is off, and it doesn't exist on the Librem 5
        # runtime's older Adw — do not reach for it).
        # WORD_CHAR wrap + max_width_chars=1 (house rule for every monospace
        # blob label — see test_export_key_dialog): a long relay line must
        # wrap inside the page instead of forcing its natural width sideways.
        # The ScrolledWindow keeps an AUTOMATIC hpolicy per tux Q2, but the
        # wrap means the page itself never scrolls horizontally.
        self.relay_log_label = Gtk.Label(
            label=vocab.text("no_relay_activity"),
            css_classes=["monospace", "dim-label"],
            xalign=0,
            halign=Gtk.Align.START,
            wrap=True,
            wrap_mode=Pango.WrapMode.WORD_CHAR,
            max_width_chars=1,
            hexpand=True,
            selectable=True,
        )
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        sw.set_propagate_natural_height(True)
        sw.set_max_content_height(240)
        sw.set_child(self.relay_log_label)
        self.activity_expander.add_row(sw)
        g3.add(self.activity_expander)
        for line in list(getattr(self.client, "relay_log", []) or [])[-200:]:
            self._log_lines.appendleft(line)
        self._render_log()

        # GNOSTR-OUTBOX: NIP-65 outbox read mode. OFF (the default) keeps
        # flat mode byte-for-byte; ON resolves each author's write relays
        # from their kind-10002 and targets reads there, with the general
        # read set as the timeout fallback. Experimental until proven on
        # real hardware — hence the explicit opt-in.
        from . import outbox as outbox_mod

        self.outbox_group = Adw.PreferencesGroup(
            title="Outbox mode (experimental)",
            description=(
                "Read each author from their own write relays (NIP-65) "
                "instead of every relay. Falls back to your relays when an "
                "author has no relay list."
            ),
        )
        self.outbox_row = Adw.SwitchRow(title="Outbox mode")
        self.outbox_row.set_active(bool(outbox_mod.outbox_get("outbox-mode")))
        # AdwSwitchRow state signal is notify::active (house rule).
        self.outbox_row.connect("notify::active", self._on_outbox_toggled)
        self.outbox_group.add(self.outbox_row)
        self.relays_page.add(self.outbox_group)

    def _on_outbox_toggled(self, switch, _pspec):
        from . import outbox as outbox_mod

        outbox_mod.outbox_set("outbox-mode", switch.get_active())

    def on_relay_log_line(self, _client, line):
        self._log_lines.appendleft(str(line))
        self._render_log()

    def _render_log(self):
        self.relay_log_label.set_text(
            "\n".join(self._log_lines) or vocab.text("no_relay_activity")
        )

    @staticmethod
    def _role_summary(roles):
        """Glanceable role text for the row subtitle (tux Q1):
        'Read · Write', 'Read only', 'Write · DM'."""
        labels = {
            "read": "Read",
            "write": "Write",
            "dm": "DM",
            "search": "Search",
            "sync": "Sync",
        }
        names = [labels[r] for r in (roles or []) if r in labels]
        if not names:
            return "No roles"
        if names == ["Read"]:
            return "Read only"
        return " · ".join(names)

    def refresh(self, *a):
        from gnostr import proxy_settings as ps
        from gnostr.util.tor_state import TorState

        # Rebuild preserves open expanders: a role toggle re-emits
        # relay-list-updated and must not snap the expander shut mid-edit.
        open_urls = {
            u
            for u, w in self.relay_rows.items()
            if getattr(w["row"], "get_expanded", lambda: False)()
        }
        for w in self.relay_rows.values():
            self.relay_group.remove(w["row"])
        self.relay_rows.clear()
        # lift the Add row out; it goes back last
        self.relay_group.remove(self.add_relay_row)
        # RELAY-GLOBAL-FIX: render the EFFECTIVE set (account ∪ global) in
        # one list — a global relay stays visible and manageable with a
        # 'Global' indicator instead of disappearing from the account list.
        eff = getattr(self.client, "effective_relay_entries", None)
        if callable(eff):
            entries = eff()
        else:
            entries = getattr(self.client, "relay_entries", None) or []
        proxy_enabled = ps.proxy_get("proxy-enabled")
        tor_reachable = getattr(self.client, "tor_state", None) == TorState.REACHABLE
        items = entries or [
            {"url": u, "roles": [], "enabled": True}
            for u in sorted(list(self.client.relay_urls))
        ]
        for idx, entry in enumerate(items):
            url = entry["url"]
            row = self._build_relay_row(url, entry, proxy_enabled, tor_reachable)
            # R4: the rendered list IS the unified order — the first row has
            # nothing above to move into and the last nothing below.
            w = self.relay_rows.get(url)
            if w:
                w["up"].set_sensitive(idx > 0)
                w["down"].set_sensitive(idx < len(items) - 1)
            if url in open_urls:
                row.set_expanded(True)
            self.relay_group.add(row)
        self.relay_group.add(self.add_relay_row)
        self._refresh_seed_rows()
        self._refresh_sync_status()

    def _refresh_sync_status(self):
        """RELAYCFG-R5 (spec §4): sync-status line under the page title +
        the persistent conflict rows. Called from every refresh path so the
        line and the section can never drift from client state."""
        # The group description renders directly under the page title.
        try:
            text = relay_sync_status_text(self.client)
        except Exception:
            text = None
        self.relay_group.set_description(text or "")
        if not hasattr(self, "_conflict_rows"):
            self._conflict_rows = {}
        for w in self._conflict_rows.values():
            self.conflict_group.remove(w)
        self._conflict_rows = {}
        conflicts = getattr(self.client, "relay_sync_conflicts", None) or []
        for c in conflicts:
            row = build_relay_conflict_row(
                c, self._on_conflict_keep, self._on_conflict_accept
            )
            self.conflict_group.add(row)
            self._conflict_rows[c.get("url", "")] = row
        self.conflict_group.set_visible(bool(conflicts))

    def _on_sync_conflicts(self, *_a):
        # Signal payload stays the (str,) toast summary (main.py); the section
        # reads the structured set off the client.
        self.refresh()

    def _on_conflict_keep(self, url):
        self.client.resolve_relay_conflict(url, "mine")

    def _on_conflict_accept(self, url):
        self.client.resolve_relay_conflict(url, "relay")

    def _refresh_seed_rows(self):
        """RELAY-ROLES: keep the opt-in search-relay seeds in sync with the
        entries — a seed disappears the moment its relay is added."""
        from . import relay_entries as re_

        g = getattr(self, "search_seed_group", None)
        if g is None:
            return
        if not hasattr(self, "_seed_rows"):
            self._seed_rows = {}
        # RELAY-GLOBAL-FIX: check the EFFECTIVE set so a global seed relay
        # doesn't offer a duplicate + row.
        eff = getattr(self.client, "effective_relay_entries", None)
        entries = (
            eff()
            if callable(eff)
            else (getattr(self.client, "relay_entries", None) or [])
        )
        existing = {e["url"] for e in entries}
        for url in list(self._seed_rows):
            if url in existing:
                g.remove(self._seed_rows.pop(url))
        for url in re_.DEFAULT_SEARCH_RELAYS:
            if url in existing or url in self._seed_rows:
                continue
            row = Adw.ActionRow(title=url, subtitle="Full-text search (NIP-50)")
            btn = Gtk.Button(icon_name="list-add-symbolic")
            btn.set_valign(Gtk.Align.CENTER)
            btn.connect("clicked", self._on_add_search_seed, url)
            row.add_suffix(btn)
            row.set_activatable(False)
            g.add(row)
            self._seed_rows[url] = row

    def _on_add_search_seed(self, _btn, url):
        if self.client.add_relay_entry(url, roles=["search"]):
            self._refresh_seed_rows()

    def _build_relay_row(self, url, entry, proxy_enabled, tor_reachable):
        from gnostr.util.tor_state import host_is_onion

        row = Adw.ExpanderRow(title=url)
        subtitle = self._role_summary(entry.get("roles"))
        if not entry.get("enabled", True):
            subtitle = "Parked — " + subtitle.lower()
        row.set_subtitle(subtitle)

        widgets = {"switches": {}, "details": {}}

        # Park/unpark switch (spec §A enabled flag; the only UI for it).
        en = Adw.SwitchRow(title="Enabled", subtitle=vocab.text("relay_off_desc"))
        en.set_active(bool(entry.get("enabled", True)))
        # AdwSwitchRow has no "toggled" (that's GtkSwitch); the house signal
        # for its state is notify::active.
        en.connect("notify::active", self._on_enabled_toggled, url)
        row.add_row(en)
        widgets["switches"]["enabled"] = en

        # multi-account-switching-v1 §E: 'Global' moves the entry to the
        # device-level list shared by every account (rendered in the Global
        # relays section above). The never-silently-disabled guarantee lives
        # in relay_entries (global entries sit outside the account buckets);
        # this row is the surface for that flag.
        gl = Adw.SwitchRow(
            title="Global", subtitle="Shared by every account on this device"
        )
        gl.set_active(bool(entry.get("global")))
        gl.connect("notify::active", self._on_global_toggled, url)
        row.add_row(gl)
        widgets["switches"]["global"] = gl

        # Visible role switches (spec relay-roles-v2 §4.1): read / write / dm.
        # Full-width rows, real labels, >=48px targets — no cryptic R/W/DM
        # chips, no tooltips. Plain-language labels per §4.2.
        for role, title in (
            ("read", "Read"),
            ("write", "Write"),
            ("dm", "Direct messages"),
        ):
            sw = Adw.SwitchRow(title=title)
            sw.set_active(role in (entry.get("roles") or []))
            sw.connect("notify::active", self._on_role_toggled, url)
            row.add_row(sw)
            widgets["switches"][role] = sw

        # Advanced disclosure (spec §4.2): the search + sync switches and the
        # NIP-11 facts sit behind a per-row expander so the common row stays
        # glanceable. 'sync' is the backup set for the user's own lists (kinds
        # 3/10002/10050/10000/30078); 'search' opts the relay into NIP-50.
        advanced = Adw.ExpanderRow(title="Advanced")
        row.add_row(advanced)
        for role, title, sub in (
            ("search", "Search", "Use for full-text search (NIP-50)"),
            ("sync", "Back up my lists here", "Contacts, relay and mute lists"),
        ):
            sw = Adw.SwitchRow(title=title)
            sw.set_subtitle(sub)
            sw.set_active(role in (entry.get("roles") or []))
            sw.connect("notify::active", self._on_role_toggled, url)
            advanced.add_row(sw)
            widgets["switches"][role] = sw

        # Details (inside Advanced): connection state / last error / last
        # publish + the NIP-11 facts (spec §4.2: fees, limits, supported NIPs).
        for key, title in (
            ("conn", "Connection"),
            ("err", "Last error"),
            ("pub", "Last publish"),
            ("nip50", "NIP-50 search"),
            ("nip11", "NIP-11 facts"),
        ):
            d = Adw.ActionRow(title=title)
            d.set_sensitive(False)
            advanced.add_row(d)
            widgets["details"][key] = d
        self.relay_rows[url] = {**widgets, "row": row}

        # tor-v1 §A.2.4: an inert onion relay says why it is idle.
        if host_is_onion(url) and not (proxy_enabled and tor_reachable):
            widgets["details"]["conn"].set_subtitle(
                "Inactive — Tor not connected"
                if proxy_enabled
                else "Inactive — enable Tor proxy in Settings"
            )
        else:
            self._fill_details(url)

        # Suffixes: up / down / remove only (tux change 1), >=44px targets.
        # RELAY-GLOBAL-FIX: global entries carry a clear inline 'Global'
        # pill (leftmost suffix) — same row, same affordances as any other.
        if entry.get("global"):
            pill = Gtk.Label(label="Global")
            pill.add_css_class("caption")
            pill.add_css_class("accent-bg")
            pill.add_css_class("pills")
            row.add_suffix(pill)
        up = Gtk.Button(icon_name="pan-up-symbolic", valign=Gtk.Align.CENTER)
        up.set_size_request(44, 44)
        up.connect("clicked", lambda b, u=url: self.client.move_relay_entry(u, -1))
        row.add_suffix(up)
        down = Gtk.Button(icon_name="pan-down-symbolic", valign=Gtk.Align.CENTER)
        down.set_size_request(44, 44)
        down.connect("clicked", lambda b, u=url: self.client.move_relay_entry(u, 1))
        row.add_suffix(down)
        # R4: refresh() insensitivities up on the first row / down on the
        # last; the buttons are kept on every row so positions stay aligned.
        self.relay_rows[url]["up"] = up
        self.relay_rows[url]["down"] = down
        rm = Gtk.Button(
            icon_name="user-trash-symbolic",
            css_classes=["destructor"],
            valign=Gtk.Align.CENTER,
        )
        rm.set_size_request(44, 44)
        rm.connect("clicked", lambda b, u=url: self.client.remove_relay_entry(u))
        row.add_suffix(rm)

        # relay-roles-v2 §5: refusal badges (Blocked / Sign-in needed /
        # Payment / PoW needed) — observed refusals merged with cached
        # NIP-11 flags; cache-only, never a network call on row build.
        badge_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        badge_box.set_valign(Gtk.Align.CENTER)
        row.add_suffix(badge_box)
        self._set_row_badges(url, badge_box)
        self.relay_rows[url]["badges"] = badge_box
        return row

    def _set_row_badges(self, url, badge_box):
        """Re-render one relay row's §5 refusal badges. Labels come from
        relay_quiet.badges() (plain language, fixed order); the box stays
        empty when the relay has nothing to report."""
        child = badge_box.get_first_child()
        while child is not None:
            badge_box.remove(child)
            child = badge_box.get_first_child()
        try:
            from . import relay_quiet

            badges = relay_quiet.badges(url)
        except Exception:
            badges = []
        for text in badges:
            tag = Gtk.Label(label=text)
            tag.add_css_class("caption")
            tag.add_css_class("warning")
            badge_box.append(tag)

    def _on_relay_refusal(self, _client, url, bucket, badge):
        """§5: a publish refusal was absorbed into badge state — re-render
        that row's badges. (The toast side is the failure card / main
        window's job; rows only carry the badge.)"""
        url = (url or "").rstrip("/")
        widgets = self.relay_rows.get(url)
        if widgets and widgets.get("badges") is not None:
            self._set_row_badges(url, widgets["badges"])

    def _on_role_toggled(self, _switch, _pspec, url):
        w = self.relay_rows.get(url)
        if w is None:
            return
        roles = [
            r
            for r in ("read", "write", "dm", "search", "sync")
            if w["switches"][r].get_active()
        ]
        self.client.set_relay_roles(url, roles)

    def _on_enabled_toggled(self, switch, _pspec, url):
        self.client.set_relay_enabled(url, switch.get_active())

    def _on_global_toggled(self, switch, _pspec, url):
        # RELAY-GLOBAL-FIX: flip the device-level flag. The client moves the
        # entry between the global list and the account bucket; the row
        # stays in the list either way (rendered from the effective set),
        # and the published 10002 keeps the relay either way.
        self.client.set_relay_global(url, switch.get_active())

    def _on_publish_result(self, *_a):
        self._update_details()

    def _update_details(self, *_a):
        for url in list(self.relay_rows):
            self._fill_details(url)

    def _fill_details(self, url):
        w = self.relay_rows.get(url)
        if w is None:
            return
        status = getattr(self.client, "relay_status", {}).get(url)
        err = getattr(self.client, "relay_last_error", {}).get(url)
        pub = getattr(self.client, "relay_last_publish", {}).get(url)
        w["details"]["conn"].set_subtitle(
            status.details if status is not None else "Unknown"
        )
        w["details"]["err"].set_subtitle(err or "None")
        w["details"]["pub"].set_subtitle(pub or "None")
        self._fill_nip50(url)
        self._fill_nip11_facts(url)

    def _fill_nip50(self, url):
        """RELAY-ROLES: a search-role relay should advertise NIP-50 in its
        NIP-11 doc (perf/nip11-cache work answers from the TTL cache; a cold
        cache triggers one background check). Non-search relays hide the
        row — it would only be noise there."""
        w = self.relay_rows.get(url)
        if w is None:
            return
        row = w["details"]["nip50"]
        from . import relay_entries as re_

        entry = re_.entry_for(getattr(self.client, "relay_entries", None) or [], url)
        if entry is None or "search" not in (entry.get("roles") or []):
            row.set_visible(False)
            return
        row.set_visible(True)
        from . import groups

        hit = groups.peek_nip11(url)  # (doc, ts) of a fresh SUCCESS entry
        if hit is None:
            row.set_subtitle("Checking…")
            self._check_nip11(url)
            return
        if groups.nip11_supports_nip50(hit[0]):
            row.set_subtitle("Advertised")
        else:
            row.set_subtitle("NOT advertised — searches may return nothing")

    def _fill_nip11_facts(self, url):
        """spec relay-roles-v2 §4.2: the Advanced disclosure shows the relay's
        NIP-11 facts (supported NIPs, fee posture, notable limits). A cold
        cache triggers one background fetch (shared with the NIP-50 check)."""
        w = self.relay_rows.get(url)
        if w is None:
            return
        row = w["details"].get("nip11")
        if row is None:
            return
        from . import groups

        hit = groups.peek_nip11(url)
        if hit is None:
            row.set_subtitle("Checking…")
            self._check_nip11(url)
            return
        row.set_subtitle(self._nip11_facts_text(hit[0]))

    @staticmethod
    def _nip11_facts_text(doc):
        """Compact one-line NIP-11 summary: supported NIPs, fee posture, and
        the limitation flags that change what a user can do on this relay."""
        if not isinstance(doc, dict):
            return "No NIP-11 document"
        parts = []
        nips = doc.get("supported_nips") or []
        if nips:
            shown = ", ".join(str(n) for n in sorted(nips)[:12])
            if len(nips) > 12:
                shown += ", …"
            parts.append(f"NIPs {shown}")
        fees = doc.get("fees") or {}
        parts.append("paid" if (fees.get("publication") or {}) else "free")
        lim = doc.get("limitation") or {}
        flags = []
        if lim.get("auth_required"):
            flags.append("auth")
        if lim.get("payment_required"):
            flags.append("payment")
        if lim.get("restricted_writes"):
            flags.append("restricted writes")
        if lim.get("limited"):
            flags.append("limited")
        if lim.get("creation"):
            flags.append("no new events")
        if flags:
            parts.append(" · ".join(flags))
        soft = doc.get("software") or doc.get("name")
        if soft:
            parts.append(str(soft))
        return " · ".join(parts) if parts else "Advertises nothing"

    def _check_nip11(self, url):
        """One background NIP-11 fetch per relay per window (the groups TTL
        cache dedupes across relays/windows; this set only stops re-entry
        loops from _fill_details). Refills both the NIP-50 row and the facts
        row, which read the same document."""
        if not hasattr(self, "_nip11_checked"):
            self._nip11_checked = set()
        if url in self._nip11_checked:
            return
        self._nip11_checked.add(url)
        import threading

        def worker():
            from . import groups

            try:
                groups.fetch_nip11(url)
            except Exception:
                pass
            GLib.idle_add(self._fill_nip50, url)
            GLib.idle_add(self._fill_nip11_facts, url)
            return False

        threading.Thread(target=worker, daemon=True).start()

    # -- Media Upload settings (rich editor scope) ---------------------------
    # The upload backend/server are GSettings-backed so users can move to
    # another server when capacity or funding changes. Defaults live in
    # uploader.py; every read falls back so a missing schema never crashes
    # the dialog.

    _BACKENDS = [
        ("blossom", "Blossom (recommended)"),
        ("nip96", "NIP-96 file server (nostrcheck.me)"),
        ("nostr.build", "nostr.build (legacy)"),
    ]

    def _build_upload_group(self, page):
        from . import uploader

        g = Adw.PreferencesGroup(
            title="Media Upload",
            description="Where attached images and videos are hosted.",
        )
        page.add(g)

        # Gtk.StringList, not Adw.StringList — the latter is libadwaita 1.6+
        # and absent from the phone runtime (verified on device).
        self.backend_row = Adw.ComboRow(
            title="Backend",
            model=Gtk.StringList(strings=[label for _, label in self._BACKENDS]),
        )
        cur_backend = uploader.settings_get("upload-backend", uploader.DEFAULT_BACKEND)
        names = [name for name, _ in self._BACKENDS]
        self.backend_row.set_selected(
            max(0, names.index(cur_backend) if cur_backend in names else 0)
        )
        g.add(self.backend_row)

        self.server_row = Adw.EntryRow(title="Server URL")
        self.server_row.set_text(self._server_for_backend(cur_backend))
        g.add(self.server_row)
        # The server URL is per-backend (blossom vs nip96): flipping the
        # combo swaps the row so the user always edits the ACTIVE one.
        self.backend_row.connect("notify::selected", self._on_backend_changed)

        self.maxmb_row = Adw.SpinRow.new_with_range(0, 200, 1)
        self.maxmb_row.set_title("Max file size (MB)")
        self.maxmb_row.set_value(
            float(uploader.settings_get("upload-max-mb", uploader.DEFAULT_MAX_MB))
        )
        g.add(self.maxmb_row)

        save = Adw.ActionRow(title="Save upload settings")
        btn = Gtk.Button(label="Save", css_classes=["suggested-action"])
        btn.connect("clicked", self.on_save_upload_settings)
        save.add_suffix(btn)
        g.add(save)

    # -- Feed display (FEED-TRUNC + settings-ux-v1 §3 page 5) ------------------
    # Moved Media -> Display in SETUX-C2. One row: how many characters a feed
    # card shows before collapsing behind 'Show more'. 0 = never collapse; the
    # shared helper clamps other values into the schema range (200-5000).
    # Thread view keeps its own fixed hero cap and is unaffected. The group
    # also absorbs the Feed ranking row (off Content filters) and the Show
    # technical names row (off the dissolved Advanced group) — layout-only
    # moves, every callback/store wiring preserved (spec §7.8).

    def _build_feed_display_group(self, page):
        g = Adw.PreferencesGroup(
            title="Feed display",
            description="Long posts in the feed collapse behind 'Show more'.",
        )
        page.add(g)
        self._feed_display_group = g

        row = Adw.SpinRow.new_with_range(0, 5000, 100)
        row.set_title("Collapse posts after (characters)")
        row.set_value(collapse_util.collapse_chars())
        g.add(row)

        save = Adw.ActionRow(title="Save this setting", activatable_widget=None)
        btn = Gtk.Button(label="Save")
        btn.set_valign(Gtk.Align.CENTER)

        def on_save(_b):
            ok = collapse_util.set_collapse_chars(int(row.get_value()))
            self.main_window.add_toast(
                Adw.Toast(
                    title=(
                        "Feed collapse saved"
                        if ok
                        else "Could not save (settings unavailable)"
                    )
                )
            )

        btn.connect("clicked", on_save)
        save.add_suffix(btn)
        g.add(save)

        # settings-ux-v1 §3: Display-page rows joining this group, in spec
        # order (Feed ranking, then Show technical names).
        self._build_display_ranking_row(g)
        self._build_display_vocab_row(g)

    def _build_display_ranking_row(self, g):
        """SETUX-C2 (settings-ux-v1 §4/F6): the Feed ranking row moved off
        the Content filters page's Global feed filters group onto the Display
        page's Feed display group — ranking is sort/display, not filtering.
        Layout-only move: algofeed-v1 §10 picker, engfeed-v1 'engage' row,
        shield kv 'feed-ranking', _feed_ranking_changed wiring all unchanged
        (spec §7.8)."""
        from . import shield_settings as cs

        self._RANKING_ROWS = [
            (
                "engage",
                "Trending",
                "Rises with replies, boosts, likes and zaps; fades over " "half a day.",
            ),
            (
                "pulse",
                "Community Pulse",
                "Rises with zaps from the community, doubled from people "
                "you follow; fades over half a day.",
            ),
            (
                "liked",
                "Most Liked",
                "Rises with reactions; fades over half a day.",
            ),
            (
                "circle",
                "Trusted Circle",
                "Authors your follows follow; you follow none of them.",
            ),
            (
                "filtered",
                "Global, filtered",
                "Chronological, minus bot-flagged and empty accounts.",
            ),
        ]
        row_rank = Adw.ComboRow(
            title="Feed ranking",
            model=Gtk.StringList(strings=[label for _, label, _ in self._RANKING_ROWS]),
        )
        cur_rank = cs.shield_get("feed-ranking")
        names = [name for name, _, _ in self._RANKING_ROWS]
        idx = names.index(cur_rank) if cur_rank in names else 0
        row_rank.set_selected(idx)
        row_rank.set_subtitle(self._RANKING_ROWS[idx][2])
        # notify:: emits (object, GParamSpec) — handler must take both args
        # or the write never runs (FLX1 trust-switch lesson).
        row_rank.connect(
            "notify::selected-item",
            lambda r, _ps: self._feed_ranking_changed(
                min(r.get_selected(), len(self._RANKING_ROWS) - 1)
            ),
        )
        self._ranking_row = row_rank
        g.add(row_rank)

    def _build_display_vocab_row(self, g):
        """SETUX-C2 (settings-ux-v1 §4/F7): the 'Show technical names'
        vocabulary switch moved off Network's Advanced group (dissolved —
        this was its only row) onto the Display page's Feed display group.
        Layout-only move: same shield kv, same _on_vocab_toggled wiring
        (spec §7.8)."""
        self.vocab_switch_row = Adw.SwitchRow(
            title=vocab.text("show_technical_names_row"),
        )
        vocab.attach(self.vocab_switch_row, "show_technical_names_row")
        self.vocab_switch_row.set_active(vocab.show_technical_names())
        self.vocab_switch_row.connect("notify::active", self._on_vocab_toggled)
        g.add(self.vocab_switch_row)

    # -- Wallet page (spec zaps-payments-v1 §3.2) -----------------------------
    # NWC connection URI lives in libsecret (NWCUriManager), never GSettings:
    # it is a spending credential. GSettings holds only the label + budget.
    # Connection test runs off the main thread (executor pattern) and reports
    # via toast — the dialog must never block on the NWC relay.

    def _build_wallet_group(self, page):
        from gnostr.wallet import budget as wallet_budget

        g = Adw.PreferencesGroup(
            title="Wallet (NWC)",
            description="Nostr Wallet Connect URI from your wallet service "
            "(Alby Hub, coinos, ...). Stored in the system keyring.",
        )
        page.add(g)

        # Adw.PasswordEntryRow (not EntryRow): the URI is a spending
        # credential — masked by default with an eye toggle. EntryRow has no
        # set_visibility() at all; the previous line crashed the settings
        # window on open (FuriPhone crash report, 2026-11-08).
        self.nwc_uri_row = Adw.PasswordEntryRow(title="NWC connection URI")
        # The URI is a spending credential in libsecret; the lookup is a
        # synchronous D-Bus call and MUST NOT run here — it froze the whole
        # app when Settings opened on a slow keyring (FuriPhone 2026-11-08).
        # Prefill asynchronously; a URI the user typed first is never
        # overwritten.

        def _prefill(uri):
            if uri and not self.nwc_uri_row.get_text():
                self.nwc_uri_row.set_text(uri)

        from gnostr.key_manager import NWCUriManager, run_off_main

        run_off_main(NWCUriManager.load_uri, _prefill)
        g.add(self.nwc_uri_row)

        self.nwc_label_row = Adw.EntryRow(title="Connection label")
        self.nwc_label_row.set_text(wallet_budget.wallet_get("nwc-connection-label"))
        g.add(self.nwc_label_row)

        self.zap_budget_row = Adw.SpinRow.new_with_range(1000, 10_000_000, 1000)
        self.zap_budget_row.set_title(vocab.text("zap_budget_row"))
        vocab.attach(self.zap_budget_row, "zap_budget_row")
        self.zap_budget_row.set_value(float(wallet_budget.monthly_budget_sats()))
        g.add(self.zap_budget_row)

        # Connection state dot + monthly spend from the zap ledger (spec §3.2).
        self._wallet_state = "unknown"  # unknown | ok | error
        self.wallet_status_row = Adw.ActionRow(title="Connection")
        self._wallet_status_dot = Gtk.Label(label="●")
        self._wallet_status_dot.set_css_classes(["dim-label"])
        self.wallet_status_row.add_prefix(self._wallet_status_dot)
        self.wallet_spend_label = Gtk.Label()
        self.wallet_spend_label.set_css_classes(["dim-label"])
        self.wallet_status_row.add_suffix(self.wallet_spend_label)
        # GNOSTR-NWC-RECONNECT: when a live zap backend exists (MainWindow
        # caches it after the first zap), the dot must track the REAL socket
        # — cleared the moment the relay drops it — not a one-shot Test
        # latch that keeps lying green for hours after a stale close.
        self._wallet_live_backend = getattr(self.parent_window, "_zap_backend", None)
        if self._wallet_live_backend is not None:
            if self._wallet_live_backend.is_connected:
                self._wallet_state = "ok"

            def _on_wallet_status(connected):
                # fires on the NWC websocket thread — hop to main for GTK
                self._wallet_state = "ok" if connected else "error"
                GLib.idle_add(self._refresh_wallet_status_idle)

            self._wallet_live_backend.add_status_listener(_on_wallet_status)
            self.connect(
                "close-request",
                lambda *_: (
                    self._wallet_live_backend.remove_status_listener(_on_wallet_status),
                    False,
                )[1],
            )
        self._refresh_wallet_status()
        g.add(self.wallet_status_row)

        # Received section (Zaps-B, spec §1.4 deliverable 4): recent
        # verified incoming zaps to self, newest first, from the zaps
        # table. Unverified receipts never reach the table, so this list
        # can never show a 'maybe zap'.
        self.zap_received_group = Adw.PreferencesGroup(
            title="Received",
            description=vocab.text("zaps_received_desc"),
        )
        page.add(self.zap_received_group)
        self._refresh_zap_received()

        save = Adw.ActionRow(title="Save wallet settings")
        box = Gtk.Box(spacing=6)
        # LN-WALLET §2.3: Remove forgets the stored NWC URI (confirm-gated).
        remove_btn = Gtk.Button(label="Remove")
        remove_btn.connect("clicked", self._on_remove_nwc_clicked)
        test_btn = Gtk.Button(label="Test")
        test_btn.connect("clicked", self.on_test_nwc)
        save_btn = Gtk.Button(label="Save", css_classes=["suggested-action"])
        save_btn.connect("clicked", self.on_save_wallet_settings)
        box.append(remove_btn)
        box.append(test_btn)
        box.append(save_btn)
        save.add_suffix(box)
        g.add(save)

    def _refresh_wallet_status(self):
        """State dot + this month's spend from the zap ledger (spec §3.2)."""
        from gnostr.wallet import budget as wallet_budget

        colors = {"ok": "#2ec27e", "error": "#e01b24", "unknown": "#9a9996"}
        markup = (
            f'<span foreground="{colors.get(self._wallet_state, "#9a9996")}">'
            "●</span>"
        )
        self._wallet_status_dot.set_markup(markup)
        spent = 0
        try:
            spent = wallet_budget.month_spent_sats(self.client.db)
        except Exception:
            pass
        self.wallet_spend_label.set_text(f"Spent this month: {spent:,} sats")

    def _refresh_wallet_status_idle(self):
        # GNOSTR-NWC-RECONNECT: runs via GLib.idle_add from the NWC websocket
        # thread; the window may already be gone by the time it fires.
        try:
            self._refresh_wallet_status()
        except Exception:
            pass
        return False

    def _refresh_zap_received(self):
        """Rebuild the Received rows from the zaps table (own pubkey)."""
        from gnostr.zaps.ui import recipient_display_name

        group = self.zap_received_group
        # AdwPreferencesGroup.get_first_child() returns the group's INTERNAL
        # GtkBox, not the added rows — removing it spams
        # "tried to remove non-child GtkBox" CRITICALs and clears nothing.
        # Track the rows we added and remove exactly those.
        for row in getattr(self, "_zap_received_rows", []):
            group.remove(row)
        self._zap_received_rows = []
        my_pk = getattr(self.client, "my_pubkey", None)
        rows = self.client.db.zaps_received(my_pk) if my_pk else []
        if not rows:
            empty = Adw.ActionRow(title=vocab.text("no_zaps_received"), subtitle="")
            group.add(empty)
            self._zap_received_rows.append(empty)
            return
        for r in rows:
            row = Adw.ActionRow()
            row.set_title(recipient_display_name(self.client.db, r["sender"]))
            # Subtitles are Pango markup: a zap comment with a bare '&'
            # (spam-zap pattern) fails markup parsing every rebuild.
            row.set_subtitle(GLib.markup_escape_text(r["comment"] or ""))
            amt = Gtk.Label(label=f"⚡ {max(r['msat'] // 1000, 1):,}")
            amt.add_css_class("caption")
            amt.add_css_class("dim-label")
            row.add_suffix(amt)
            group.add(row)
            self._zap_received_rows.append(row)

    def _on_remove_nwc_clicked(self, _btn):
        """§2.3: destructive confirm before forgetting the stored URI."""
        dialog = Adw.AlertDialog(
            heading="Remove wallet connection?",
            body=(
                "gnostr will forget this NWC connection string. "
                "Your wallet itself is unaffected."
            ),
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("remove", "Remove")
        dialog.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect(
            "response",
            lambda _d, response: _do_remove_nwc(self) if response == "remove" else None,
        )
        dialog.present(self.parent_window)

    def on_save_wallet_settings(self, _btn):
        from gnostr.wallet import budget as wallet_budget
        from gnostr.wallet.nwc_uri import NWCUriError, parse_nwc_uri

        uri = self.nwc_uri_row.get_text().strip()
        if uri:
            try:
                parse_nwc_uri(uri)
            except NWCUriError as e:
                self.add_toast(Adw.Toast(title=f"Invalid NWC URI: {e}"))
                return
            try:
                from gnostr.key_manager import NWCUriManager

                if not NWCUriManager.save_uri(uri):
                    self.add_toast(Adw.Toast(title="Keyring unavailable"))
                    return
            except Exception:
                self.add_toast(Adw.Toast(title="Keyring unavailable"))
                return
        ok = wallet_budget.wallet_set(
            "nwc-connection-label", self.nwc_label_row.get_text().strip()
        )
        ok = (
            wallet_budget.wallet_set(
                "monthly-zap-budget-sats", int(self.zap_budget_row.get_value())
            )
            and ok
        )
        self.add_toast(
            Adw.Toast(title="Wallet settings saved")
            if ok
            else Adw.Toast(title="Could not save (settings schema unavailable)")
        )
        # §1.4 cache invalidation: a saved URI change must not leave zaps
        # or the Wallet page on the stale websocket.
        _teardown_zap_backend(self.parent_window)

    def on_test_nwc(self, _btn):
        """Async get_info round trip against the entered URI (spec §2.1)."""
        from gnostr.wallet import budget as wallet_budget

        uri = self.nwc_uri_row.get_text().strip()
        # Empty row: fall back to the stored URI INSIDE the worker (a sync
        # libsecret read here would freeze the UI on a slow keyring).
        from gnostr.key_manager import NWCUriManager

        if not uri:
            uri = None  # resolved in work()
        self.add_toast(Adw.Toast(title="Testing wallet connection..."))

        def work():
            from gi.repository import GLib

            from gnostr.wallet import NWCBackend
            from gnostr.wallet.backend import WalletError

            local_uri = uri
            if local_uri is None:
                try:
                    local_uri = NWCUriManager.load_uri()
                except Exception:
                    local_uri = None
            if not local_uri:
                GLib.idle_add(
                    lambda: (
                        self.add_toast(Adw.Toast(title="No NWC URI configured")),
                        False,
                    )[1]
                )
                return
            try:
                backend = NWCBackend(local_uri, db=self.client.db)
                info = backend.get_info()
                backend.close()
                alias = (info or {}).get("alias") or "wallet"
                network = (info or {}).get("network") or "?"
                result = f"Connected: {alias} ({network})"
                self._wallet_state = "ok"
            except WalletError as e:
                result = f"Wallet error: {e}"
                self._wallet_state = "error"
            except Exception as e:
                result = f"Wallet test failed: {e}"
                self._wallet_state = "error"
            from gi.repository import GLib

            GLib.idle_add(
                lambda: (
                    (
                        self.add_toast(Adw.Toast(title=result)),
                        self._refresh_wallet_status(),
                        False,
                    )[2]
                )
            )

        import threading

        threading.Thread(target=work, daemon=True).start()

    # -- Tor help (tor-v1-docs) -----------------------------------------------
    # v1 tor support is "opt-in SOCKS5 proxy + docs": gnostr never starts or
    # manages the tor daemon. This group is the in-app entry point to the
    # setup guide, which opens as the README Tor section on GitHub.
    # GNOSTR-TOR-LINK (2026-12-13): the old target was a file:// URI to the
    # installed docs/tor-setup.md. The file exists inside the Flatpak
    # (/app/share/gnostr/docs/tor-setup.md) but the host desktop launcher
    # cannot see sandbox-internal paths — Gtk.UriLauncher failed with
    # "The application launch failed" (verified on the Librem 5 rig), and
    # the old code passed a None callback so the error was silently
    # swallowed: the button did nothing. An https URL launches fine from
    # inside the sandbox (same probe), so the link is now the public README
    # anchor; failures surface as a toast instead of silence.

    TOR_GUIDE_URL = "https://github.com/velocity303/gnostr#tor--privacy"

    def _build_tor_group(self, page):
        g = Adw.PreferencesGroup(
            # AdwPreferencesGroup renders its title through Pango markup:
            # a bare '&' is a parse error (Gtk-WARNING on every open) and
            # must be escaped.
            title="Tor &amp; Privacy",
            description=vocab.text("tor_group_desc"),
        )
        page.add(g)
        row = Adw.ActionRow(
            title="Tor setup guide",
            subtitle="Install tor, minimal torrc, verification, Librem 5 notes",
        )
        btn = Gtk.Button(icon_name="help-contents-symbolic", valign=Gtk.Align.CENTER)
        btn.set_tooltip_text("Open the Tor setup guide")
        btn.connect("clicked", self.on_open_tor_docs)
        row.add_suffix(btn)
        g.add(row)

    def on_open_tor_docs(self, _btn):
        def done(launcher, res):
            try:
                launcher.launch_finish(res)
            except Exception:
                # Never silent: a failed launch must be visible (the old
                # None-callback bug hid the Flatpak failure entirely).
                self.add_toast(Adw.Toast(title="Could not open the Tor setup guide"))

        Gtk.UriLauncher(uri=self.TOR_GUIDE_URL).launch(self, None, done)

    # -- VID-COOKIES: YouTube cookies file (bot-check wall) -------------------
    # YouTube's "Sign in to confirm you're not a bot" wall is solvable with a
    # Netscape-format cookies file exported from a browser, passed to yt-dlp
    # as --cookies. The kv store holds only the PATH (yt_cookies.py) — cookie
    # contents never leave the file. FileChooserNative (portal) so the flatpak
    # sandbox gets read access to the chosen file; a typed path would be
    # invisible to the sandbox.

    def _build_youtube_group(self, page):
        g = Adw.PreferencesGroup(
            title="YouTube playback",
            description=(
                "Get past YouTube's \"Sign in to confirm you're not a bot\" "
                "wall with a browser-exported cookies file. Only the file "
                "path is stored — never the cookie contents."
            ),
        )
        page.add(g)
        row = Adw.ActionRow(title="YouTube cookies file")
        self._yt_cookies_row = row
        choose = Gtk.Button(label="Choose…", valign=Gtk.Align.CENTER)
        choose.set_tooltip_text("Choose a Netscape-format cookies.txt file")
        choose.connect("clicked", self._on_yt_cookies_choose)
        clear = Gtk.Button(label="Clear", valign=Gtk.Align.CENTER)
        clear.set_tooltip_text("Forget the configured cookies file")
        clear.connect("clicked", self._on_yt_cookies_clear)
        row.add_suffix(choose)
        row.add_suffix(clear)
        g.add(row)
        self._refresh_yt_cookies_row()

    def _refresh_yt_cookies_row(self):
        from . import yt_cookies

        row = getattr(self, "_yt_cookies_row", None)
        if row is None:
            return
        path = yt_cookies.get_path()
        row.set_subtitle(
            path
            if path
            else "Not set — export cookies.txt from your browser"
        )

    def _on_yt_cookies_choose(self, _btn):
        parent = self.get_root()
        chooser = Gtk.FileChooserNative.new(
            "Choose YouTube cookies file",
            parent if isinstance(parent, Gtk.Window) else None,
            Gtk.FileChooserAction.OPEN,
            "_Choose",
            "_Cancel",
        )
        chooser.connect("response", self._on_yt_cookies_chooser)
        self._yt_cookies_chooser = chooser  # keep alive until response
        chooser.show()

    def _on_yt_cookies_chooser(self, chooser, response):
        path = None
        if response == Gtk.ResponseType.ACCEPT:
            f = chooser.get_file()
            path = f.get_path() if f else None
        chooser.destroy()
        self._yt_cookies_chooser = None
        if not path:
            return
        from . import yt_cookies

        if yt_cookies.set_path(path):
            self._refresh_yt_cookies_row()
            self.add_toast(Adw.Toast(title="YouTube cookies file saved"))
        else:
            self.add_toast(
                Adw.Toast(title="Could not save the cookies file setting")
            )

    def _on_yt_cookies_clear(self, _btn):
        from . import yt_cookies

        if yt_cookies.set_path(""):
            self._refresh_yt_cookies_row()
            self.add_toast(Adw.Toast(title="YouTube cookies file cleared"))
        else:
            self.add_toast(
                Adw.Toast(title="Could not clear the cookies file setting")
            )

    def _server_for_backend(self, backend):
        from . import nip96, uploader

        if backend == "nip96":
            return uploader.settings_get("nip96-server-url", nip96.DEFAULT_SERVER)
        return uploader.settings_get("upload-server-url", uploader.DEFAULT_SERVER_URL)

    def _on_backend_changed(self, row, _pspec):
        names = [name for name, _ in self._BACKENDS]
        backend = names[min(row.get_selected(), len(names) - 1)]
        self.server_row.set_text(self._server_for_backend(backend))

    def on_save_upload_settings(self, _btn):
        from . import uploader

        names = [name for name, _ in self._BACKENDS]
        backend = names[min(self.backend_row.get_selected(), len(names) - 1)]
        url = self.server_row.get_text().strip()
        if backend in ("blossom", "nip96") and not url.startswith("https://"):
            self.add_toast(Adw.Toast(title="Server URL must start with https://"))
            return
        ok = uploader.settings_set("upload-backend", backend)
        server_key = "nip96-server-url" if backend == "nip96" else "upload-server-url"
        ok = uploader.settings_set(server_key, url) and ok
        ok = (
            uploader.settings_set("upload-max-mb", int(self.maxmb_row.get_value()))
            and ok
        )
        self.add_toast(
            Adw.Toast(title="Upload settings saved")
            if ok
            else Adw.Toast(title="Could not save (settings schema unavailable)")
        )

    # -- Proxy settings (spec gnostr-tor-onion-support-v1 §4) ----------------
    # Opt-in SOCKS5 proxy (tor daemon on the user's machine). The endpoint is
    # not sensitive — no secrets here; keys live in proxy_settings.py and the
    # same GSettings hard-fallback pattern as Media Upload above.

    def _build_proxy_group(self, page):
        from . import proxy_settings as ps

        g = Adw.PreferencesGroup(
            title="Proxy",
            description=vocab.text("proxy_group_desc"),
        )
        page.add(g)

        self.proxy_enabled_row = Adw.SwitchRow(
            title="Enable SOCKS5 proxy",
            subtitle="Off = direct connections (default)",
        )
        self.proxy_enabled_row.set_active(ps.proxy_get("proxy-enabled"))
        g.add(self.proxy_enabled_row)

        self.proxy_host_row = Adw.EntryRow(title="Proxy host")
        self.proxy_host_row.set_text(ps.proxy_get("proxy-host"))
        g.add(self.proxy_host_row)

        self.proxy_port_row = Adw.SpinRow.new_with_range(1, 65535, 1)
        self.proxy_port_row.set_title("Proxy port")
        self.proxy_port_row.set_value(float(ps.proxy_get("proxy-port")))
        g.add(self.proxy_port_row)

        # Keep this on with .onion endpoints: the proxy resolves hostnames
        # (socks5h), so nothing leaks to a local DNS resolver.
        self.proxy_dns_row = Adw.SwitchRow(
            title="Resolve hostnames through proxy",
            subtitle=vocab.text("proxy_dns_subtitle"),
        )
        self.proxy_dns_row.set_active(ps.proxy_get("proxy-remote-dns"))
        g.add(self.proxy_dns_row)

        save = Adw.ActionRow(title="Save proxy settings")
        btn = Gtk.Button(label="Save", css_classes=["suggested-action"])
        btn.connect("clicked", self.on_save_proxy_settings)
        save.add_suffix(btn)
        g.add(save)

    def _shield_sync_publish(self):
        """NIPW1207-P1: schedule a debounced shield-settings sync publish
        after a settings-window write (house pattern: the settings window
        owns writes). getattr: logged-out or fake clients lack the
        coordinator — the write still lands, sync is simply off."""
        ss = getattr(self.client, "_shield_sync", None)
        pub = getattr(ss, "publish", None)
        if callable(pub):
            try:
                pub()
            except Exception as e:
                print(f"⚠️ shield sync publish failed: {e}")

    def _trust_write(self, key, value):
        """Single write path for trust-shield GSettings (NIPW1207-P1):
        persist, then schedule the cross-device sync publish."""
        from . import trust_settings as ts

        ok = ts.trust_set(key, value)
        if ok:
            self._shield_sync_publish()
        return ok

    def _build_trust_group(self, page):
        """trust-shield-v1 §7: experimental Trust Shield controls. The switch
        and provider entry write GSettings on change/save (same idiom as the
        proxy group); the client reacts via the settings watch."""
        from . import trust_settings as ts

        g = Adw.PreferencesGroup(
            title="Trust Shield (experimental)",
            description=(
                "Collapse posts from low-reputation authors using a "
                "third-party reputation provider (NIP-85). Off by default."
            ),
        )
        page.add(g)

        self.trust_enabled_row = Adw.SwitchRow(
            title="Enable Trust Shield",
            subtitle="Low-rank posts collapse to a one-line stub",
        )
        self.trust_enabled_row.set_active(ts.trust_get("trust-shield"))
        # notify:: emits (object, GParamSpec) — the handler must take both
        # args or trust_set never runs (FLX1 device-test regression).
        self.trust_enabled_row.connect(
            "notify::active",
            lambda r, _ps: self._trust_write("trust-shield", r.get_active()),
        )
        g.add(self.trust_enabled_row)

        # nipw-bot-guard-v1: reply-timing rung rows. The flag DEFAULTS ON
        # (James 2026-12-08 override); the rung only bites while Trust
        # Shield itself is on, so these rows are inert until the master
        # toggle is set. notify:: handlers take (row, GParamSpec) — the
        # FLX1 lesson: a one-arg handler silently never runs.
        self.trust_bot_row = Adw.SwitchRow(
            title="Bot guard",
            subtitle="Collapse replies from unfollowed authors that land within the bot window of their parent",
        )
        self.trust_bot_row.set_active(bool(ts.trust_get("trust-shield-bot-guard")))
        self.trust_bot_row.connect(
            "notify::active",
            lambda r, _ps: ts.trust_set("trust-shield-bot-guard", r.get_active()),
        )
        g.add(self.trust_bot_row)

        self.trust_bot_spin = Gtk.SpinButton()
        self.trust_bot_spin.set_adjustment(
            Gtk.Adjustment(
                value=float(ts.trust_get("trust-shield-bot-window")),
                lower=0,
                upper=60,
                step_increment=1,
                page_increment=5,
            )
        )
        self.trust_bot_spin.set_numeric(True)
        bot_window_row = Adw.ActionRow(
            title="Bot window (s)",
            subtitle="How close to its parent a reply must land to count as a bot reply (0–60 s)",
        )
        bot_window_row.add_suffix(self.trust_bot_spin)
        self.trust_bot_spin.connect(
            "notify::value",
            lambda w, _ps: ts.trust_set("trust-shield-bot-window", int(w.get_value())),
        )
        g.add(bot_window_row)

        self.trust_provider_row = Adw.EntryRow(title="Reputation provider")
        self.trust_provider_row.set_text(ts.trust_get("trust-shield-provider"))
        self.trust_provider_row.set_title("Reputation provider")
        g.add(self.trust_provider_row)

        # §1.2 discovery: REQ kind-10040 for self + follows, fill the entry
        # with the top-ranked candidate. Manual entry above always wins —
        # discovery only prefills, the user still presses Save.
        disc = Adw.ActionRow(
            title="Discover from follows",
            subtitle="Scan follows' kind-10040 provider lists",
        )
        btn_disc = Gtk.Button(label="Discover")

        def _discover(*_g):
            btn_disc.set_sensitive(False)
            btn_disc.set_label("…")

            def _fill(cands):
                btn_disc.set_sensitive(True)
                btn_disc.set_label("Discover")
                if cands:
                    from gnostr.nostr_utils import hex_to_npub

                    self.trust_provider_row.set_text(hex_to_npub(cands[0]["provider"]))

            self.client.trust_shield_discover(_fill)

        btn_disc.connect("clicked", _discover)
        disc.add_suffix(btn_disc)
        g.add(disc)

        save = Adw.ActionRow(
            title="Save provider",
            subtitle=vocab.text("trust_provider_subtitle"),
        )
        vocab.attach(save, "trust_provider_subtitle")
        btn = Gtk.Button(label="Save", css_classes=["suggested-action"])

        def _save(*_g):
            val = self.trust_provider_row.get_text().strip()
            if (
                val
                and not ts.provider_hex_or_none(val)
                and not ts.relay_hint_or_none(val)
            ):
                self.trust_provider_row.add_css_class("error")
                return
            self.trust_provider_row.remove_css_class("error")
            self._trust_write("trust-shield-provider", val)

        btn.connect("clicked", _save)
        save.add_suffix(btn)
        g.add(save)

    def _build_shield_group(self, page):
        """Community Shield (proposal P1): subscribed mute sets (kind 10026 ->
        kind 30029) as an overlay on the user's own mute list. The switch
        writes GSettings (same idiom as the trust group); the set rows read
        client.db state and mutate through client methods so every change
        lands in one place."""
        from . import shield_settings as cs

        g = Adw.PreferencesGroup(
            title="Community Shield (experimental)",
            description=(
                "Mute sets shared by authors you subscribe to hide matching "
                "posts in your feeds — an overlay on your own mute list. "
                "Your own list always wins. Off by default."
            ),
        )
        page.add(g)
        self.shield_group = g

        self.shield_enabled_row = Adw.SwitchRow(
            title="Enable Community Shield",
            subtitle="Subscribed mute sets hide matching posts",
        )
        self.shield_enabled_row.set_active(cs.shield_get("community-shield"))
        # notify:: emits (object, GParamSpec) — handler must take both args
        # or shield_set never runs (FLX1 trust-switch lesson).
        self.shield_enabled_row.connect(
            "notify::active",
            lambda r, _ps: cs.shield_set("community-shield", r.get_active()),
        )
        g.add(self.shield_enabled_row)

        self._rebuild_shield_rows()

        self.shield_add_row = Adw.EntryRow(title="Add a shared mute set")
        self.shield_add_row.set_text("")
        g.add(self.shield_add_row)
        add = Adw.ActionRow(
            title="Paste the set coordinate",
            subtitle=vocab.subtitle_markup("shield_coord_subtitle"),
        )
        btn_add = Gtk.Button(label="Add")

        def _add(*_g):
            val = self.shield_add_row.get_text().strip()
            if not val:
                return
            if self.client.add_subscribed_mute_set(val):
                self.shield_add_row.set_text("")
                self.shield_add_row.remove_css_class("error")
                self._rebuild_shield_rows()
            else:
                self.shield_add_row.add_css_class("error")

        btn_add.connect("clicked", _add)
        add.add_suffix(btn_add)
        g.add(add)

    # ------------------------------------------------------------------
    # keyword-filter-v1 §9.2: Content filters page
    # ------------------------------------------------------------------

    def _build_content_filters_page(self):
        """Presets (mirroring the first-run wizard), the user's own word
        editor with the §3.4 short-word warning, and shared-list adding.
        All writes go through the same local-first store as the wizard;
        word edits publish kind 10000 via the shipped path (bumps
        mute_ver through the MainWindow mute-list-updated wiring)."""
        from . import keyword_presets as kp

        page = Adw.PreferencesPage(
            title="Content filters", icon_name="edit-clear-all-symbolic"
        )
        self.filters_page = page
        self.add(page)

        # --- Presets (same store + semantics as the wizard) ---
        g = Adw.PreferencesGroup(
            title="Filter presets",
            description=(
                "Curated word lists. Enabling one filters matching posts "
                "on this device only — gnostr never publishes which lists "
                "you use."
            ),
        )
        page.add(g)
        self._cf_notice = Gtk.Label(xalign=0.0)
        self._cf_notice.add_css_class("caption")
        self._cf_notice.set_wrap(True)
        self._cf_notice.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self._cf_notice.set_max_width_chars(1)
        self._cf_notice.set_visible(False)
        g.add(self._cf_notice)
        self._cf_preset_rows = {}
        for preset in kp.load_presets():
            row = Adw.SwitchRow(
                title=str(preset.get("title") or preset.get("d")),
                subtitle=(
                    f"{preset.get('description', '')} "
                    f"({preset.get('word_count', 0)} words)"
                ),
            )
            row.set_active(kp.preset_enabled(self.client.db, preset))
            row.connect("notify::active", self._on_cf_preset_toggled, preset)
            g.add(row)
            self._cf_preset_rows[str(preset.get("d"))] = row

        # --- My muted words ---
        g2 = Adw.PreferencesGroup(
            title="My muted words",
            description=(
                "Words that hide posts on this device. Stored in your "
                "encrypted backup and published as your public mute list."
            ),
        )
        page.add(g2)
        self._cf_word_listbox = Gtk.ListBox()
        self._cf_word_listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        self._cf_word_listbox.add_css_class("boxed-list")
        g2.add(self._cf_word_listbox)
        self._cf_word_entry = Adw.EntryRow(title="Add a muted word")
        self._cf_word_entry.connect("changed", self._on_cf_word_changed)
        self._cf_word_entry.connect("entry-activated", self._on_cf_word_add)
        g2.add(self._cf_word_entry)
        self._cf_word_warn = Gtk.Label(xalign=0.0)
        self._cf_word_warn.add_css_class("caption")
        self._cf_word_warn.add_css_class("dim-label")
        self._cf_word_warn.set_wrap(True)
        self._cf_word_warn.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self._cf_word_warn.set_max_width_chars(1)
        self._cf_word_warn.set_visible(False)
        g2.add(self._cf_word_warn)
        self._cf_meter = Gtk.Label(xalign=0.0)
        self._cf_meter.add_css_class("caption")
        self._cf_meter.add_css_class("dim-label")
        g2.add(self._cf_meter)
        self._cf_refresh_words()

        # --- Shared filter lists ---
        g3 = Adw.PreferencesGroup(
            title="Shared filter lists",
            description=(
                "Filter lists published by curators and authors. Adding "
                "a list here never publishes anything about you."
            ),
        )
        page.add(g3)
        self._cf_npub_entry = Adw.EntryRow(title="An author's npub")
        g3.add(self._cf_npub_entry)
        npub_row = Adw.ActionRow(
            title="Add every filter list this author subscribes to"
        )
        npub_btn = Gtk.Button(label="Add")
        npub_btn.set_valign(Gtk.Align.CENTER)
        npub_btn.add_css_class("suggested-action")
        npub_btn.connect("clicked", self._on_cf_add_npub)
        npub_row.add_suffix(npub_btn)
        g3.add(npub_row)
        self._cf_coord_entry = Adw.EntryRow(title="Or paste a filter list coordinate")
        g3.add(self._cf_coord_entry)
        coord_row = Adw.ActionRow(title="Add this filter list")
        coord_btn = Gtk.Button(label="Add")
        coord_btn.set_valign(Gtk.Align.CENTER)
        coord_btn.add_css_class("suggested-action")
        coord_btn.connect("clicked", self._on_cf_add_coord)
        coord_row.add_suffix(coord_btn)
        g3.add(coord_row)

    def _cf_show_notice(self, text):
        self._cf_notice.set_text(text)
        self._cf_notice.set_visible(bool(text))

    def _cf_update_meter(self):
        from . import keyword_presets as kp

        try:
            n = len(kp.word_union(self.client.db))
            self._cf_meter.set_text(f"{n} of {kp.WORD_CAP_B4} filter words in use")
        except Exception:
            pass

    def _on_cf_preset_toggled(self, row, _pspec, preset):
        from . import keyword_presets as kp
        from . import shield_settings as cs

        if getattr(self, "_cf_guard", False):
            return
        self._cf_guard = True
        try:
            if row.get_active():
                ok, notice = kp.enable_preset(self.client.db, preset)
                if not ok:
                    row.set_active(False)  # B4 refusal: back OFF + notice
                    self._cf_show_notice(notice)
                    return
                cs.shield_set("community-shield", True)
                self._cf_show_notice("")
            else:
                kp.disable_preset(self.client.db, str(preset.get("d")))
            self._cf_update_meter()
            try:
                self.client.emit("mute-sets-updated", "")
            except Exception:
                pass
        finally:
            self._cf_guard = False

    def _cf_refresh_words(self):
        words = sorted(self.client.db.get_mute_state().get("word") or ())
        while (child := self._cf_word_listbox.get_first_child()) is not None:
            self._cf_word_listbox.remove(child)
        for word in words:
            row = Adw.ActionRow(title=word)
            btn = Gtk.Button(icon_name="user-trash-symbolic")
            btn.set_valign(Gtk.Align.CENTER)
            btn.add_css_class("flat")
            btn.connect("clicked", self._on_cf_word_remove, word)
            row.add_suffix(btn)
            self._cf_word_listbox.append(row)
        self._cf_update_meter()

    def _on_cf_word_changed(self, entry):
        from . import keyword_presets as kp

        word = kp.normalize_word(entry.get_text())
        warn = kp.SHORT_WORD_WARNING if kp.is_short_latin(word) else ""
        self._cf_word_warn.set_text(warn)
        self._cf_word_warn.set_visible(bool(warn))

    def _on_cf_word_add(self, _entry):
        from . import keyword_presets as kp

        raw = self._cf_word_entry.get_text().strip()
        word = kp.normalize_word(raw)
        if not word:
            if raw:
                self._cf_word_entry.add_css_class("error")
            return
        self._cf_word_entry.remove_css_class("error")
        state = self.client.db.get_mute_state()
        words = set(state.get("word") or ())
        words.add(word)
        state["word"] = sorted(words)
        self.client.db.set_mute_state(state)
        try:
            self.client.publish_mute_list()  # 10000 + mute-list-updated
        except Exception:
            pass
        self._cf_word_entry.set_text("")
        self._cf_refresh_words()

    def _on_cf_word_remove(self, _btn, word):
        state = self.client.db.get_mute_state()
        words = set(state.get("word") or ())
        words.discard(word)
        state["word"] = sorted(words)
        self.client.db.set_mute_state(state)
        try:
            self.client.publish_mute_list()
        except Exception:
            pass
        self._cf_refresh_words()

    def _on_cf_add_npub(self, _btn):
        from . import shield_settings as cs

        text = self._cf_npub_entry.get_text().strip()
        if self.client.add_shared_lists_by_author(text):
            # Adding a shared list is an explicit opt-in: open the gate.
            cs.shield_set("community-shield", True)
            self._cf_npub_entry.set_text("")
            self._cf_npub_entry.remove_css_class("error")
        else:
            self._cf_npub_entry.add_css_class("error")

    def _on_cf_add_coord(self, _btn):
        from . import shield_settings as cs

        val = self._cf_coord_entry.get_text().strip()
        if self.client.add_subscribed_mute_set(val):
            cs.shield_set("community-shield", True)
            self._cf_coord_entry.set_text("")
            self._cf_coord_entry.remove_css_class("error")
        else:
            self._cf_coord_entry.add_css_class("error")

    def _build_feed_filter_group(self, page):
        """GNOSTR-CWFILTER: global-feed content gates (both default ON):
        'Hide muted posts' applies the NIP-51 kind-10000 mute list to the
        global feed render path; 'Hide content warnings' collapses
        'content-warning'/'spoiler' tagged notes behind a Reveal card. The
        following feed is NOT gated here (own mute tier stays unconditional
        per mute-ux-v1 §4.3, and CW collapse is a global-feed-only widget
        decision). A toggle rebinds the live feed through the same
        idle-coalesced rebind the mute-list updates use."""
        from . import shield_settings as cs

        g = Adw.PreferencesGroup(
            title="Global feed filters",
            description=(
                "Applied to the Global feed only. Your My Feed always "
                "hides muted posts. Both filters default on."
            ),
        )
        page.add(g)

        row_muted = Adw.SwitchRow(
            title="Hide muted posts",
            subtitle="Authors and words on your mute list are skipped",
        )
        row_muted.set_active(cs.shield_get("feed-hide-muted"))
        # notify:: emits (object, GParamSpec) — handler must take both args
        # or the write never runs (FLX1 trust-switch lesson).
        row_muted.connect(
            "notify::active",
            lambda r, _ps: self._feed_filter_changed("feed-hide-muted", r.get_active()),
        )
        g.add(row_muted)

        row_cw = Adw.SwitchRow(
            title="Hide content warnings",
            subtitle="Warning-tagged posts collapse behind a Reveal button",
        )
        row_cw.set_active(cs.shield_get("feed-hide-content-warnings"))
        row_cw.connect(
            "notify::active",
            lambda r, _ps: self._feed_filter_changed(
                "feed-hide-content-warnings", r.get_active()
            ),
        )
        g.add(row_cw)

        # FEED-FILTER: machine-generated kind-1 notes (JSON heartbeats)
        # are excluded in the DB queries behind this toggle (default ON).
        row_machine = Adw.SwitchRow(
            title="Hide machine-generated posts",
            subtitle="Protocol chatter (JSON heartbeats, telemetry) is skipped",
        )
        row_machine.set_active(cs.shield_get("feed-hide-machine"))
        row_machine.connect(
            "notify::active",
            lambda r, _ps: self._feed_filter_changed(
                "feed-hide-machine", r.get_active()
            ),
        )
        g.add(row_machine)

        # SETUX-C2 (settings-ux-v1 §4/F6): the Feed ranking ComboRow moved
        # to the Display page's Feed display group (ranking is sort/display,
        # not filtering) — see _build_display_ranking_row. The Global feed
        # filters group keeps its three feed-filter switches only.

    def _feed_ranking_changed(self, idx):
        """Combo select -> persist + rebind (spec §10: same
        feed_filter_changed path as the mute/CW switches). The subtitle
        follows the selection so each algorithm shows its one-liner."""
        from . import shield_settings as cs

        _id, _label, why = self._RANKING_ROWS[idx]
        row = getattr(self, "_ranking_row", None)
        if row is not None:
            row.set_subtitle(why)
        cs.shield_set("feed-ranking", _id)
        rebind = getattr(self.parent_window, "_schedule_shield_rebind", None)
        if callable(rebind):
            rebind()

    def _feed_filter_changed(self, key, value):
        from . import shield_settings as cs

        cs.shield_set(key, value)
        rebind = getattr(self.parent_window, "_schedule_shield_rebind", None)
        if callable(rebind):
            rebind()

    def _rebuild_shield_rows(self):
        """Set rows: provenance visible (set name + author), per-set enable
        toggle, remove button, and the 'N of M applied' status line the cap
        report depends on."""
        from gnostr import nip51
        from gnostr.nostr_utils import hex_to_npub

        g = self.shield_group
        for row in getattr(self, "_shield_rows", []):
            try:
                g.remove(row)
            except Exception:
                pass
        self._shield_rows = []

        coords = self.client.db.get_subscribed_mute_sets()
        records = self.client.db.get_mute_sets()
        disabled = set(self.client.db.get_disabled_mute_sets())
        ordered = [records[c] for c in coords if c in records]
        active, dropped, _total = nip51.overlay_sets(ordered, disabled)
        applied = {r["coord"] for r in active}

        status = Adw.ActionRow()
        status.set_title(
            f"{len(applied)} of {len(coords)} subscribed sets applied"
            if coords
            else "No subscribed mute sets yet"
        )
        if dropped:
            status.set_subtitle(
                f"{dropped} set(s) not applied: overlay tag limit reached"
            )
        g.add(status)
        self._shield_rows.append(status)

        for coord in coords:
            rec = records.get(coord)
            d_tag = coord.split(":")[-1]
            author = coord.split(":")[1]
            title = (rec.get("title") if rec else "") or d_tag
            rules = (
                sum(
                    len((rec.get("state") or {}).get(k, ()))
                    for k in nip51.MUTE_TAG_ORDER
                )
                if rec
                else 0
            )
            if rec is None:
                sub = f"by {hex_to_npub(author)[:16]}… · resolving…"
            else:
                sub = f"by {hex_to_npub(author)[:16]}… · {rules} rules"
                if coord not in applied:
                    sub += " · not applied (limit reached)"
            row = Adw.SwitchRow(title=title, subtitle=GLib.markup_escape_text(sub))
            row.set_active(coord not in disabled)
            row.connect(
                "notify::active",
                lambda r, _ps, c=coord: self.client.set_shield_set_enabled(
                    c, r.get_active()
                ),
            )
            btn_rm = Gtk.Button(label="Remove")
            btn_rm.add_css_class("flat")
            btn_rm.set_valign(Gtk.Align.CENTER)

            def _remove(_btn, c=coord):
                self.client.remove_subscribed_mute_set(c)
                self._rebuild_shield_rows()

            btn_rm.connect("clicked", _remove)
            row.add_suffix(btn_rm)
            g.add(row)
            self._shield_rows.append(row)

        if dropped:
            print(
                f"ℹ️ [community-shield] overlay tag cap reached: {dropped} "
                "set(s) not applied"
            )

    def _build_friend_bridge_group(self, page):
        """Mute Carrier Bridge (proposal P3): the public kind-10000 mute
        lists of friends the user follows, as a second carrier. UI copy is
        'friend lists' — set terminology is forbidden here: kind-10000
        sharing lives outside the NIP-51 subscribed-set machinery and must
        not be taught as a spec pattern. The switch writes GSettings (same
        idiom as the shield group); the rows read client.db state."""
        from . import shield_settings as cs

        g = Adw.PreferencesGroup(
            title="Friend lists (experimental)",
            description=(
                "The mute lists of friends you follow also hide matching "
                "posts in your feeds — an overlay on your own mute list. "
                "Your own list always wins. Off by default."
            ),
        )
        page.add(g)
        self.friend_bridge_group = g

        self.friend_bridge_enabled_row = Adw.SwitchRow(
            title="Enable friend lists",
            subtitle="Friends' mute lists hide matching posts",
        )
        self.friend_bridge_enabled_row.set_active(cs.shield_get("friend-mute-bridge"))
        self.friend_bridge_enabled_row.connect(
            "notify::active",
            lambda r, _ps: cs.shield_set("friend-mute-bridge", r.get_active()),
        )
        g.add(self.friend_bridge_enabled_row)

        # GNOSTR-FLX2 D: building the per-list rows here froze the settings
        # open for seconds on the FLX1 (STALL dump 4: each row resolved its
        # author profile and built widgets inside dialogs.__init__). The
        # rows now live inside a collapsed expander and are built on first
        # expansion; the expander title carries the applied-count status.
        self._friend_bridge_built = False
        self.friend_bridge_expander = Adw.ExpanderRow(title="Friend lists")
        self.friend_bridge_expander.connect(
            "notify::expanded", self._on_friend_bridge_expanded
        )
        g.add(self.friend_bridge_expander)

    def _on_friend_bridge_expanded(self, row, _ps):
        """Build the friend-list provenance rows on first expand only."""
        if row.get_expanded() and not getattr(self, "_friend_bridge_built", False):
            self._friend_bridge_built = True
            self._rebuild_friend_bridge_rows()

    def _rebuild_friend_bridge_rows(self):
        """One provenance row per resolved friend list (petname + rule
        count) inside the expander; the expander title carries the
        'N of M applied' status line the cap report depends on. No
        per-list toggle: the bridge has exactly one switch. Called from
        _on_friend_bridge_expanded (GNOSTR-FLX2 D), not at dialog init."""
        from gnostr import nip51
        from gnostr.nostr_utils import hex_to_npub

        g = self.friend_bridge_expander
        for row in getattr(self, "_friend_bridge_rows", []):
            try:
                g.remove(row)
            except Exception:
                pass
        self._friend_bridge_rows = []

        lists = self.client.db.get_friend_mute_lists()
        ordered = [lists[lid] for lid in sorted(lists)]
        active, dropped, _total = nip51.overlay_sets(ordered)
        applied = {r.get("list_id") for r in active}

        g.set_title(
            f"{len(applied)} of {len(lists)} friend lists applied"
            if lists
            else "No friend lists yet"
        )
        if dropped:
            g.set_subtitle(
                f"{dropped} friend list(s) not applied: overlay tag limit reached"
            )

        for lid in sorted(lists):
            rec = lists[lid]
            author = rec.get("author", "")
            prof = self.client.db.get_profile(author) or {}
            petname = prof.get("display_name") or prof.get("name") or ""
            title = f"@{petname}" if petname else (hex_to_npub(author) or "")[:16] + "…"
            rules = sum(
                len(rec.get("state", {}).get(k, ())) for k in nip51.MUTE_TAG_ORDER
            )
            sub = f"{rules} rules"
            if lid not in applied:
                sub += " · not applied (limit reached)"
            row = Adw.ActionRow(title=title, subtitle=GLib.markup_escape_text(sub))
            g.add_row(row)
            self._friend_bridge_rows.append(row)

    def on_save_proxy_settings(self, _btn):
        from . import proxy_settings as ps

        host = self.proxy_host_row.get_text().strip()
        if not host:
            self.add_toast(Adw.Toast(title="Proxy host must not be empty"))
            return
        ok = ps.proxy_set("proxy-enabled", self.proxy_enabled_row.get_active())
        ok = ps.proxy_set("proxy-host", host) and ok
        ok = ps.proxy_set("proxy-port", int(self.proxy_port_row.get_value())) and ok
        ok = ps.proxy_set("proxy-remote-dns", self.proxy_dns_row.get_active()) and ok
        self.add_toast(
            Adw.Toast(title="Proxy settings saved")
            if ok
            else Adw.Toast(title="Could not save (settings schema unavailable)")
        )

    def add_toast(self, toast):
        parent = self.get_transient_for()
        add_toast = getattr(parent, "add_toast", None) if parent else None
        if add_toast is not None:
            add_toast(toast)

    def _build_muting_group(self, page):
        """Muting (mute-ux-v1 §2.3): live count of the own mute list + entry
        point to the manager page. Informational row (no switch — the mute
        action itself lives on the profile pill / manager rows). The count
        refreshes live because the dialog already tracks client signals;
        mute-list-updated is wired here."""
        g = Adw.PreferencesGroup(
            title=vocab.text("muting_group_title"),
            description=vocab.text("muting_group_description"),
        )
        page.add(g)
        self.muting_group = g

        self.muting_row = Adw.ActionRow(title=vocab.text("muted_users_row_title"))
        self.muting_row.set_subtitle(self._muted_count_text())
        btn = Gtk.Button(label=vocab.text("muted_manage_button"))
        btn.add_css_class("flat")
        btn.set_valign(Gtk.Align.CENTER)
        btn.set_size_request(44, 44)  # Phosh tap target
        vocab.attach(btn, "muted_manage_button")
        btn.connect("clicked", self._open_muted_manager)
        self.muting_row.add_suffix(btn)
        g.add(self.muting_row)

        self.client.connect(
            "mute-list-updated", lambda *_: self._refresh_muting_count()
        )

    def _muted_count_text(self):
        n = len(self.client.db.get_mute_state().get("p") or ())
        return vocab.text("muting_count_subtitle", n=n)

    def _refresh_muting_count(self):
        row = getattr(self, "muting_row", None)
        if row is not None:
            row.set_subtitle(self._muted_count_text())

    def _open_muted_manager(self, _btn):
        # The manager is a page on the MAIN window's content_nav; close this
        # modal window first so the pushed page is actually visible.
        parent = self.parent_window
        self.close()
        if hasattr(parent, "show_muted"):
            parent.show_muted()

    # settings-ux-v1 §4/F7: the Advanced group is dissolved — its single row
    # ("Show technical names") moved to the Display page's Feed display group
    # (_build_display_vocab_row). _on_vocab_toggled stays: same GSettings key,
    # same toast (spec §7.8 wiring unchanged).

    def _on_vocab_toggled(self, row, _ps):
        vocab.vocab_set("show-technical-names", bool(row.get_active()))
        self.add_toast(Adw.Toast(title=vocab.text("vocab_apply_toast"), timeout=4))

    def on_import(self, b):
        # Explicit user Import: replace the local relay set with the
        # profile's kind-10002 list (additive merge left stale junk relays
        # in place no matter how often the user clicked Import).
        self.client.fetch_user_relays(replace=True)
        self.add_toast(Adw.Toast(title=vocab.text("import_relays_toast")))

    def on_add(self, b):
        u = self.entry.get_text().strip()
        if u.startswith("ws"):
            # Scheme policy (spec gnostr-tor-onion-support-v1 §3): ws:// is
            # only legal for .onion hosts behind the SOCKS proxy. Reject at
            # the dialog with a visible toast — never rewrite the URL, never
            # silently fall back to a clearnet equivalent.
            from . import proxy_settings as ps

            if not ps.url_allowed(u, ps.proxy_get("proxy-enabled")):
                self.add_toast(
                    Adw.Toast(
                        title=vocab.text("ws_refused_toast", url=u),
                        timeout=5,
                    )
                )
                return
            self.client.add_relay(u)
            self.entry.set_text("")


def resolve_login_input(text, password):
    """Map any accepted login secret (hex | nsec | ncryptsec) to a hex key.

    Raises ValueError for ncryptsec with wrong password / corruption so the
    dialog can show it. This is the single decision point the GTK layer
    calls; unit-tested without widgets (tests/test_onboarding_keys.py).
    """
    text = text.strip()
    if text.startswith("ncryptsec"):
        from gnostr.nip49 import nip49_decrypt

        return nip49_decrypt(text, password)
    if text.startswith("nsec"):
        return nostr_utils.nsec_to_hex(text)
    return text


class LoginDialog(Adw.Window):
    def __init__(self, client, parent):
        super().__init__()
        self.client = client
        self.set_transient_for(parent)
        self.set_modal(True)
        self.set_default_size(450, 400)
        self.set_title("Login")
        c = Adw.ToolbarView()
        self.set_content(c)
        c.add_top_bar(Adw.HeaderBar())
        p = Adw.PreferencesPage()
        c.set_content(p)
        g = Adw.PreferencesGroup(title="Credentials")
        p.add(g)
        self.ent = Adw.PasswordEntryRow(title=vocab.text("login_key_row"))
        vocab.attach(self.ent, "login_key_row")
        g.add(self.ent)
        self.pw_ent = Adw.PasswordEntryRow(title=vocab.text("login_pw_row"))
        vocab.attach(self.pw_ent, "login_pw_row")
        g.add(self.pw_ent)
        bg = Adw.PreferencesGroup()
        p.add(bg)
        self.error_label = Gtk.Label(label="", css_classes=["error-label"])
        bg.add(self.error_label)
        b = Gtk.Button(label="Login", css_classes=["pill", "suggested-action"])
        b.connect("clicked", self.on_login)
        bg.add(b)

    def on_login(self, b):
        try:
            h = resolve_login_input(self.ent.get_text(), self.pw_ent.get_text())
        except ValueError:
            self.error_label.set_text(
                "Could not decrypt — wrong password or corrupt key."
            )
            return
        if h and nostr_utils.get_public_key(h):
            # multi-account-switching-v1 §E: keys live in per-account slots
            # — the registry drives startup auto-unlock and the switcher.
            # A failed keyring save must NOT silently log in — the session
            # would work once and evaporate on restart (Librem 5 field bug:
            # "user interaction failed" from gnome-keyring was ignored).
            pub = nostr_utils.get_public_key(h)
            if not KeyManager.save_key_for(pub, h):
                self.error_label.set_text("Keyring save failed — key not persisted.")
                return
            self.client.set_keys(pub, h)
            self.client.fetch_user_relays()
            self.client.fetch_own_mute_list()
            self.client.fetch_contacts()
            p = self.get_transient_for()
            if p and hasattr(p, "perform_login"):
                p.perform_login(h)
            self.close()


class ExportKeyDialog(Adw.Window):
    """Produce an NIP-49 ncryptsec backup of the keyring-stored key (P1 #14).

    Closes the loop for users who logged in before the wizard existed: the
    at-rest libsecret key is wrapped with a user password and shown for
    copying. The plaintext key is never written to disk here."""

    def __init__(self, parent):
        super().__init__()
        self.set_transient_for(parent)
        self.set_modal(True)
        self.set_title("Back Up Key (Encrypted)")
        self.set_default_size(450, 360)
        tb = Adw.ToolbarView()
        self.set_content(tb)
        tb.add_top_bar(Adw.HeaderBar())
        page = Adw.PreferencesPage()
        # Scrollable: on a portrait phone the wrapped blob + buttons exceed
        # the screen height; without this the Copy button is unreachable.
        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.set_child(page)
        tb.set_content(scroll)
        g = Adw.PreferencesGroup(title="Choose a backup password")
        page.add(g)
        self.pw1 = Adw.PasswordEntryRow(title="Password")
        self.pw2 = Adw.PasswordEntryRow(title="Repeat password")
        g.add(self.pw1)
        g.add(self.pw2)
        self.err = Gtk.Label(label="", css_classes=["error-label"])
        g.add(self.err)
        g2 = Adw.PreferencesGroup()
        page.add(g2)
        b = Gtk.Button(label="Encrypt", css_classes=["pill", "suggested-action"])
        b.connect("clicked", self.on_encrypt)
        g2.add(b)
        self.copy_btn = Gtk.Button(label="Copy to clipboard", visible=False)
        self.copy_btn.connect("clicked", self.on_copy)
        g2.add(self.copy_btn)
        # WORD_CHAR: the ncryptsec blob is one long token; WORD wrap would
        # never break it and the row overflows a portrait phone screen.
        self.result_label = Gtk.Label(
            label="",
            wrap=True,
            wrap_mode=Pango.WrapMode.WORD_CHAR,
            selectable=True,
            css_classes=["monospace"],
            xalign=0,
        )
        g2.add(self.result_label)

    def on_copy(self, btn):
        from gi.repository import Gdk

        display = Gdk.Display.get_default()
        if display:
            # Must use the display's default clipboard; constructing
            # Gdk.Clipboard(display) makes a fresh one nothing pastes from.
            # Gdk.Clipboard has NO set_text() in GTK4 (that was GTK3's
            # Gtk.Clipboard) — set_text raised AttributeError and the copy
            # silently did nothing. set_content is the GTK4 API (issue #33).
            display.get_clipboard().set_content(
                Gdk.ContentProvider.new_for_value(self.result_label.get_text())
            )
        btn.set_label("Copied!")

    def on_encrypt(self, btn):
        p1 = self.pw1.get_text()
        if len(p1) < 8 or p1 != self.pw2.get_text():
            self.err.set_text("Use at least 8 characters, entered identically.")
            return
        # Keyring read + scrypt are both blocking (D-Bus round trip + a
        # deliberately slow KDF): run off the main thread so the dialog
        # never freezes (same class of bug as the settings-open hang).
        btn.set_sensitive(False)
        btn.set_label("Encrypting…")

        def work():
            from gnostr.key_manager import KeyManager
            from gnostr.nip49 import nip49_encrypt

            try:
                # nosemgrep: gnostr-key-plaintext-sink -- NIP-49 backup export; encrypted before write (t_93c7f800)
                nsec_hex = KeyManager.load_key()
                return nip49_encrypt(nsec_hex, p1) if nsec_hex else None
            except Exception:
                return None

        from gi.repository import GLib

        def done(result):
            btn.set_sensitive(True)
            btn.set_label("Encrypt")
            if not result:
                self.err.set_text("No key in the keyring.")
                return
            self.result_label.set_text(result)
            self.copy_btn.set_visible(True)
            # Key-health (P3 #16): producing the backup artifact counts as a
            # verified backup — Settings shows this timestamp.
            from gnostr import key_health

            key_health.mark_backup_verified()

        from gnostr.key_manager import run_off_main

        run_off_main(work, done)


class ComposeWindow(Adw.Window):
    def __init__(self, parent, on_post_callback):
        super().__init__()
        self.set_transient_for(parent)
        self.set_modal(True)
        self.set_default_size(500, 300)
        self.set_title("New Post")

        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        self.set_content(box)

        # Header bar for the window
        hb = Adw.HeaderBar()
        box.append(hb)

        # Rich composer: markdown-lite marker bar (bold/italic/code/link) +
        # media attach (imeta), scope: editor-gtk-scope (rich editor spec)
        from gnostr.ui.compose_box import RichComposeBox

        parent_window = self.get_transient_for()
        sign_fn = None
        client = getattr(parent_window, "client", None) if parent_window else None
        if client is not None and hasattr(client, "_sign"):
            sign_fn = client._sign
        self.compose = RichComposeBox(placeholder="What's happening?", sign_fn=sign_fn)
        self.text_view = self.compose.text_view
        box.append(self.compose)

        # Footer button
        btn_post = Gtk.Button(label="Post", css_classes=["pill", "suggested-action"])
        btn_post.set_halign(Gtk.Align.END)
        btn_post.connect("clicked", self.on_post_clicked)
        box.append(btn_post)

        self.on_post_callback = on_post_callback
        self.compose.grab_focus()

    def on_post_clicked(self, b):
        text = self.compose.get_text()
        if text.strip():
            self.on_post_callback(text, list(self.compose.media_tags))
            self.close()


class EditProfileDialog(Adw.Window):
    """Edit + publish the user's own kind-0 profile metadata (NIP-01/NIP-24).

    Fields: name, display_name, about, picture, banner, website, nip05, lud16.
    On save, builds a metadata dict and calls client.publish_profile(), which
    signs + publishes the kind-0 event and persists locally."""

    def __init__(self, client, parent, profile=None):
        super().__init__()
        self.client = client
        self.set_transient_for(parent)
        self.set_modal(True)
        self.set_default_size(520, 620)
        self.set_title("Edit Profile")
        prof = profile or {}

        c = Adw.ToolbarView()
        self.set_content(c)
        c.add_top_bar(Adw.HeaderBar())
        p = Adw.PreferencesPage()
        c.set_content(p)

        g = Adw.PreferencesGroup(title="Identity")
        p.add(g)
        self.ent_name = self._entry_row(g, "Name", prof.get("name", ""))
        self.ent_display = self._entry_row(
            g, "Display Name", prof.get("display_name", "")
        )
        self.ent_about = self._entry_row(g, "About / Bio", prof.get("about", ""))

        g2 = Adw.PreferencesGroup(title="Media")
        p.add(g2)
        self.ent_picture = self._entry_row(
            g2, "Profile Picture URL", prof.get("picture", "")
        )
        # GNOSTR-FILES: one-flow avatar. Upload a local picture to the
        # NIP-96 file server and the returned URL lands in this field —
        # a new account never needs to know what a media host is.
        pic_btn = Gtk.Button(label="Upload…")
        pic_btn.set_valign(Gtk.Align.CENTER)
        pic_btn.set_tooltip_text("Upload a picture and fill this field with its URL")
        pic_btn.connect("clicked", self.on_upload_picture)
        # GTK >= 4.24 (Librem 5 flatpak runtime) parents add_suffix() children
        # to an internal box, so the entry's immediate parent is not the row.
        # Walking up is the version-proof way to reach it; the old
        # get_parent() shortcut crashed _finish() for every new account
        # ('Box' object has no attribute 'add_suffix', device evidence
        # t_c220a706).
        pic_row = self.ent_picture.get_parent()
        while pic_row is not None and not isinstance(pic_row, Adw.ActionRow):
            pic_row = pic_row.get_parent()
        if pic_row is not None:
            pic_row.add_suffix(pic_btn)
        self._pic_chooser = None  # keep alive until response (compose_box)
        self._pic_uploading = False
        self.ent_banner = self._entry_row(g2, "Banner URL", prof.get("banner", ""))

        g3 = Adw.PreferencesGroup(title="Links &amp; Verification")
        p.add(g3)
        self.ent_website = self._entry_row(g3, "Website", prof.get("website", ""))
        self.ent_nip05 = self._entry_row(
            g3, "NIP-05 Identifier (user@domain)", prof.get("nip05", "")
        )
        self.ent_lud16 = self._entry_row(
            g3, "Lightning Address (user@domain)", prof.get("lud16", "")
        )

        bg = Adw.PreferencesGroup()
        p.add(bg)
        b = Gtk.Button(label="Save Profile", css_classes=["pill", "suggested-action"])
        b.connect("clicked", self.on_save)
        bg.add(b)

    def _entry_row(self, group, title, value):
        row = Adw.ActionRow(title=title)
        entry = Gtk.Entry(text=value)
        entry.set_hexpand(True)
        row.add_suffix(entry)
        group.add(row)
        return entry

    def on_save(self, b):
        metadata = {
            "name": self.ent_name.get_text().strip(),
            "display_name": self.ent_display.get_text().strip(),
            "about": self.ent_about.get_text().strip(),
            "picture": self.ent_picture.get_text().strip(),
            "banner": self.ent_banner.get_text().strip(),
            "website": self.ent_website.get_text().strip(),
            "nip05": self.ent_nip05.get_text().strip(),
            "lud16": self.ent_lud16.get_text().strip(),
        }
        # Drop empty fields so we don't publish blank metadata
        metadata = {k: v for k, v in metadata.items() if v}
        if self.client.publish_profile(metadata):
            self.close()
        else:
            self.add_toast(Adw.Toast(title="No private key loaded — cannot publish"))

    # -- avatar upload (GNOSTR-FILES) ----------------------------------------

    def on_upload_picture(self, _btn):
        if self._pic_uploading:
            return
        parent = self.get_root()
        chooser = Gtk.FileChooserNative.new(
            "Upload profile picture",
            parent if isinstance(parent, Gtk.Window) else None,
            Gtk.FileChooserAction.OPEN,
            "_Upload",
            "_Cancel",
        )
        img = Gtk.FileFilter()
        img.set_name("Images")
        for m in ("image/png", "image/jpeg", "image/gif", "image/webp"):
            img.add_mime_type(m)
        chooser.add_filter(img)
        chooser.connect("response", self._on_picture_chooser)
        self._pic_chooser = chooser  # keep alive until response
        chooser.show()

    def _on_picture_chooser(self, chooser, response):
        path = None
        if response == Gtk.ResponseType.ACCEPT:
            f = chooser.get_file()
            path = f.get_path() if f else None
        chooser.destroy()
        self._pic_chooser = None
        if not path:
            return
        sign_fn = getattr(self.client, "_sign", None)
        if sign_fn is None:
            self.add_toast(
                Adw.Toast(title="No private key loaded — cannot sign the upload")
            )
            return
        from . import nip96, uploader

        server = uploader.settings_get("nip96-server-url", nip96.DEFAULT_SERVER)
        cap_mb = uploader.settings_get("upload-max-mb", uploader.DEFAULT_MAX_MB)
        self._pic_uploading = True

        def worker():
            try:
                entry = nip96.upload_file(
                    server,
                    path,
                    sign_fn,
                    max_bytes=(cap_mb * 1024 * 1024) if cap_mb else None,
                )
            except Exception as exc:  # Nip96Error messages are already user-showable
                GLib.idle_add(self._picture_uploaded, None, str(exc))
                return
            GLib.idle_add(self._picture_uploaded, entry, None)

        threading.Thread(target=worker, daemon=True).start()

    def _picture_uploaded(self, entry, error):
        self._pic_uploading = False
        if error or not entry:
            self.add_toast(Adw.Toast(title=f"Upload failed: {error}"))
            return
        self.ent_picture.set_text(entry.get("url", ""))
        self.add_toast(
            Adw.Toast(title="Picture uploaded — press Save Profile to publish it")
        )


class SearchDialog(Adw.Window):
    """Search (GNOSTR-SEARCH2 §2.1 classifier): npub/nprofile opens the
    profile directly; note-id / naddr / bare-64-hex run point lookups (a
    single hit opens straight away); any other text is a NIP-50 query routed
    to search-role relays ONLY (client.search_text). With no search-role
    relay connected the dialog says so inline and points at Settings →
    Relays instead of pretending the search happened. Result rows carry the
    §3.3 highlight markup and §3.2 profile enrichment; a low-precision relay
    is flagged in the status line (§5.2)."""

    def __init__(self, main_window):
        super().__init__()
        self.main_window = main_window
        self.client = main_window.client
        self._active_qid = None
        self._tokens = []
        self._lookup = False
        self.set_transient_for(main_window)
        self.set_modal(True)
        self.set_default_size(480, 420)
        self.set_title("Search")

        c = Adw.ToolbarView()
        self.set_content(c)
        c.add_top_bar(Adw.HeaderBar())

        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        c.set_content(box)

        lbl = Gtk.Label(
            label=vocab.text("search_subtitle"),
            xalign=0,
            css_classes=["caption", "dim-label"],
        )
        box.append(lbl)

        self.entry = Gtk.Entry(placeholder_text=vocab.text("search_placeholder"))
        vocab.attach(lbl, "search_subtitle")
        vocab.attach(self.entry, "search_placeholder")
        self.entry.set_hexpand(True)
        self.entry.connect("activate", self.on_search)
        box.append(self.entry)

        btn = Gtk.Button(label="Search", css_classes=["pill", "suggested-action"])
        btn.set_halign(Gtk.Align.END)
        btn.connect("clicked", self.on_search)
        box.append(btn)

        # Status/hint line: 'Searching…', 'No search relays configured…',
        # 'No matches.' — one label, reused (plain strings like the role
        # switches; adding a glossary key here would orphan copy).
        self.status = Gtk.Label(label="", xalign=0, css_classes=["dim-label"])
        self.status.set_visible(False)
        self.status.set_wrap(True)
        self.status.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.status.add_css_class("caption")
        box.append(self.status)

        # Results: one Gtk.ListBoxRow per matching note — author name (bold)
        # over a highlighted preview line (markup needs a real Gtk.Label;
        # Adw.ActionRow's subtitle cannot carry the §3.3 <b> spans). Tapping
        # a row closes the dialog and opens the thread/profile.
        self.results_list = Gtk.ListBox()
        self.results_list.add_css_class("boxed-list")
        self.results_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.results_list.connect("row-activated", self._on_row_activated)
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sw.set_vexpand(True)
        sw.set_child(self.results_list)
        box.append(sw)

        # Connect once per dialog; results are filtered by query id so an
        # older search's late arrival cannot overwrite a newer one.
        self.client.connect("note-search-results", self._on_search_results)
        # §3.2: batch-enriched profiles land here and refresh row titles.
        self.client.connect("profile-updated", self._on_profile_updated)

    def on_search(self, *a):
        text = self.entry.get_text().strip()
        if not text:
            return
        cls = search_core.classify_query(text)
        self._active_qid = None
        self._clear_results()
        self._lookup = cls["mode"] != "text"
        self._tokens = search_core.tokenize_query(cls.get("query") or text)
        if cls["mode"] == "person":
            self.main_window.show_profile(cls["hex"])
            self.close()
            return
        if cls["mode"] == "text":
            # nsec / nostr: URIs still resolve to a profile (pre-SEARCH2
            # behavior; the classifier only owns the §2.1 table shapes).
            from gnostr.nostr_utils import resolve_profile_identifier

            pubkey = resolve_profile_identifier(text)
            if pubkey:
                self.main_window.show_profile(pubkey)
                self.close()
                return
            qid = self.client.search_text(text)
        else:
            stages, sequential = search_core.lookup_stages(cls)
            qid = self.client.search_lookup(stages, sequential)
        if qid is None:
            self.status.set_text(
                "No search relays configured. Turn on the Search role for a "
                "relay in Settings → Relays, or add a suggested search relay "
                "there (wss://relay.ditto.pub, wss://search.nos.today)."
            )
            self.status.set_visible(True)
            return
        self._active_qid = str(qid)
        self.status.set_text("Searching…")
        self.status.set_visible(True)

    def _clear_results(self):
        row = self.results_list.get_first_child()
        while row is not None:
            self.results_list.remove(row)
            row = self.results_list.get_first_child()

    def _on_search_results(self, _client, qid, events_json):
        if qid != self._active_qid:
            return
        self._active_qid = None
        import json

        try:
            events = json.loads(events_json)
        except Exception:
            events = []
        if self._lookup and len(events) == 1:
            # §2.1: a point lookup that found its one target opens straight
            # in — no list of one.
            ev = events[0]
            self.close()
            if ev.get("kind") == 0:
                self.main_window.show_profile(ev.get("pubkey", ""))
            else:
                self._open_result(None, ev)
            return
        self._clear_results()
        if not events:
            self.status.set_text("No matches.")
            return
        self.status.set_text(f"{len(events)} result(s)")
        report = getattr(self.client, "search_quality_report", None) or {}
        low = [u for u, r in report.items() if r.get("low_precision")]
        if low:
            self.status.set_text(
                f"{len(events)} result(s) — "
                + ", ".join(low)
                + " returned many non-matching results"
            )
        for ev in events:
            if not isinstance(ev, dict):
                continue
            row = Gtk.ListBoxRow()
            vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            vbox.set_margin_top(8)
            vbox.set_margin_bottom(8)
            vbox.set_margin_start(12)
            vbox.set_margin_end(12)
            title = Gtk.Label(xalign=0)
            title.set_markup(
                "<b>"
                + search_core.xml_escape(self._author_label(ev.get("pubkey", "")))
                + "</b>"
            )
            title.add_css_class("heading")
            preview = Gtk.Label(xalign=0)
            # single-line ellipsized preview (set_lines(1) keeps the relay-log
            # wrap tripwire in test_relay_log_wrap green: no set_ellipsize)
            preview.set_wrap(True)
            preview.set_lines(1)
            preview.set_max_width_chars(60)
            preview.add_css_class("dim-label")
            preview.add_css_class("caption")
            preview.set_markup(search_core.preview_markup(ev, self._tokens))
            vbox.append(title)
            vbox.append(preview)
            row._gnostr_ev = ev
            row._gnostr_title = title
            row.set_activatable(True)
            row.append(vbox)
            self.results_list.append(row)
        # §3.2: fill in authors we have no local profile for (one batch
        # kind-0 REQ; rows refresh on 'profile-updated').
        try:
            missing = search_core.authors_to_enrich(events, self.main_window.db)
            if missing:
                self.client.fetch_profiles_batch(missing)
        except Exception:
            pass

    def _on_row_activated(self, _listbox, row):
        ev = getattr(row, "_gnostr_ev", None)
        if ev is not None:
            self._open_result(None, ev)

    def _on_profile_updated(self, _client, pubkey):
        # §3.2: an enriched profile landed — refresh placeholder titles of
        # the rows carrying this author.
        row = self.results_list.get_first_child()
        while row is not None:
            ev = getattr(row, "_gnostr_ev", None)
            if ev is not None and ev.get("pubkey") == pubkey:
                try:
                    row._gnostr_title.set_markup(
                        "<b>"
                        + search_core.xml_escape(
                            self._author_label(ev.get("pubkey", ""))
                        )
                        + "</b>"
                    )
                except Exception:
                    pass
            row = row.get_next_sibling()

    def _author_label(self, pubkey):
        """Display name when the profile metadata is already known, npub
        prefix otherwise (no network chase from a search row)."""
        if not pubkey:
            return "unknown"
        try:
            meta = self.main_window.db.get_profile(pubkey)
            name = (meta or {}).get("name") or (meta or {}).get("display_name")
            if name:
                return name
        except Exception:
            pass
        from gnostr.packs import shortened_handle

        return shortened_handle(pubkey) or pubkey[:12] + "…"

    def _open_result(self, _row, ev):
        mw = self.main_window
        self.close()
        if ev.get("kind") == 0:
            mw.show_profile(ev.get("pubkey", ""))
            return
        mw.show_thread(
            ev.get("id", ""),
            ev.get("pubkey", ""),
            ev.get("content", ""),
            ev.get("tags", []),
        )


try:  # QR rendering for the bunker connect dialog (pure-python wheel)
    import segno
except ImportError:  # pragma: no cover — flatpak ships segno; degraded UX only
    segno = None


class ConnectSignerWindow(Adw.Window):
    """NIP-46 'log in with a bunker' connect dialog (spec P2, issue #15).

    Paste a bunker:// URI (or scan the QR with the signer app — the QR encodes
    the SAME URI for signer apps that scan rather than paste). The handshake
    runs on a worker thread so the UI never blocks on the relay round-trip;
    on success the session is saved to libsecret and MainWindow switches to
    the app view through the bunker backend.
    """

    def __init__(self, client, main_window):
        super().__init__()
        self.client = client
        self.main_window = main_window
        self._busy = False
        self.set_title("Connect Signer")
        self.set_default_size(420, 560)
        self.set_transient_for(main_window)
        self.set_modal(True)

        toolbar = Adw.ToolbarView()
        self.set_content(toolbar)
        toolbar.add_top_bar(Adw.HeaderBar())

        page = Adw.PreferencesPage()
        toolbar.set_content(page)

        g = Adw.PreferencesGroup(
            title="Bunker URI",
            description="Paste the bunker:// URI from your remote signer (Amber, nsec.app, …)",
        )
        page.add(g)
        self.ent = Adw.EntryRow(title="bunker://…")
        self.ent.connect("changed", self._on_uri_changed)
        g.add(self.ent)

        # QR of the URI so a phone signer can scan it instead of typing.
        self.qr_area = Gtk.DrawingArea()
        self.qr_area.set_size_request(220, 220)
        self.qr_area.set_visible(False)
        self.qr_area.set_halign(Gtk.Align.CENTER)
        # GTK4 has no "draw" SIGNAL (connect("draw") raises TypeError on the
        # Librem 5 runtime); set_draw_func is the only DrawingArea paint path.
        self.qr_area.set_draw_func(self._draw_qr)
        self._qr_matrix = None
        qr_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        qr_box.append(self.qr_area)
        if segno is None:
            qr_box.append(
                Gtk.Label(
                    label="QR unavailable (segno not installed)",
                    css_classes=["dim-label"],
                )
            )
        g.add(qr_box)

        bg = Adw.PreferencesGroup()
        page.add(bg)
        self.error_label = Gtk.Label(label="", css_classes=["error-label"], wrap=True)
        bg.add(self.error_label)
        self.connect_btn = Gtk.Button(
            label="Connect", css_classes=["pill", "suggested-action"]
        )
        self.connect_btn.connect("clicked", self.on_connect)
        bg.add(self.connect_btn)

    def _on_uri_changed(self, *_):
        self._qr_matrix = None
        self.qr_area.set_visible(False)
        if segno is None:
            return
        try:
            qr = segno.make(self.ent.get_text().strip(), error="M")
            matrix = qr.matrix() if callable(qr.matrix) else qr.matrix
        except Exception:
            matrix = None
        if matrix:
            self._qr_matrix = matrix
            self.qr_area.set_visible(True)
            self.qr_area.queue_draw()

    def _draw_qr(self, _area, cr, width, height):
        """Render the segno boolean matrix with the cairo context GTK hands us
        (no cairo import needed — only the passed context is used)."""
        m = self._qr_matrix
        if not m:
            return False
        n = len(m)
        side = min(width, height)
        cell = max(1, side // (n + 2))  # quiet zone of 1 cell
        ox = (width - cell * n) // 2
        oy = (height - cell * n) // 2
        cr.set_source_rgb(1, 1, 1)
        cr.rectangle(0, 0, width, height)
        cr.fill()
        cr.set_source_rgb(0, 0, 0)
        for y, row in enumerate(m):
            for x, dark in enumerate(row):
                if dark:
                    cr.rectangle(ox + x * cell, oy + y * cell, cell, cell)
        cr.fill()
        return False

    def on_connect(self, _btn):
        if self._busy:
            return
        uri = self.ent.get_text().strip()
        self._busy = True
        self.connect_btn.set_sensitive(False)
        self.error_label.set_text("")

        def _worker():
            from gnostr.signer import new_bunker_backend, session_blob

            try:
                backend = new_bunker_backend(
                    self.client,
                    uri,
                    on_sign_request=self.main_window.confirm_sign_request,
                )
            except Exception as e:
                from gi.repository import GLib

                GLib.idle_add(self._fail, str(e))
                return
            from gnostr.key_manager import BunkerSessionManager

            ok = BunkerSessionManager.save_session(session_blob(backend))
            from gi.repository import GLib

            GLib.idle_add(self._succeed, backend, ok)

        import threading

        threading.Thread(target=_worker, daemon=True).start()

    def _fail(self, msg):
        self._busy = False
        self.connect_btn.set_sensitive(True)
        self.error_label.set_text(f"Connect failed: {msg}")
        return False

    def _succeed(self, backend, saved):
        self._busy = False
        self.main_window.perform_bunker_login(backend, session_saved=saved)
        self.close()
        return False
