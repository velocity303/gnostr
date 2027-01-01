"""Vocabulary layer (NIPW-UA pick 1: friendly nouns + Advanced toggle).

Brainstorm: ~/Briefcase/nostr-watch/brainstorms/2026-12-03-universal-appeal.md
§3 (glossary) + §5 criterion 1-6. Gitea issue #22.

Design (locked by the orchestrator card t_c22636df):
  - relay      -> "sync server" (desktop) / "server" (mobile)
  - npub       -> handle
  - nsec       -> recovery key
  - ncryptsec  -> recovery key + password
  - zap        -> Support
  - Relay Activity -> Sync log
  - Every renamed surface keeps its technical name reachable: tooltips/
    Details in friendly mode; in technical mode nothing changes at all
    (byte-identical to the pre-vocab strings — existing users' flows).
  - One switch: GSettings `show-technical-names`, default ON on desktop,
    OFF on mobile (applied once per install via `vocab-defaults-applied`).
  - Pure rename: NO wire/protocol change. The glossary lives ONLY here;
    wire modules (client.py, database.py, nostr_utils, nip*, zaps/,
    service/, groups.py) must never import this module. Wire event kinds,
    NIP numbers, filters, URLs, GSettings key names and DB tables are the
    untouched contract — tests/test_vocab_layer.py asserts that isolation.

Tooltip-surface convention: when a surface IS itself a tooltip, the
friendly copy may name the technical term in parentheses, e.g.
"Copy handle (npub)". Toasts can't carry tooltips; their technical names
live in the Sync log / Settings glossary (documented in docs/glossary.md).

Dev/test override: GNOSTR_VOCAB=friendly|technical forces the mode without
a settings schema (same hard-fallback philosophy as proxy_settings.py).
"""

import os

APP_ID = "tech.livingonlinux.gnostr"

# GSettings keys added by this layer (must match gschema.xml).
_VOCAB_KEYS = {
    "show-technical-names": "b",
    "vocab-defaults-applied": "i",
}
_DEFAULTS = {
    "show-technical-names": True,  # desktop-on default (brainstorm §3.1)
    "vocab-defaults-applied": 0,
}

# Form factor is reported once by MainWindow.detect_display_metrics().
_FORM_FACTOR = "desktop"

# Process-local fallback when no settings schema exists (dev run):
# None = not yet resolved, otherwise the effective boolean.
_SESSION_SHOW = None


def _settings():
    """Gio.Settings for the app schema, or None when unavailable (dev run,
    unpackaged tree, missing compiled schema) — same contract as
    proxy_settings._settings()."""
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio

        # Missing-schema probe before Settings.new (fatal GLib abort, not a
        # catchable exception) — house rule from a599b57 / util/collapse.
        source = Gio.SettingsSchemaSource.get_default()
        if source is None or source.lookup(APP_ID, True) is None:
            return None
        return Gio.Settings.new(APP_ID)
    except Exception:
        return None


def vocab_get(key, fallback=None):
    if fallback is None:
        fallback = _DEFAULTS[key]
    else:
        _VOCAB_KEYS[key]  # KeyError guard for unknown keys
    s = _settings()
    if s is None:
        return fallback
    try:
        kind = _VOCAB_KEYS[key]
        if kind == "b":
            return s.get_boolean(key)
        if kind == "i":
            return s.get_int(key)
        return s.get_string(key) or fallback
    except Exception:
        return fallback


def vocab_set(key, value):
    """GSettings write with hard fallback: False means 'not persisted' so
    the UI can report it (same contract as proxy_settings.proxy_set)."""
    _VOCAB_KEYS[key]  # KeyError guard for unknown keys
    s = _settings()
    if s is None:
        return False
    try:
        kind = _VOCAB_KEYS[key]
        if kind == "b":
            s.set_boolean(key, bool(value))
        elif kind == "i":
            s.set_int(key, int(value))
        else:
            s.set_string(key, str(value))
        return True
    except Exception:
        return False


def show_technical_names():
    """True (default) = today's strings untouched. False = friendly nouns."""
    env = os.environ.get("GNOSTR_VOCAB", "").strip().lower()
    if env in ("friendly", "technical"):
        return env == "technical"
    s = _settings()
    if s is not None:
        try:
            return bool(s.get_boolean("show-technical-names"))
        except Exception:
            pass
    if _SESSION_SHOW is not None:
        return _SESSION_SHOW
    return True


