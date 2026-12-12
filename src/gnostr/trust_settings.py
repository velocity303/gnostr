# src/gnostr/trust_settings.py
"""trust-shield-v1 GSettings access (spec trust-shield-v1 §7).

Same hard-fallback contract as proxy_settings: a dev run or missing
compiled schema never breaks the app — reads return the fallback, writes
return False. `trust-shield` defaults FALSE: flag-off is byte-for-byte
the pre-feature behavior (every consumer checks this first).
"""

from gnostr.nostr_utils import npub_to_hex
from gnostr.trust_shield import normalize_relay_hint

APP_ID = "tech.livingonlinux.gnostr"

DEFAULT_TRUST_SHIELD = False
DEFAULT_TRUST_PROVIDER = ""
DEFAULT_TRUST_RELAY = ""
DEFAULT_TRUST_THRESHOLD = 25
DEFAULT_TRUST_MAX_AGE_DAYS = 7
# nipw-bot-guard-v1: the bot-guard rung DEFAULTS TRUE (James 2026-12-08
# override of the original spec). It is a rung INSIDE the shield: with
# `trust-shield` off (default) nothing here runs; switching the bot-guard
# flag off restores the exact pre-rung ladder byte-for-byte.
DEFAULT_TRUST_BOT_GUARD = True
DEFAULT_TRUST_BOT_WINDOW = 5

# key -> GVariant type code (must match data/tech.livingonlinux.gnostr.gschema.xml)
_TRUST_KEYS = {
    "trust-shield": "b",
    "trust-shield-provider": "s",
    "trust-shield-relay": "s",
    "trust-shield-threshold": "i",
    "trust-shield-max-age-days": "i",
    "trust-shield-bot-guard": "b",
    "trust-shield-bot-window": "i",
}

_DEFAULTS = {
    "trust-shield": DEFAULT_TRUST_SHIELD,
    "trust-shield-provider": DEFAULT_TRUST_PROVIDER,
    "trust-shield-relay": DEFAULT_TRUST_RELAY,
    "trust-shield-threshold": DEFAULT_TRUST_THRESHOLD,
    "trust-shield-max-age-days": DEFAULT_TRUST_MAX_AGE_DAYS,
    "trust-shield-bot-guard": DEFAULT_TRUST_BOT_GUARD,
    "trust-shield-bot-window": DEFAULT_TRUST_BOT_WINDOW,
}


_SETTINGS_CACHE = None
_SETTINGS_PROBED = False


def _settings():
    """Gio.Settings for the app schema, or None when unavailable.

    VID-FLX1-FREEZE: the schema probe + Settings.new ran on EVERY read
    (per footer button, per widget); the FLX1 stall watchdog caught the
    main loop inside source.lookup. The Settings handle is live and
    cacheable, so probe exactly once. Tests monkeypatch this function
    itself, which the cache cannot bypass.
    """
    global _SETTINGS_CACHE, _SETTINGS_PROBED
    if _SETTINGS_PROBED:
        return _SETTINGS_CACHE
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio

        # Missing-schema probe before Settings.new (fatal GLib abort);
        # see util/collapse._settings.
        source = Gio.SettingsSchemaSource.get_default()
        if source is None or source.lookup(APP_ID, True) is None:
            result = None
        else:
            result = Gio.Settings.new(APP_ID)
    except Exception:
        result = None
    if result is not None:
        # VID-FLX1-FREEZE: trust_get ran s.list_keys() on every read (per
        # live event through trust_shield_decide); cache the key set on the
        # handle once instead.
        try:
            result._gnostr_keys = frozenset(result.list_keys())
        except Exception:
            pass
    _SETTINGS_CACHE = result
    _SETTINGS_PROBED = True
    return result


def trust_get(key, fallback=None):
    """GSettings read with a hard fallback. Unknown keys raise KeyError."""
    if fallback is None:
        fallback = _DEFAULTS[key]
    else:
        _TRUST_KEYS[key]  # KeyError guard for unknown keys
    s = _settings()
    if s is None:
        return fallback
    try:
        # OLD-compiled-schema guard (see proxy_settings.proxy_get).
        keys = getattr(s, "_gnostr_keys", None)
        if keys is None:
            keys = s.list_keys()
        if key not in keys:
            return fallback
        kind = _TRUST_KEYS[key]
        if kind == "b":
            return s.get_boolean(key)
        if kind == "i":
            return s.get_int(key)
        return s.get_string(key) or fallback
    except Exception:
        return fallback


def trust_set(key, value):
    """GSettings write for the Trust Shield preferences. False when the
    schema is unavailable so the UI can report 'could not persist'."""
    s = _settings()
    if s is None:
        return False
    try:
        kind = _TRUST_KEYS[key]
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
    """Call callback(key) on any trust-shield-* change. Returns the
    Gio.Settings ref the caller must keep alive (see proxy_settings)."""
    s = _settings()
    if s is None:
        return None
    try:
        s.connect(
            "changed",
            lambda _s, key: callback(key) if key in _TRUST_KEYS else None,
        )
    except Exception:
        return None
    return s


def provider_hex_or_none(raw):
    """Accept npub1... or 64-hex; return the hex pubkey or None."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        from gnostr.trust_shield import _HEX64

        if _HEX64.match(raw):
            return raw
    except Exception:
        pass
    if raw.startswith("npub"):
        try:
            return npub_to_hex(raw)
        except Exception:
            return None
    return None


def relay_hint_or_none(raw):
    """Validate a user-entered provider relay URL (§7 save validation)."""
    return normalize_relay_hint(raw)
