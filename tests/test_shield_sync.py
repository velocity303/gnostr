"""NIPW1207-P1 (nipw-shield-sync-v1): Trust Shield settings cross-device sync.

Pinned evidence: tests/fixtures/nipw_shield_sync_test_vectors.json v1 —
byte-exact canonicalized plaintext + d tag + event id/sig algorithm, computed
with the repo's nostr_utils and appdata.canonical_json/normalize_d_id. The
shipped content layer is base64 NIP-44(self,self,canon); the NIP-44 nonce is
random by design, so the ciphertext is asserted by decrypt round-trip, not
byte equality (vector note).

Covers: payload v1 shape, apply validation (types, gschema ranges, unknown
v2 keys ignored), cross-device publish -> ingest -> apply, the no-echo rule
(apply never re-publishes), the >=5 s debounce floor, and the app wiring
(client 30078 routing, settings-window write path, login/logout lifecycle,
meson packaging).
"""

import ast
import hashlib
import json
import pathlib

import pytest

from gnostr import appdata, nostr_utils, shield_sync

REPO = pathlib.Path(__file__).parent.parent
FIXTURE = (
    pathlib.Path(__file__).parent
    / "fixtures"
    / "nipw_shield_sync_test_vectors.json"
)
VECTOR = json.loads(FIXTURE.read_text())["v1_shield_sync"]
VECTOR_PRIV = hashlib.sha256(
    b"gnostr-shield-sync-vector-2026-12-07"
).hexdigest()

# Fixed local probe keypair (deterministic test fixture; never a real account).
PRIV = "22" * 32
PUB = nostr_utils.get_public_key(PRIV)

# The v1 core-key values the vector pins (community keys are follow-on v2).
CORE = {
    "trust-shield": True,
    "trust-shield-threshold": 25,
    "trust-shield-provider": "7e" * 32,
    "trust-shield-relay": "wss://rank.example.org",
    "trust-shield-max-age-days": 7,
}


class FakeClient:
    """Duck-typed NostrClient: records what would go on the wire."""

    def __init__(self):
        self.published = []
        self.subs = []
        self.relay_entries = None

    def subscribe(self, sub_id, filters, snapshot=False, exclusive=True):
        self.subs.append((sub_id, filters, snapshot))

    def publish(self, event):
        self.published.append(event)
        return True


class ManualTimers:
    """Timer factory seam: records (delay, callback) instead of arming a clock."""

    def __init__(self):
        self.scheduled = []

    def __call__(self, delay, callback):
        handle = {"delay": delay, "callback": callback, "cancelled": False}
        self.scheduled.append(handle)

        class _Handle:
            def cancel(self_inner):
                handle["cancelled"] = True

        return _Handle()

    def fire_all(self):
        for h in list(self.scheduled):
            if not h["cancelled"]:
                h["callback"]()


class FakeSettings:
    """trust_get/trust_set stand-in recording every write."""

    def __init__(self, values=None):
        self.values = dict(CORE if values is None else values)
        self.writes = []

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value):
        self.writes.append((key, value))
        self.values[key] = value
        return True


def make_store(client=None, debounce_s: float | None = 0, timers=None):
    return appdata.AppDataStore(
        client or FakeClient(),
        PUB,
        PRIV,
        debounce_s=debounce_s,
        timer_factory=timers,
    )


def _method_src(rel_path, cls, method):
    src = (REPO / rel_path).read_text()
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == cls:
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef) and sub.name == method:
                    return ast.get_source_segment(src, sub) or ""
    return ""


# --- gate 1: pinned vector (v1_shield_sync) ------------------------------------


def test_vector_d_tag_and_pubkey():
    assert shield_sync.d_tag() == VECTOR["d_tag"] == "gnostr_shield_v1"
    assert nostr_utils.get_public_key(VECTOR_PRIV) == VECTOR["pubkey"]


def test_vector_canonical_plaintext_byte_exact():
    payload = json.loads(VECTOR["canonical_plaintext"])
    assert appdata.canonical_json(payload) == VECTOR["canonical_plaintext"]


def test_vector_event_id_and_sig():
    ev = {
        "pubkey": VECTOR["pubkey"],
        "created_at": 1764900000,
        "kind": 30078,
        "tags": [["d", VECTOR["d_tag"]]],
        "content": VECTOR["canonical_plaintext"],
    }
    assert nostr_utils.compute_event_id(ev) == VECTOR["event_id"]
    signed = nostr_utils.sign_event(ev, VECTOR_PRIV)
    target = signed if signed is not None else ev
    assert target["sig"] == VECTOR["sig"]


