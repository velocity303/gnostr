# src/gnostr/shield_settings.py
"""community-shield GSettings access (NIPW-2026-12-03 proposal P1).

Same hard-fallback contract as trust_settings/proxy_settings: a dev run or
missing compiled schema never breaks the app — reads return the fallback,
writes return False. `community-shield` defaults FALSE: flag-off is
byte-for-byte the pre-feature behavior (every consumer checks this first).
"""

APP_ID = "tech.livingonlinux.gnostr"

DEFAULT_COMMUNITY_SHIELD = False

# Mute Carrier Bridge (NIPW-2026-12-07 proposal P3): friend kind-10000 lists
# as a second carrier. Defaults FALSE — flag-off is byte-for-byte the
# pre-feature app (James flipped P2's default, not this one).
DEFAULT_FRIEND_MUTE_BRIDGE = False

# GNOSTR-CWFILTER: global-feed content gates. Defaults TRUE (card scope:
# 'hide muted' + 'hide content warnings' default ON for the global feed).
# The following feed is NOT gated by these keys — own mute tier stays
# unconditional there per mute-ux-v1 §4.3.
DEFAULT_FEED_HIDE_MUTED = True
DEFAULT_FEED_HIDE_CONTENT_WARNINGS = True

# FEED-FILTER: machine-generated kind-1 notes (JSON heartbeats: swarm/
# gateway telemetry published as notes) are hidden from the Global feed
# by default. Classifier: feed_classify.is_machine_note; flag stamped at
# ingestion (events.machine_note). My/Community feeds are never gated.
DEFAULT_FEED_HIDE_MACHINE = True

# algofeed-v1 §10: Global feed ordering algorithm. All four values are
# valid GSettings values now; 'liked'/'circle' ship in Phase 2 and
# degrade to chronological until their sources exist.
DEFAULT_FEED_RANKING = "pulse"

# key -> GVariant type code (must match data/tech.livingonlinux.gnostr.gschema.xml)
_SHIELD_KEYS = {
    "community-shield": "b",
    "friend-mute-bridge": "b",
    "feed-hide-muted": "b",
    "feed-hide-content-warnings": "b",
    "feed-hide-machine": "b",
    "feed-ranking": "s",
}

_DEFAULTS = {
    "community-shield": DEFAULT_COMMUNITY_SHIELD,
    "friend-mute-bridge": DEFAULT_FRIEND_MUTE_BRIDGE,
    "feed-hide-muted": DEFAULT_FEED_HIDE_MUTED,
    "feed-hide-content-warnings": DEFAULT_FEED_HIDE_CONTENT_WARNINGS,
    "feed-hide-machine": DEFAULT_FEED_HIDE_MACHINE,
    "feed-ranking": DEFAULT_FEED_RANKING,
}


_SETTINGS_CACHE = None
_SETTINGS_PROBED = False


def _settings():
    """Gio.Settings for the app schema, or None when unavailable.

    GNOSTR-MAINSTALL: the schema probe + Settings.new ran on EVERY read —
    a fresh Gio.Settings is a schema lookup + dconf DBus round-trip, and
    the FLX1 stall watchdog caught the main loop inside source.lookup on
    every _shield_active_sets / _on_mute_sets_signal read. The Settings
    handle is live and cacheable, so probe exactly once (same fix as
    trust_settings._settings / VID-FLX1-FREEZE). Tests monkeypatch this
    function itself, which the cache cannot bypass.
    """
    global _SETTINGS_CACHE, _SETTINGS_PROBED
    if _SETTINGS_PROBED:
        return _SETTINGS_CACHE
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio

        # Missing-schema probe before Settings.new (fatal GLib abort);
        # see trust_settings._settings.
        source = Gio.SettingsSchemaSource.get_default()
        if source is None or source.lookup(APP_ID, True) is None:
            result = None
        else:
            result = Gio.Settings.new(APP_ID)
    except Exception:
        result = None
    _SETTINGS_CACHE = result
    _SETTINGS_PROBED = True
    return result


def shield_get(key, fallback=None):
    """GSettings read with a hard fallback. Unknown keys raise KeyError."""
    if fallback is None:
        fallback = _DEFAULTS[key]
    else:
        _SHIELD_KEYS[key]  # KeyError guard for unknown keys
    s = _settings()
    if s is None:
        return fallback
    try:
        kind = _SHIELD_KEYS[key]
        if kind == "b":
            return s.get_boolean(key)
        if kind == "i":
            return s.get_int(key)
        return s.get_string(key) or fallback
    except Exception:
        return fallback


def shield_set(key, value):
    """GSettings write. False when the schema is unavailable so the UI can
    report 'could not persist'."""
    s = _settings()
    if s is None:
        return False
    try:
        kind = _SHIELD_KEYS[key]
        if kind == "b":
            s.set_boolean(key, bool(value))
        elif kind == "i":
            s.set_int(key, int(value))
        else:
            s.set_string(key, str(value))
        return True
    except Exception:
        return False


def watch_changes(callback):
    """Subscribe to settings-changed signals. Returns an unsubscribe closure
    that releases the connected handler (and any GLib timeout source it
    re-armed). Same shape as trust_settings.watch_changes: changed-event
    handlers re-arm a one-shot timeout source to coalesce the burst a single
    set() emits; without release the re-armed source leaks on window close."""
    s = _settings()
    if s is None:
        return lambda: None
    pending = []

    def on_changed(settings, key):
        if key not in _SHIELD_KEYS:
            return
        # coalesce: re-armed timeout dedupes a burst
        if pending and pending[0] is not None:
            try:
                pending[0].cancel()
            except Exception:
                pass
        timer = [None]

        def fire():
            timer[0] = None
            try:
                callback(key)
            except Exception:
                pass
            return False

        try:
            timer[0] = None
            source = None
            from gi.repository import GLib

            source = GLib.timeout_add(120, fire)
            timer[0] = source
        except Exception:
            fire()

    s.connect("changed::community-shield", on_changed)
    s.connect("changed::friend-mute-bridge", on_changed)

    def release():
        if pending and pending[0] is not None:
            try:
                pending[0].cancel()
            except Exception:
                pass

    return release