def friendly_mode():
    return not show_technical_names()


def form_factor():
    return _FORM_FACTOR


def set_form_factor(is_phone):
    global _FORM_FACTOR
    _FORM_FACTOR = "mobile" if is_phone else "desktop"


def ensure_defaults(is_phone):
    """First-run form-factor defaults (brainstorm §3.1 + #22 decision):
    desktop ON, mobile OFF — applied exactly ONCE per install. A user who
    already flipped `show-technical-names` keeps their choice forever.

    Called from MainWindow.detect_display_metrics() (the existing phone
    discriminator: monitor width < 600 = phosh phone). Without a settings
    schema (dev run) the choice still applies for the whole process."""
    global _SESSION_SHOW
    set_form_factor(is_phone)
    s = _settings()
    if s is not None:
        try:
            if s.get_int("vocab-defaults-applied") == 0:
                if is_phone:
                    s.set_boolean("show-technical-names", False)
                s.set_int("vocab-defaults-applied", 1)
            return
        except Exception:
            pass
    if _SESSION_SHOW is None:
        _SESSION_SHOW = not is_phone


# --------------------------------------------------------------------------
# The glossary. Each entry:
#   technical : the EXACT current string (baselined from main@f74e547 via
#               tools/vocab_inventory.py -> docs/vocab-baseline.json)
#   desktop   : friendly copy on desktop    mobile : friendly copy on phone
#               (mobile omitted -> falls back to desktop copy)
#   tip       : tooltip text attached in friendly mode ONLY on surfaces
#               that carry no technical name of their own (None otherwise)
#   surface   : what kind of string this is (label | toast | tooltip |
#               placeholder | status | description) — the test's banned-
#               token scan exempts `tooltip` surfaces only.
# Format placeholders use {name} (e.g. {url}, {n}, {state}, {relay}).
# --------------------------------------------------------------------------