def test_vector_shipped_content_roundtrips_nip44():
    """Shipped content = base64(NIP-44(self,self,canon)); nonce is random so
    the ciphertext is pinned by round-trip, not bytes (vector note)."""
    payload = json.loads(VECTOR["canonical_plaintext"])
    store = appdata.AppDataStore(
        FakeClient(), VECTOR["pubkey"], VECTOR_PRIV, debounce_s=0
    )
    content = store.encrypt_payload(payload)
    import base64

    raw = base64.b64decode(content)
    assert raw[0] == 2  # NIP-44 v2 payload marker
    assert store.decrypt_content(content) == payload


# --- gate 2: payload v1 shape + apply validation --------------------------------


def test_build_payload_v1_shape():
    settings = FakeSettings()
    payload = shield_sync.build_payload(settings.get)
    assert payload == {
        "v": 1,
        "shield": {
            "enabled": True,
            "threshold": 25,
            "provider": "7e" * 32,
            "relay": "wss://rank.example.org",
            "max_age_days": 7,
        },
    }
    # exactly the v1 core keys — community keys are additive v2, not v1
    assert set(payload["shield"]) == {
        "enabled",
        "threshold",
        "provider",
        "relay",
        "max_age_days",
    }


def test_apply_writes_only_differing_keys():
    settings = FakeSettings(
        {**CORE, "trust-shield-threshold": 40, "trust-shield": False}
    )
    changed = shield_sync.apply_payload(
        shield_sync.build_payload(FakeSettings().get),
        settings.get,
        settings.set,
    )
    assert changed == ["trust-shield", "trust-shield-threshold"]
    assert settings.values["trust-shield"] is True
    assert settings.values["trust-shield-threshold"] == 25


def test_apply_rejects_bad_types_and_ranges():
    settings = FakeSettings()
    before = dict(settings.values)
    payload = {
        "v": 1,
        "shield": {
            "enabled": "yes",  # str, not bool
            "threshold": "25",  # str, not int
            "provider": 7,  # int, not str
            "relay": None,  # null, not str
            "max_age_days": 0,  # below gschema min 1
        },
    }
    assert shield_sync.apply_payload(payload, settings.get, settings.set) == []
    assert settings.writes == []
    assert settings.values == before
    # bool where int expected (bool is an int subclass — must still reject)
    payload["shield"] = {"threshold": True}
    assert shield_sync.apply_payload(payload, settings.get, settings.set) == []
    # out-of-range ints rejected (threshold max 100, max_age max 90)
    for bad in ({"threshold": 101}, {"threshold": -1}, {"max_age_days": 91}):
        payload["shield"] = bad
        assert shield_sync.apply_payload(payload, settings.get, settings.set) == []


def test_apply_accepts_range_edges():
    settings = FakeSettings()
    payload = {"v": 1, "shield": {"threshold": 0, "max_age_days": 90}}
    changed = shield_sync.apply_payload(payload, settings.get, settings.set)
    assert sorted(changed) == ["trust-shield-max-age-days", "trust-shield-threshold"]


def test_apply_ignores_unknown_v2_keys_forward_compat():
    """The pinned vector payload carries community keys + subscribed_sets
    (follow-on v2): v1 apply must ignore them and still land the core keys."""
    payload = json.loads(VECTOR["canonical_plaintext"])
    settings = FakeSettings(
        {**CORE, "trust-shield": False, "trust-shield-threshold": 99}
    )
    changed = shield_sync.apply_payload(payload, settings.get, settings.set)
    assert changed == ["trust-shield", "trust-shield-threshold"]
    assert settings.values["trust-shield"] is True
    assert settings.values["trust-shield-threshold"] == 25
    # no community key ever reached GSettings (v2 is a follow-on)
    assert not [k for k, _ in settings.writes if "community" in k]


def test_apply_malformed_payloads_are_noops():
    settings = FakeSettings()
    for bad in (None, [], "x", {}, {"shield": "x"}, {"shield": []}):
        assert shield_sync.apply_payload(bad, settings.get, settings.set) == []
    assert settings.writes == []


def test_shield_namespace_registered():
    assert "shield" in appdata.NAMESPACES_V1
    assert appdata.normalize_d_id("shield") == "gnostr_shield_v1"


