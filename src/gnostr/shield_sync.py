"""NIPW1207-P1 (nipw-shield-sync-v1): Trust Shield settings cross-device sync.

Payload v1 (spec ~/Briefcase/gnostr-scopes/nipw-2026-12-07-proposals.md §P1,
vectors_20261207.json v1):

    {"v": 1, "shield": {"enabled": bool, "threshold": int,
                        "provider": str, "relay": str, "max_age_days": int}}

Carried through the dormant AppDataStore (gnostr/appdata.py): d tag
``gnostr_shield_v1`` (appdata.d_tag_for("shield")), kind 30078, NIP-44
self-encryption, LWW merge with the lexicographic-id tiebreak — all reused,
nothing new on the wire.

Community Shield keys (community_shield_enabled, subscribed_sets, ...) are a
follow-on AFTER PR #77 merges: they arrive as payload v2. apply_payload
ignores unknown keys and keys absent from the payload keep local values, so
v2 is purely additive — no migration.

SETTINGS ONLY (house guard): the payload carries toggles, thresholds and
which sets to follow — never raw mute-list contents (those stay NIP-51 kind
10000; appdata never emits them and neither does this module).

GTK-free: GSettings access is injected (defaults trust_settings.trust_get /
trust_set, which hard-fallback to the compiled-schema defaults when the
schema is missing — a dev run never breaks sync).
"""

from . import appdata, trust_settings

SHIELD_NAMESPACE = "shield"

# payload key -> (GSettings key, type). v1 = the trust-shield core keys only.
_KEYS = (
    ("enabled", "trust-shield", bool),
    ("threshold", "trust-shield-threshold", int),
    ("provider", "trust-shield-provider", str),
    ("relay", "trust-shield-relay", str),
    ("max_age_days", "trust-shield-max-age-days", int),
)

# gschema ranges (data/tech.livingonlinux.gnostr.gschema.xml): writing outside
# a range makes GSettings reject the value with a runtime warning, so an
# out-of-range synced value is skipped instead.
_RANGES = {"threshold": (0, 100), "max_age_days": (1, 90)}


def d_tag():
    """The full d tag for the shield namespace: gnostr_shield_v1."""
    return appdata.d_tag_for(SHIELD_NAMESPACE)


def build_payload(get=None):
    """Snapshot the current trust-shield GSettings as payload v1."""
    get = get or trust_settings.trust_get
    return {"v": 1, "shield": {pk: get(gk) for pk, gk, _typ in _KEYS}}


def apply_payload(payload, get=None, set_=None):
    """Write a synced payload into GSettings. Returns the GSettings keys that
    actually changed.

    Unknown payload keys are ignored (forward-compat with v2); keys absent
    from the payload keep local values. Wrong-typed or out-of-range values
    are skipped — a hostile or buggy peer can never write garbage into the
    settings. bool is rejected where an int is expected (bool is an int
    subclass in Python).
    """
    get = get or trust_settings.trust_get
    set_ = set_ or trust_settings.trust_set
    if not isinstance(payload, dict):
        return []
    shield = payload.get("shield")
    if not isinstance(shield, dict):
        return []
    changed = []
    for pk, gk, typ in _KEYS:
        if pk not in shield:
            continue
        val = shield[pk]
        if typ is bool:
            if not isinstance(val, bool):
                continue
        elif typ is int:
            if isinstance(val, bool) or not isinstance(val, int):
                continue
            rng = _RANGES.get(pk)
            if rng is not None and not (rng[0] <= val <= rng[1]):
                continue
        elif typ is str:
            if not isinstance(val, str):
                continue
        if get(gk) != val and set_(gk, val):
            changed.append(gk)
    return changed


class ShieldSync:
    """Glue between an AppDataStore and the trust-shield GSettings.

    publish() runs from the settings-window write callbacks (house pattern:
    the settings window owns writes); put_namespace debounces >=5s per
    namespace through the store.

    ingest() runs on the main thread (client._handle_event routes kind 30078
    via GLib.idle_add — relay callbacks arrive on the socket thread).
    Applying a synced payload writes GSettings directly, NOT through the
    settings-window callbacks, so an applied remote change never re-publishes
    (no echo).
    """

    def __init__(self, store, get=None, set_=None, log=None):
        self.store = store
        self.get = get or trust_settings.trust_get
        self.set = set_ or trust_settings.trust_set
        self._log = log or (lambda line: print(f"[shield-sync] {line}"))

    def publish(self):
        """Schedule a debounced publish of the current local settings."""
        self.store.put_namespace(SHIELD_NAMESPACE, build_payload(self.get))

    def apply(self):
        """Apply the merged shield payload (if any) to GSettings."""
        payload = self.store.get_namespace(SHIELD_NAMESPACE)
        if not payload:
            return []
        changed = apply_payload(payload, self.get, self.set)
        if changed:
            self._log(f"applied {len(changed)} synced key(s)")
        return changed

    def ingest(self, ev):
        """Ingest one own-pubkey kind-30078 event; apply if it is a shield
        event that won the merge. Returns (accepted, reason)."""
        accepted, reason = self.store.ingest(ev)
        if accepted and appdata.tag_value(ev.get("tags"), "d") == d_tag():
            self.apply()
        return accepted, reason