GLOSSARY = {
    # ---- Settings -> Relays page ------------------------------------------
    "relays_page_title": {
        "technical": "Relays",
        "desktop": "Sync servers",
        "mobile": "Servers",
        "tip": "Relays — wss:// servers that store and fan out your posts",
        "surface": "label",
    },
    # ---- Settings -> Relays & sync page (settings-ux-v1 §3 page 3) --------
    # Page title only (plain-text render: AdwViewSwitcher button +
    # AdwWindowTitle); the Relays GROUP inside keeps relays_page_title.
    # Friendly forms follow the relays_page_title vocabulary ("sync server"
    # desktop / "server" phone) — the vocab-layer contract bans protocol
    # tokens in friendly copy outside a parenthetical.
    "relays_sync_page_title": {
        "technical": "Relays & sync",
        "desktop": "Sync & servers",
        "mobile": "Servers",
        "tip": "Servers and sync — import from your profile, relay activity",
        "surface": "label",
    },
    "add_relay_row": {
        "technical": "Add New Relay",
        "desktop": "Add new sync server",
        "mobile": "Add new server",
        "tip": "Add a relay — paste its wss:// address",
        "surface": "label",
    },
    "relay_activity_title": {
        "technical": "Relay Activity",
        "desktop": "Sync log",
        "tip": "Relay Activity — raw connect/publish log (wss:// addresses)",
        "surface": "label",
    },
    "no_relay_activity": {
        "technical": "No relay activity yet",
        "desktop": "No sync activity yet",
        "surface": "status",
    },
    "relay_off_desc": {
        "technical": "Off parks the relay: kept, never connected",
        "desktop": "Off parks the sync server: kept, never connected",
        "mobile": "Off parks the server: kept, never connected",
        "surface": "description",
    },
    # ---- Settings -> Relays page: sync confidence (RELAYCFG-R5) -----------
    "relay_sync_status_synced": {
        "technical": "Relay list synced · published {ago}",
        "desktop": "Sync server list synced · published {ago}",
        "mobile": "Server list synced · published {ago}",
        "tip": "Relay list synced — your kind-10002 was accepted by a relay",
        "surface": "status",
    },
    "relay_sync_status_pending": {
        "technical": "Publish pending (offline)",
        "desktop": "Publish pending (offline)",
        "mobile": "Publish pending (offline)",
        "tip": "Your list edit is queued on this device and will publish when a relay is reachable",
        "surface": "status",
    },
    "relay_sync_status_syncing": {
        "technical": "Syncing…",
        "desktop": "Syncing…",
        "mobile": "Syncing…",
        "surface": "status",
    },
    "relay_sync_status_conflicts": {
        "technical": "{n} conflicts — review below",
        "desktop": "{n} conflicts — review below",
        "mobile": "{n} conflicts — review below",
        "tip": "Another device changed the same relays differently — choose per relay",
        "surface": "status",
    },
    "relay_conflict_section_title": {
        "technical": "Sync conflicts",
        "desktop": "Sync conflicts",
        "mobile": "Sync conflicts",
        "surface": "label",
    },
    "relay_conflict_keep": {
        "technical": "Keep mine",
        "desktop": "Keep mine",
        "mobile": "Keep mine",
        "surface": "label",
    },
    "relay_conflict_accept": {
        "technical": "Accept relay",
        "desktop": "Accept server's copy",
        "mobile": "Accept server's copy",
        "surface": "label",
    },
    # ---- Settings -> Wallet page (zap -> Support) --------------------------
    "zap_budget_row": {
        "technical": "Monthly zap budget (sats)",
        "desktop": "Monthly support budget (sats)",
        "tip": "zaps — Lightning support payments (NIP-57)",
        "surface": "label",
    },
    "zaps_received_desc": {
        "technical": "Recent zaps to you (verified receipts only).",
        "desktop": "Recent support to you (verified receipts only).",
        "surface": "description",
    },
    "no_zaps_received": {
        "technical": "No zaps received yet",
        "desktop": "No support received yet",
        "surface": "label",
    },
    # ---- Settings -> Network page (Proxy / Tor / Trust Shield) ------------
    "tor_group_desc": {
        "technical": "Route relays, LNURL, and media through a local tor SOCKS5 proxy.",
        "desktop": "Route your sync servers, LNURL, and media through a local tor SOCKS5 proxy.",
        "mobile": "Route your servers, LNURL, and media through a local tor SOCKS5 proxy.",
        "surface": "description",
    },
    "proxy_group_desc": {
        "technical": "Route relays, lookups and media through a SOCKS5 proxy (e.g. tor).",
        "desktop": "Route your sync servers, lookups and media through a SOCKS5 proxy (e.g. tor).",
        "mobile": "Route your servers, lookups and media through a SOCKS5 proxy (e.g. tor).",
        "surface": "description",
    },
    "proxy_dns_subtitle": {
        "technical": "Required for .onion relays",
        "desktop": "Required for .onion sync servers",
        "mobile": "Required for .onion servers",
        "surface": "label",
    },
    "trust_provider_subtitle": {
        "technical": "npub… or wss:// relay URL (manual entry)",
        "desktop": "your handle… or a wss:// sync server URL (manual entry)",
        "mobile": "your handle… or a wss:// server URL (manual entry)",
        "tip": "npub… or wss:// relay URL (manual entry)",
        "surface": "label",
    },
    # ---- Settings actions / toasts ----------------------------------------
    "import_relays_toast": {
        "technical": "Requesting Relay List...",
        "desktop": "Requesting your sync server list...",
        "mobile": "Requesting your server list...",
        "surface": "toast",
    },
    "ws_refused_toast": {
        "technical": "{url} refused: ws:// is only allowed for .onion relays with the proxy enabled",
        "desktop": "{url} refused: ws:// is only allowed for .onion sync servers with the proxy enabled",
        "mobile": "{url} refused: ws:// is only allowed for .onion servers with the proxy enabled",
        "surface": "toast",
    },
    # ---- Login / search / derive (key vocabulary) --------------------------
    "login_key_row": {
        "technical": "Private Key",
        "desktop": "Recovery key",
        "tip": "nsec · ncryptsec · hex — a recovery key in one of its formats",
        "surface": "label",
    },
    "login_pw_row": {
        "technical": "Password (ncryptsec only)",
        "desktop": "Password (for a protected recovery key)",
        "tip": "ncryptsec — a recovery key encrypted with a password (NIP-49)",
        "surface": "label",
    },
    "search_subtitle": {
        "technical": "Paste an npub, nprofile, nsec, raw hex pubkey, or nostr: link",
        "desktop": "Paste a handle, a recovery key, or a nostr: link",
        "tip": "npub · nprofile · nsec · raw hex pubkey · nostr: link",
        "surface": "label",
    },
    "search_placeholder": {
        "technical": "npub1... / nprofile1... / hex",
        "desktop": "handle or key…",
        "tip": "npub1... / nprofile1... / hex",
        "surface": "placeholder",
    },
    "derive_warning": {
        # NIP-06's own copy rule stays visible in BOTH modes (brainstorm
        # pick 6): only the banned noun 'nsec' becomes 'recovery key'.
        "technical": "NIP-06 seed-phrase derivation is unrecommended for normal users — "
        "prefer a single nsec. Wallet-tree derivation confuses backup and "
        "recovery. Only continue if you know why you need it.",
        "desktop": "NIP-06 seed-phrase derivation is unrecommended for normal users — "
        "prefer a single recovery key. Wallet-tree derivation confuses backup and "
        "recovery. Only continue if you know why you need it.",
        "surface": "label",
    },
    # ---- Main window toasts ------------------------------------------------
    "follow_sync_toast": {
        "technical": "Follow Sync published — watch Relay Activity",
        "desktop": "Follow list saved — see the Sync log",
        "surface": "toast",
    },
    "tor_toast_conn": {
        "technical": "Tor connected — onion relays enabled",
        "desktop": "Tor connected — onion sync servers enabled",
        "mobile": "Tor connected — onion servers enabled",
        "surface": "toast",
    },
    "tor_toast_down": {
        "technical": "Tor proxy not reachable — {n} onion relay(s) inactive until Tor connects",
        "desktop": "Tor proxy not reachable — {n} onion sync server(s) inactive until Tor connects",
        "mobile": "Tor proxy not reachable — {n} onion server(s) inactive until Tor connects",
        "surface": "toast",
    },
    # ---- Sidebar -------------------------------------------------------------
    "net_status": {
        "technical": "Relays: {state}",
        "desktop": "Sync servers: {state} (Relays: {state})",
        "mobile": "Servers: {state}",
        "surface": "tooltip",  # the tooltip IS the surface; clean copy both modes
    },
    "tor_tip_down": {
        "technical": "Tor proxy not reachable — onion relays are inactive",
        "desktop": "Tor proxy not reachable — onion sync servers are inactive (onion relays)",
        "mobile": "Tor proxy not reachable — onion servers are inactive",
        "surface": "tooltip",
    },
    "tor_tip_off": {
        "technical": "Tor proxy is off — onion relays are inactive",
        "desktop": "Tor proxy is off — onion sync servers are inactive (onion relays)",
        "mobile": "Tor proxy is off — onion servers are inactive",
        "surface": "tooltip",
    },
    # ---- Profile view / follows lists ---------------------------------------
    "copy_npub_tip": {
        "technical": "Copy npub",
        "desktop": "Copy handle (npub)",
        "surface": "tooltip",
    },
    "copied_npub_toast": {
        "technical": "Copied npub",
        "desktop": "Copied your handle",
        "surface": "toast",
    },
    "zap_btn_label": {
        "technical": "Zap",
        "desktop": "Support",
        "tip": "Zap — send Lightning support (NIP-57)",
        "surface": "label",
    },
    "sync_follows_tip": {
        "technical": "Push follows to relays",
        "desktop": "Save my follow list (push follows to relays)",
        "surface": "tooltip",
    },
    "refresh_follows_tip": {
        "technical": "Fetch follows from relays",
        "desktop": "Update follow list (fetch follows from relays)",
        "surface": "tooltip",
    },
    # ---- Settings -> Community Shield (added by #77, renamed on top) --------
    "shield_coord_subtitle": {
        "technical": "30029:<npub or hex>:<set name>",
        "desktop": "30029:<handle (npub) or hex>:<set name>",
        "mobile": "30029:<handle (npub) or hex>:<set name>",
        "surface": "subtitle",
    },
    # ---- DM recipient picker -------------------------------------------------
    "dm_placeholder": {
        "technical": "Search follows, or paste npub / hex",
        "desktop": "Search follows, or paste a handle",
        "tip": "paste npub / hex",
        "surface": "placeholder",
    },
    "dm_empty_desc": {
        "technical": "Follow some people, or paste an npub above to start a conversation.",
        "desktop": "Follow some people, or paste a handle above to start a conversation.",
        "surface": "description",
    },
    # GNOSTR-NIP05-LOOKUP: recipient-view address resolution states.
    # The friendly forms carry no protocol vocabulary (failure_copy
    # doctrine); the technical forms name the protocol layer they failed at.
    "dm_nip05_lookup": {
        "technical": "Looking up {addr}…",
        "desktop": "Looking up {addr}…",
        "surface": "status",
    },
    "dm_nip05_notfound": {
        "technical": "Couldn't resolve {addr} — no nostr.json match, or the server refused the lookup.",
        "desktop": "Couldn't find {addr} — check the spelling, or paste their handle instead.",
        "surface": "status",
    },
    "dm_nip05_mismatch": {
        "technical": "Directory maps {addr} but that key does not list it — NIP-05 round-trip failed.",
        "desktop": "That account doesn't confirm {addr} — double-check the address with the person.",
        "surface": "status",
    },
    # ---- Onboarding (wrap page) ---------------------------------------------
    "onboarding_wrap_reco": {
        "technical": "Recommended: also encrypt your backup with a password "
        "(ncryptsec). The encrypted blob is what you store "
        "long-term.",
        "desktop": "Recommended: also protect your backup with a password — the "
        "protected recovery key + password is what you store "
        "long-term.",
        "tip": "ncryptsec — NIP-49: a recovery key encrypted with a password",
        "surface": "label",
    },
    # ---- Communities (groups) -------------------------------------------------
    "add_group_placeholder": {
        "technical": "Add group — naddr… or wss://relay group-id",
        "desktop": "Add group — paste a group link or a server + group id",
        "tip": "naddr… or wss://relay group-id",
        "surface": "placeholder",
    },
    "invalid_relay_hint": {
        "technical": "invalid relay hint: {relay}",
        "desktop": "invalid server hint: {relay}",
        "mobile": "invalid server hint: {relay}",
        "surface": "tooltip",
    },
    "not_valid_group_input": {
        "technical": "Not a valid naddr or relay + group id",
        "desktop": "Not a valid group link or server + group id",
        "surface": "toast",
    },
    "resolve_no_metadata": {
        "technical": "relay returned no group metadata",
        "desktop": "the sync server returned no group info",
        "mobile": "the server returned no group info",
        "surface": "status",
    },
    "resolve_deadline": {
        "technical": "group metadata not found on relay",
        "desktop": "group info not found on the sync server",
        "mobile": "group info not found on the server",
        "surface": "status",
    },
    "join_unconfirmed": {
        "technical": "Join not confirmed by relay — try again",
        "desktop": "Join not confirmed by the sync server — try again",
        "mobile": "Join not confirmed by the server — try again",
        "surface": "toast",
    },
    "leave_unconfirmed": {
        "technical": "Leave not confirmed by relay — try again",
        "desktop": "Leave not confirmed by the sync server — try again",
        "mobile": "Leave not confirmed by the server — try again",
        "surface": "toast",
    },
    "relay_refused_suffix": {
        "technical": "relay refused",
        "desktop": "the sync server refused",
        "mobile": "the server refused",
        "surface": "toast",  # embedded in f"Leave/Post rejected: ..."
    },
    "checking_relay": {
        "technical": "Checking relay…",
        "desktop": "Checking sync server…",
        "mobile": "Checking server…",
        "surface": "status",
    },
    "zapped_chip": {
        "technical": "⚡ zapped",
        "desktop": "⚡ supported",
        "surface": "label",
    },
    # ---- Long-form articles ---------------------------------------------------
    "zap_receipts_tip": {
        "technical": "Zap receipts",
        "desktop": "Support receipts (zaps)",
        "surface": "tooltip",
    },
    "zap_article_tip": {
        "technical": "Zap (1000 sats default)",
        "desktop": "Support (zap — 1000 sats default)",
        "surface": "tooltip",
    },
    "draft_fail_toast": {
        "technical": "Could not publish draft (relays unreachable)",
        "desktop": "Could not publish draft (sync servers unreachable)",
        "mobile": "Could not publish draft (servers unreachable)",
        "surface": "toast",
    },
    # ---- Settings window: Advanced group (the switch itself) ----------------
    "vocab_apply_toast": {
        "technical": "Vocabulary setting saved — applies on next launch",
        "desktop": "Vocabulary setting saved — applies on next launch",
        "surface": "toast",
    },
    # settings-ux-v1 §4/F7: advanced_group_title removed with the dissolved
    # Advanced group — its single row moved to the Display page
    # (show_technical_names_row keeps its key and wiring).
    "show_technical_names_row": {
        "technical": "Show technical names",
        "desktop": "Show technical names",
        "tip": "relay · npub · nsec · ncryptsec · zap — the protocol's own words",
        "surface": "label",
    },
    # ---- Find your people (nipw-find-your-people-v1) ------------------------
    "fyp_title": {
        "technical": "Find your people",
        "desktop": "Find your people",
        "surface": "label",
    },
    "fyp_share_group": {
        "technical": "Your npub share card",
        "desktop": "Your handle card",
        "tip": "npub — your public handle others scan or paste to add you",
        "surface": "label",
    },
    "fyp_handle_row": {
        "technical": "npub",
        "desktop": "handle",
        "surface": "label",
    },
    "fyp_copy_id": {
        "technical": "Copy full ID",
        "desktop": "Copy full ID",
        "surface": "label",
    },
    "fyp_fallback_row": {
        "technical": "Plain-text fallback (nostr:npub…)",
        "desktop": "Plain-text fallback",
        "tip": "nostr:npub… — for anyone without a camera: paste it to add you",
        "surface": "label",
    },
    "fyp_add_group": {
        "technical": "Add a friend",
        "desktop": "Add a friend",
        "surface": "label",
    },
    "fyp_add_placeholder": {
        "technical": "npub1… / nprofile1… / nostr: link",
        "desktop": "paste a handle",
        "tip": "npub1… / nprofile1… / nostr: link — or a scanned code",
        "surface": "placeholder",
    },
    "fyp_add_bad": {
        "technical": "Not a valid npub / nprofile / hex identifier",
        "desktop": "That doesn't look like a handle",
        "surface": "status",
    },
    "fyp_add_preview": {
        "technical": "Follow {name}?",
        "desktop": "Follow {name}?",
        "surface": "label",
    },
    "fyp_added": {
        "technical": "Added {name}",
        "desktop": "Added {name}",
        "surface": "toast",
    },
    "fyp_already": {
        "technical": "Already in your contacts",
        "desktop": "Already a friend",
        "surface": "toast",
    },
    "fyp_packs_group": {
        "technical": "Interest packs",
        "desktop": "Interest packs",
        "surface": "label",
    },
    "fyp_packs_load": {
        "technical": "Load packs",
        "desktop": "Load packs",
        "surface": "label",
    },
    "fyp_packs_loading": {
        "technical": "Loading packs…",
        "desktop": "Loading packs…",
        "surface": "status",
    },
    "fyp_packs_empty": {
        "technical": "No 39089 packs found on your relays yet",
        "desktop": "No packs found on your servers yet",
        "surface": "status",
    },
    "fyp_packs_failed": {
        "technical": "Couldn't load packs — check your relays and try again",
        "desktop": "Couldn't load packs — check your servers and try again",
        "surface": "status",
    },
    "fyp_pack_curated": {
        "technical": "Curated by {name}",
        "desktop": "Curated by {name}",
        "surface": "label",
    },
    "fyp_pack_naddr_row": {
        "technical": "Pack address (naddr)",
        "desktop": "Pack address",
        "tip": "naddr — the pack's shareable coordinate (kind:author:d-tag)",
        "surface": "label",
    },
    "fyp_pack_members": {
        "technical": "{n} accounts",
        "desktop": "{n} accounts",
        "surface": "label",
    },
    "fyp_pack_apply": {
        "technical": "Follow this pack",
        "desktop": "Follow this pack",
        "surface": "label",
    },
    "fyp_pack_remove": {
        "technical": "Remove pack",
        "desktop": "Remove pack",
        "surface": "label",
    },
    "fyp_pack_applied_toast": {
        "technical": "Following {n} new accounts",
        "desktop": "Following {n} new accounts",
        "surface": "toast",
    },
    "fyp_pack_removed_toast": {
        "technical": "Pack removed",
        "desktop": "Pack removed",
        "surface": "toast",
    },
    "fyp_pack_size": {
        "technical": "This pack follows {n} accounts — a big feed change",
        "desktop": "This pack follows {n} accounts — a big feed change",
        "surface": "description",
    },
    # --- mute-ux-v1 (spec mute-ux-v1 §6) ---------------------------------
    # One-tap mute + mute list manager. Friendly strings avoid the banned
    # nouns (relay/npub/zap) outside parentheses; 'mute' itself is allowed
    # (the spec's core verb — the spec's own example copy uses it).
    "mute_btn_label": {
        "technical": "Mute",
        "desktop": "Mute",
        "surface": "button",
    },
    "unmute_btn_label": {
        "technical": "Unmute",
        "desktop": "Unmute",
        "surface": "button",
    },
    "muted_toast": {
        "technical": "Muted {name}",
        "desktop": "Muted {name}",
        "surface": "toast",
    },
    "unmuted_toast": {
        "technical": "Unmuted {name}",
        "desktop": "Unmuted {name}",
        "surface": "toast",
    },
    "mute_undo_label": {
        "technical": "Undo",
        "desktop": "Undo",
        "surface": "button",
    },
    "cancel_btn_label": {
        "technical": "Cancel",
        "desktop": "Cancel",
        "surface": "button",
    },
    "muting_group_title": {
        "technical": "Muting",
        "desktop": "Muting",
        "surface": "label",
    },
    "muting_group_description": {
        "technical": "People you mute are hidden from your feeds and message "
        "list. Their posts never appear, even if a friend shares them.",
        "desktop": "People you mute are hidden from your feeds and message "
        "list. Their posts never appear, even if a friend shares them.",
        "surface": "label",
    },
    "muting_count_subtitle": {
        "technical": "{n} users muted",
        "desktop": "{n} users muted",
        "surface": "subtitle",
    },
    "muted_users_row_title": {
        "technical": "Muted users",
        "desktop": "Muted users",
        "surface": "label",
    },
    "muted_manage_button": {
        "technical": "Manage",
        "desktop": "Manage",
        "surface": "button",
    },
    "muted_empty_label": {
        "technical": "No one is muted yet. Open someone's profile and tap Mute.",
        "desktop": "No one is muted yet. Open someone's profile and tap Mute.",
        "surface": "label",
    },
    "unmute_all_label": {
        "technical": "Unmute all",
        "desktop": "Unmute all",
        "surface": "button",
    },
    "unmute_all_confirm_body": {
        "technical": "This removes all {n} muted users and publishes one "
        "updated mute list.",
        "desktop": "This removes all {n} muted users. You can mute them "
        "again one tap at a time.",
        "surface": "label",
    },
    "unmute_all_done_toast": {
        "technical": "All users unmuted",
        "desktop": "All users unmuted",
        "surface": "toast",
    },
    "mute_truncated_warning": {
        "technical": "List exceeds relay write caps — least-actionable "
        "entries dropped on publish",
        "desktop": "List exceeds sync server write caps — some entries were "
        "not sent",
        "mobile": "List is too long for the servers — some entries were not sent.",
        "surface": "label",
    },
    "mute_meta_muted_date": {
        "technical": "Muted {date}",
        "desktop": "Muted {date}",
        "surface": "subtitle",
    },
    "mute_meta_unknown_date": {
        "technical": "date unknown",
        "desktop": "date unknown",
        "surface": "subtitle",
    },
    "mute_meta_source_profile": {
        "technical": "from their profile",
        "desktop": "from their profile",
        "surface": "subtitle",
    },
    "mute_meta_source_manager": {
        "technical": "from the muted list",
        "desktop": "from the muted list",
        "surface": "subtitle",
    },
    "mute_meta_source_import": {
        "technical": "imported",
        "desktop": "imported",
        "surface": "subtitle",
    },
    # ---- Event inspector (GNOSTR-EVI "Explain this event") ------------------
    "explain_event_title": {
        "technical": "Explain this event",
        "desktop": "Explain this event",
        "surface": "label",
    },
    "copy_post_item": {
        "technical": "Copy post",
        "desktop": "Copy post",
        "surface": "label",
    },
    "copy_event_json_item": {
        "technical": "Copy event JSON",
        "desktop": "Copy post data",
        "surface": "label",
    },
}