# --- gate 3: cross-device publish -> ingest -> apply ----------------------------


def test_cross_device_roundtrip_applies_settings():
    client_a, client_b = FakeClient(), FakeClient()
    a = FakeSettings({**CORE, "trust-shield-threshold": 42})
    b = FakeSettings(
        {
            "trust-shield": False,
            "trust-shield-threshold": 5,
            "trust-shield-provider": "",
            "trust-shield-relay": "",
            "trust-shield-max-age-days": 3,
        }
    )
    ss_a = shield_sync.ShieldSync(make_store(client_a), get=a.get, set_=a.set)
    ss_b = shield_sync.ShieldSync(make_store(client_b), get=b.get, set_=b.set)

    ss_a.publish()  # debounce_s=0 seam: publishes at once
    assert len(client_a.published) == 1
    ev = client_a.published[0]
    assert ev["kind"] == 30078 and ev["tags"][0] == ["d", "gnostr_shield_v1"]

    accepted, _reason = ss_b.ingest(ev)
    assert accepted
    # device B's local settings now match device A's write
    assert b.values == a.values
    # NO ECHO: applying a synced payload must never re-publish
    assert client_b.published == []


def test_publish_debounce_floor_five_seconds():
    timers = ManualTimers()
    client = FakeClient()
    store = make_store(client, debounce_s=None, timers=timers)
    ss = shield_sync.ShieldSync(store, get=FakeSettings().get)
    ss.publish()
    assert client.published == []  # debounced, not immediate
    assert timers.scheduled[0]["delay"] >= 5.0
    timers.fire_all()
    assert len(client.published) == 1


def test_ingest_other_namespace_does_not_apply():
    client_a, client_b = FakeClient(), FakeClient()
    b = FakeSettings()
    before = dict(b.values)
    store_a = make_store(client_a)
    store_a.put_namespace("layout", {"cols": ["feed"]})
    ev = client_a.published[0]
    ss_b = shield_sync.ShieldSync(
        make_store(client_b), get=b.get, set_=b.set
    )
    accepted, _reason = ss_b.ingest(ev)
    assert accepted  # valid own-pubkey appdata event
    assert b.values == before  # but not a shield event: nothing applied


def test_ingest_foreign_author_rejected():
    other_priv = "33" * 32
    other = appdata.AppDataStore(
        FakeClient(),
        nostr_utils.get_public_key(other_priv),
        other_priv,
        debounce_s=0,
    )
    client_b = FakeClient()
    b = FakeSettings()
    before = dict(b.values)
    other.put_namespace("shield", shield_sync.build_payload(FakeSettings().get))
    ev = other._client.published[0]
    ss_b = shield_sync.ShieldSync(make_store(client_b), get=b.get, set_=b.set)
    accepted, _reason = ss_b.ingest(ev)
    assert not accepted
    assert b.values == before


# --- gate 4: app wiring (source scans; ast-bound seams stay invisible) -----------


def test_client_routes_own_appdata_events():
    src = _method_src("src/gnostr/client.py", "NostrClient", "_handle_event")
    assert "kind == 30078" in src
    assert '_shield_sync' in src
    assert "GLib.idle_add" in src


def test_settings_window_write_path_publishes_sync():
    group = _method_src("src/gnostr/dialogs.py", "RelayPreferencesWindow", "_build_trust_group")
    assert "self._trust_write(" in group
    write = _method_src("src/gnostr/dialogs.py", "RelayPreferencesWindow", "_trust_write")
    assert "trust_set" in write and "_shield_sync_publish" in write
    pub = _method_src(
        "src/gnostr/dialogs.py", "RelayPreferencesWindow", "_shield_sync_publish"
    )
    assert "getattr(self.client" in pub  # logged-out / fake clients: no-op


def test_main_lifecycle_wiring():
    assert "_start_appdata_sync" in _method_src(
        "src/gnostr/main.py", "MainWindow", "perform_login"
    )
    assert "_stop_appdata_sync" in _method_src(
        "src/gnostr/main.py", "MainWindow", "on_logout_clicked"
    )
    start = _method_src("src/gnostr/main.py", "MainWindow", "_start_appdata_sync")
    assert "hydrate_from_db" in start and "store.start()" in start
    assert "_glib_timer" in start  # publishes land on the main loop


def test_meson_ships_shield_sync():
    build = (REPO / "src" / "gnostr" / "meson.build").read_text()
    assert "'shield_sync.py'" in build