def text(key, **fmt):
    """The mode-appropriate copy for a glossary key (with optional
    {placeholder} formatting). Technical mode returns the exact current
    string byte-for-byte."""
    e = GLOSSARY[key]
    if show_technical_names():
        s = e["technical"]
    else:
        s = e.get(_FORM_FACTOR) or e["desktop"]
    return s.format(**fmt) if fmt else s


def subtitle_markup(key):
    """Markup-escaped subtitle copy. Adw.ActionRow subtitles are parsed as
    Pango markup, so any glossary string containing <...> (e.g. the shield
    coordinate placeholders) must be escaped before it reaches one."""
    return text(key).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def tip(key):
    """Tooltip text for friendly mode; None in technical mode so the
    technical-mode widget tree stays byte-identical (no new tooltips)."""
    if show_technical_names():
        return None
    return GLOSSARY[key].get("tip")


def attach(widget, key):
    """Attach the technical-name tooltip in friendly mode only. Widgets
    without tooltip support degrade silently (mock test widgets)."""
    t = tip(key)
    if t is None:
        return
    try:
        widget.set_tooltip_text(t)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Kind / tag decoding for the "Explain this event" inspector (GNOSTR-EVI).
# Separate from GLOSSARY: these are data-driven lookups over wire values,
# not UI copy. They honor the same friendly/technical toggle as text():
# friendly strings carry no protocol jargon (relay/npub/nsec/zap live only
# in the technical column, which the inspector shows behind its Details
# drawer and in technical mode).
KIND_LABELS = {
    0: ("Profile info", "kind 0 (profile metadata)"),
    1: ("Text post", "kind 1 (short text note)"),
    2: ("Server note (obsolete)", "kind 2 (relay recommendations, obsolete)"),
    3: ("Contacts list", "kind 3 (contacts)"),
    4: ("Private post (obsolete)", "kind 4 (direct message, obsolete)"),
    5: ("Deletion request", "kind 5 (event deletion)"),
    6: ("Repost", "kind 6 (repost)"),
    7: ("Reaction", "kind 7 (reaction)"),
    8: ("Badge award", "kind 8 (badge award)"),
    9: ("Highlight", "kind 9 (highlight)"),
    13: ("Unlisted message receipt", "kind 13 (NIP-59 gift wrap receipt)"),
    1059: ("Unlisted message", "kind 1059 (NIP-59 gift wrap)"),
    2424: ("Sealed unlisted message", "kind 2424 (NIP-59 encrypted gift wrap)"),
    9734: ("Support request", "kind 9734 (zap request)"),
    9735: ("Support receipt", "kind 9735 (zap receipt)"),
    10000: ("Block list", "kind 10000 (mute list)"),
    10001: ("Inbox server list", "kind 10001 (inbox relays)"),
    10002: ("Sync server list", "kind 10002 (relay list)"),
    10004: ("Bookmark list", "kind 10004 (bookmarks)"),
    30009: ("Badge design", "kind 30009 (badge definition)"),
    30023: ("Long article", "kind 30023 (long-form article)"),
}

TAG_LABELS = {
    "e": ("Related post", "e"),
    "p": ("Author mention", "p"),
    "t": ("Topic", "t"),
    "a": ("Collection entry", "a"),
    "d": ("Item id", "d"),
    "k": ("Post type", "k"),
    "q": ("Quoted post", "q"),
    "r": ("External link", "r"),
    "imeta": ("Media", "imeta"),
    "url": ("Link", "url"),
}


def kind_name(kind):
    """Display name for a numeric event kind, honoring the friendly/technical
    toggle. Unknown kinds degrade to a plain 'Post type N' label."""
    try:
        k = int(kind)
    except (TypeError, ValueError):
        return "Post type"
    entry = KIND_LABELS.get(k)
    if entry is None and 30000 <= k < 40000:
        entry = ("Saved collection", f"kind {k} (addressable)")
    if entry is None:
        entry = (f"Post type {k}", f"kind {k}")
    return entry[1] if show_technical_names() else entry[0]


def tag_label(tag):
    """Display name for a tag key, honoring the friendly/technical toggle."""
    entry = TAG_LABELS.get(tag)
    if entry is None:
        return tag if show_technical_names() else f"Other ({tag})"
    return entry[1] if show_technical_names() else entry[0]
