"""AppDataStore gate suite — spec nipw2026-11-appdata-sync-v1 (NIP-78 30078 + NIP-44).

Covers every test gate the spec names, deterministically and offline:
  * the official NIP-44 v2 vector file is the one gnostr replays (checksum gate;
    tests/test_nip44.py runs the suite itself);
  * publish → relay echo → read-back in a NEW session is byte-identical, with
    the NIP-01 id recomputed from [0, pubkey, created_at, kind, tags, content];
  * cross-device deterministic decrypt of the spec's canonicalized payload;
  * negative ingest: unsigned, missing d, foreign author, wrong kind, garbage
    ciphertext;
  * startup filter/shape, debounce floor + coalescing, LWW merge with the
    lexicographic id tiebreak, NIP-65 inbox routing with write fan-out fallback,
    DB re-hydration on restart, and the never-plaintext invariants.
"""

import base64
import hashlib
import json
import pathlib

import pytest
from gi.repository import GLib

from gnostr import appdata, nostr_utils
from gnostr.database import Database

# Fixed local probe keypair (deterministic test fixture; never a real account).
PRIV = "1111111111111111111111111111111111111111111111111111111111111111"
PUB = nostr_utils.get_public_key(PRIV)

# The spec's cross-device sample (nipw2026-11-appdata-sync-v1 test_vectors[1]).
SPEC_PAYLOAD = {"cols": ["feed", "articles", "goals"], "ts": 1780000000}
SPEC_CANON = b'{"cols":["feed","articles","goals"],"ts":1780000000}'

# NIP-44 publishes this checksum of nip44.vectors.json (nip-44.md §Test vectors).
OFFICIAL_VECTORS_SHA256 = (
    "269ed0f69e4c192512cc779e78c555090cebc7c785b609e338a62afc3ce25040"
)


class FakeClient:
    """Duck-typed NostrClient: records what would go on the wire."""

    def __init__(self, relay_entries=None):
        self.published = []  # (route, event) — route = "fanout" or tuple(urls)
        self.subs = []  # (sub_id, filters, snapshot)
        self.relay_entries = relay_entries
        self.log = []

    def subscribe(self, sub_id, filters, snapshot=False, exclusive=True):
        self.subs.append((sub_id, filters, snapshot))

    def publish(self, event):
        self.published.append(("fanout", event))
        return True

    def publish_to_relays(self, event, urls):
        self.published.append((tuple(sorted(urls)), event))
        return set(urls)

    def relay_log_append(self, line):
        self.log.append(line)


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

    @property
    def live(self):
        return [h for h in self.scheduled if not h["cancelled"]]

    @property
    def delays(self):
        return [h["delay"] for h in self.live]


def wire_round_trip(event):
    """What a relay gives back: the event as JSON text, re-parsed (the exact
    byte-shape an EVENT frame carries)."""
    return json.loads(json.dumps(event, separators=(",", ":"), ensure_ascii=False))


def recompute_id(event):
    """NIP-01 id = sha256 of the canonical [0, pubkey, created_at, kind, tags, content]."""
    canon = json.dumps(
        [
            0,
            event["pubkey"],
            event["created_at"],
            event["kind"],
            event["tags"],
            event["content"],
        ],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def make_store(client=None, db=None, debounce_s=None, timers=None, clock=None):
    return appdata.AppDataStore(
        client if client is not None else FakeClient(),
        PUB,
        PRIV,
        db=db,
        debounce_s=debounce_s,
        clock=clock,
        timer_factory=timers or ManualTimers(),
    )


# --- gate 0: the vector suite gnostr replays IS the official one ----------------


def test_official_nip44_vector_file_checksum():
    raw = (pathlib.Path(__file__).parent / "data" / "nip44.vectors.json").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == OFFICIAL_VECTORS_SHA256
    vectors = json.loads(raw)["v2"]
    # Group counts of the published file (35 conv keys, 24 padding, 10+3 AEAD,
    # 8+4+12 invalid) — a truncated/subset fixture would silently pass.
    assert len(vectors["valid"]["get_conversation_key"]) == 35
    assert len(vectors["valid"]["calc_padded_len"]) == 24
    assert len(vectors["valid"]["encrypt_decrypt"]) == 10
    assert len(vectors["invalid"]["decrypt"]) == 12


# --- gate 1: canonicalization is the deterministic layer ------------------------


def test_canonical_json_spec_sample_bytes():
    assert appdata.canonical_json(SPEC_PAYLOAD).encode("utf-8") == SPEC_CANON


def test_canonical_json_sorts_nested_keys():
    payload = {"b": 1, "a": {"z": 1, "y": [3, 1, 2]}, "c": "x"}
    assert appdata.canonical_json(payload) == '{"a":{"y":[3,1,2],"z":1},"b":1,"c":"x"}'


def test_canonical_json_preserves_unicode():
    assert appdata.canonical_json({"about": "café"}) == '{"about":"café"}'


# --- gate 2: event shape + ciphertext-only wire ---------------------------------


def test_event_shape_is_30078_with_d_tag():
    client = FakeClient()
    store = make_store(client, debounce_s=0)
    store.put_namespace("layout", SPEC_PAYLOAD)
    route, event = client.published[0]
    assert event["kind"] == appdata.APPDATA_KIND == 30078
    assert event["tags"] == [["d", "gnostr_layout_v1"]]
    assert event["pubkey"] == PUB
    assert event["id"] == recompute_id(event)
    assert route == "fanout"  # no relay_entries yet -> write fan-out


def test_content_is_base64_nip44_v2_payload_and_hides_plaintext():
    client = FakeClient()
    store = make_store(client, debounce_s=0)
    store.put_namespace("reads", SPEC_PAYLOAD)
    content = client.published[0][1]["content"]
    decoded = base64.b64decode(content)
    assert decoded[0] == 0x02  # NIP-44 v2 version byte
    assert SPEC_CANON not in content.encode("utf-8")
    assert b"cols" not in decoded


def test_d_tag_normalizes_short_and_full_namespaces():
    assert appdata.normalize_d_id("layout") == "gnostr_layout_v1"
    assert appdata.normalize_d_id("gnostr_reads_v1") == "gnostr_reads_v1"
    assert appdata.d_tag_for("draftptr") == "gnostr_draftptr_v1"
    for bad in ("", "bad ns", "a" * 65, None, 7):
        with pytest.raises(ValueError):
            appdata.normalize_d_id(bad)


def test_v1_namespaces_roundtrip():
    client = FakeClient()
    store = make_store(client, debounce_s=0)
    payloads = {
        "gnostr_layout_v1": {"cols": ["feed", "articles"]},
        "gnostr_reads_v1": {"watermark": 1780000000},
        "gnostr_draftptr_v1": {"nevent": "nevent1abc", "kind": 30023},
    }
    for d_id, payload in payloads.items():
        store.put_namespace(d_id, payload)
        assert store.get_namespace(d_id) == payload
    assert {e["tags"][0][1] for _, e in client.published} == set(payloads)


def test_appdata_never_emits_kind_10000_mute_lists():
    """Public mute lists stay NIP-51 kind 10000 — this module must not absorb them."""
    client = FakeClient()
    store = make_store(client, debounce_s=0)
    for ns in appdata.NAMESPACES_V1:
        store.put_namespace(ns, {"mutes": ["pk"]})
    assert {event["kind"] for _, event in client.published} == {30078}


# --- gate 3: publish -> relay echo -> read-back in a NEW session, byte-identical --


def test_publish_read_back_byte_identical_new_session():
    device_a_client = FakeClient()
    device_a = make_store(device_a_client, debounce_s=0)
    signed_id = device_a.put_namespace("layout", SPEC_PAYLOAD)
    published = device_a_client.published[0][1]

    # Relay stores the EVENT frame and replays it to the next session verbatim.
    echoed = wire_round_trip(published)

    device_b_client = FakeClient()
    device_b = make_store(device_b_client)  # fresh store, fresh client
    accepted, reason = device_b.ingest(echoed)
    assert accepted, reason
    assert echoed["id"] == signed_id == recompute_id(echoed)
    assert echoed["content"] == published["content"]  # byte-identical ciphertext
    assert device_b.get_namespace("layout") == SPEC_PAYLOAD
    assert (
        appdata.canonical_json(device_b.get_namespace("gnostr_layout_v1")).encode()
        == SPEC_CANON
    )


def test_two_publishes_of_same_payload_differ_only_by_nonce():
    """NIP-44's random nonce means the same state published twice is NOT the
    same ciphertext — the deterministic layer is the canonicalized plaintext."""
    client = FakeClient()
    store = make_store(client, debounce_s=0, clock=lambda: 1780000001)
    first = store.put_namespace("layout", SPEC_PAYLOAD)
    second = store.put_namespace("layout", SPEC_PAYLOAD)
    contents = [event["content"] for _, event in client.published]
    assert first != second
    assert contents[0] != contents[1]
    assert store.get_namespace("layout") == SPEC_PAYLOAD


# --- gate 4: cross-device deterministic decrypt --------------------------------


def test_cross_device_deterministic_decrypt():
    device_a = make_store(debounce_s=0)
    device_a.put_namespace("layout", SPEC_PAYLOAD)
    event = device_a.merged_events()[0]

    device_b = make_store()
    accepted, reason = device_b.ingest(json.loads(json.dumps(event)))
    assert accepted, reason
    assert device_b.get_namespace("layout") == device_a.get_namespace("layout")
    assert (
        appdata.canonical_json(device_b.get_namespace("layout")).encode("utf-8")
        == SPEC_CANON
    )


def test_foreign_keypair_cannot_decrypt():
    other_priv = "2" * 64
    other_pub = nostr_utils.get_public_key(other_priv)
    client = FakeClient()
    other = appdata.AppDataStore(client, other_pub, other_priv, debounce_s=0)
    other.put_namespace("layout", SPEC_PAYLOAD)
    stolen = client.published[0][1]
    victim = make_store()
    accepted, reason = victim.ingest(stolen)
    assert not accepted
    assert reason == "author"


# --- gate 5: negative ingest ----------------------------------------------------


def _signed_event(
    client_store, content, tags, created_at=1780000001, kind=30078, pubkey=None
):
    event = nostr_utils.build_event(
        pubkey or client_store.pubkey, kind, content, tags, created_at
    )
    return nostr_utils.sign_event(event, PRIV)


def test_reject_unsigned_event():
    store = make_store()
    event = _signed_event(
        store, store.encrypt_payload(SPEC_PAYLOAD), [["d", "gnostr_layout_v1"]]
    )
    event["sig"] = "0" * 64
    accepted, reason = store.ingest(event)
    assert not accepted and reason == "unsigned"
    assert store.get_namespace("layout") is None


def test_reject_tampered_content_keeps_signature():
    store = make_store()
    event = _signed_event(
        store, store.encrypt_payload(SPEC_PAYLOAD), [["d", "gnostr_layout_v1"]]
    )
    event["content"] = store.encrypt_payload({"cols": ["evil"]})
    accepted, reason = store.ingest(event)
    assert not accepted and reason == "unsigned"  # id recompute fails first


def test_reject_missing_d_tag():
    store = make_store()
    event = _signed_event(store, store.encrypt_payload(SPEC_PAYLOAD), [])
    accepted, reason = store.ingest(event)
    assert not accepted and reason == "missing-d"


def test_reject_d_tag_with_empty_value():
    store = make_store()
    event = _signed_event(store, store.encrypt_payload(SPEC_PAYLOAD), [["d", ""]])
    accepted, reason = store.ingest(event)
    assert not accepted and reason == "missing-d"


def test_reject_wrong_kind():
    store = make_store()
    event = _signed_event(
        store, store.encrypt_payload(SPEC_PAYLOAD), [["d", "gnostr_layout_v1"]], kind=1
    )
    accepted, reason = store.ingest(event)
    assert not accepted and reason == "kind"


def test_reject_undecryptable_content():
    store = make_store()
    junk = base64.b64encode(b"\x02" + b"\x00" * 60).decode()
    event = _signed_event(store, junk, [["d", "gnostr_layout_v1"]])
    accepted, reason = store.ingest(event)
    assert not accepted and reason == "undecryptable"


def test_reject_non_event_values():
    store = make_store()
    for bad in (None, "string", 7, [], {}):
        accepted, reason = store.ingest(bad)
        assert not accepted and reason == "not-an-event"


# --- gate 6: startup subscription shape ---------------------------------------


def test_startup_filter_shape():
    store = make_store()
    assert store.startup_filter() == {"kinds": [30078], "authors": [PUB], "limit": 50}


def test_start_opens_snapshot_sub():
    client = FakeClient()
    store = make_store(client)
    assert store.start() == appdata.SUB_ID
    sub_id, filters, snapshot = client.subs[0]
    assert sub_id == "appdata_sync"
    assert filters == [{"kinds": [30078], "authors": [PUB], "limit": 50}]
    assert snapshot is True  # snapshot auto-closes at EOSE, never replays


def test_start_tolerates_client_without_snapshot_kwarg():
    class LegacyClient(FakeClient):
        def subscribe(self, sub_id, filters):  # no snapshot kw at all
            self.subs.append((sub_id, filters, None))

    client = LegacyClient()
    store = make_store(client)
    store.start()
    assert client.subs[0][0] == appdata.SUB_ID


# --- gate 7: debounce floor + coalescing ---------------------------------------


def test_debounce_defaults_to_five_seconds_and_clamps_up():
    timers = ManualTimers()
    store = make_store(timers=timers)  # default
    store.put_namespace("layout", SPEC_PAYLOAD)
    assert timers.delays == [appdata.DEBOUNCE_MIN_S]

    timers2 = ManualTimers()
    store2 = make_store(timers=timers2, debounce_s=2.0)  # below spec floor
    store2.put_namespace("reads", SPEC_PAYLOAD)
    assert timers2.delays == [5.0]

    timers3 = ManualTimers()
    store3 = make_store(timers=timers3, debounce_s=30)  # above floor stays
    store3.put_namespace("draftptr", SPEC_PAYLOAD)
    assert timers3.delays == [30.0]


def test_debounce_zero_publishes_at_put_time():
    client = FakeClient()
    timers = ManualTimers()
    store = make_store(client, debounce_s=0, timers=timers)
    store.put_namespace("layout", SPEC_PAYLOAD)
    assert len(client.published) == 1
    assert timers.scheduled == []
    assert store.pending_namespaces() == []


def test_coalescing_publishes_only_the_last_state():
    client = FakeClient()
    timers = ManualTimers()
    store = make_store(client, timers=timers)
    store.put_namespace("layout", {"cols": ["feed"]})
    store.put_namespace("layout", {"cols": ["feed", "articles"]})
    event_id = store.put_namespace("layout", {"cols": ["feed", "articles", "goals"]})
    # Two superseded schedules cancelled, one live.
    assert len(timers.scheduled) == 3
    assert len(timers.live) == 1
    assert store.pending_namespaces() == ["gnostr_layout_v1"]
    assert client.published == []  # nothing on the wire yet
    published = store.flush_pending()
    assert len(published) == 1
    assert published[0]["id"] == event_id
    assert store.get_namespace("layout") == {"cols": ["feed", "articles", "goals"]}
    assert json.loads(appdata.canonical_json(store.get_namespace("layout")))[
        "cols"
    ] == [
        "feed",
        "articles",
        "goals",
    ]


def test_publish_now_flushes_one_namespace_without_a_timer():
    client = FakeClient()
    store = make_store(client)  # 5 s debounce, manual timers
    store.put_namespace("layout", SPEC_PAYLOAD)
    store.put_namespace("reads", {"watermark": 1})
    assert client.published == []
    event = store.publish_now("layout")
    assert event["tags"] == [["d", "gnostr_layout_v1"]]
    assert len(client.published) == 1
    assert store.pending_namespaces() == ["gnostr_reads_v1"]


def test_rejects_non_dict_and_unserializable_payload():
    store = make_store()
    for bad in (None, "text", 7, ["a"], {"t": {1, 2}}):
        with pytest.raises(ValueError):
            store.put_namespace("layout", bad)
    assert store.get_namespace("layout") is None


# --- gate 8: merge (LWW + lexicographic tiebreak) ------------------------------


def _two_events_same_ts(store, d_id, payload_a, payload_b, created_at=1780000001):
    """Build two same-timestamp events for the same d-tag and return them
    ordered (smaller id, larger id) WITH their payloads paired."""
    ev_a = store._build_signed(d_id, payload_a, created_at)
    ev_b = store._build_signed(d_id, payload_b, created_at)
    pairs = ((ev_a, payload_a), (ev_b, payload_b))
    return pairs if ev_a["id"] < ev_b["id"] else (pairs[1], pairs[0])


def test_merge_last_writer_wins_on_created_at():
    store = make_store()
    older = store._build_signed("gnostr_reads_v1", {"watermark": 10}, 1780000000)
    newer = store._build_signed("gnostr_reads_v1", {"watermark": 99}, 1780000005)
    assert store.ingest(newer)[0]
    assert store.ingest(older) == (False, "older")
    assert store.get_namespace("reads") == {"watermark": 99}
    # Out-of-order arrival (relay replays) must not regress the state.
    assert store.ingest(older) == (False, "older")
    assert store.get_namespace("reads") == {"watermark": 99}


def test_merge_tiebreak_is_lexicographically_smaller_id():
    store = make_store()
    (smaller, smaller_payload), (larger, larger_payload) = _two_events_same_ts(
        store, "gnostr_layout_v1", {"cols": ["feed"]}, {"cols": ["articles"]}
    )
    assert store.ingest(larger)[0]
    accepted, reason = store.ingest(smaller)
    assert accepted, reason
    assert store.merged_events()[0]["id"] == smaller["id"]
    assert store.get_namespace("layout") == smaller_payload
    # The loser must never displace the winner, in either arrival order.
    assert store.ingest(larger) == (False, "older")
    assert (
        store.merged_events()[0]["id"] == smaller["id"]
    )  # deterministic: same winner regardless of arrival order
    assert store.get_namespace("layout") == smaller_payload
    assert larger_payload != smaller_payload


def test_merge_is_per_namespace():
    store = make_store()
    for d_id in ("gnostr_layout_v1", "gnostr_reads_v1", "gnostr_draftptr_v1"):
        assert store.ingest(store._build_signed(d_id, {"d": d_id}, 1780000001))[0]
    assert [e["tags"][0][1] for e in store.merged_events()] == [
        "gnostr_draftptr_v1",
        "gnostr_layout_v1",
        "gnostr_reads_v1",
    ]


# --- gate 9: relay routing (sync set, else write fan-out) ----------------------
# spec relay-roles-v2 §2.4: kind 30078 publishes to the sync set when any relay
# carries `sync`; otherwise it falls back to the write set (unchanged v1).


def test_publish_targets_sync_role_when_present():
    entries = [
        {"url": "wss://nos.lol", "roles": ["read", "write"], "enabled": True},
        {"url": "wss://home.lan", "roles": ["sync"], "enabled": True},
        {"url": "wss://write.only", "roles": ["write"], "enabled": True},
    ]
    client = FakeClient(relay_entries=entries)
    store = make_store(client, debounce_s=0)
    store.put_namespace("layout", SPEC_PAYLOAD)
    # Only the sync relay is targeted — never the public write relays.
    assert store.publish_targets() == ["wss://home.lan"]
    route, _event = client.published[0]
    assert route == ("wss://home.lan",)
    assert any("sync relay" in line for line in client.log)


def test_publish_falls_back_to_write_fanout_without_sync():
    # No sync relay: a read-role inbox no longer captures app data (the v1
    # read-inbox stopgap is superseded) — app data fans out to the write set.
    entries = [
        {"url": "wss://nos.lol", "roles": ["read", "write"], "enabled": True},
        {"url": "wss://write.only", "roles": ["write"], "enabled": True},
        {"url": "wss://parked", "roles": ["read"], "enabled": False},
    ]
    client = FakeClient(relay_entries=entries)
    store = make_store(client, debounce_s=0)
    store.put_namespace("layout", SPEC_PAYLOAD)
    assert store.publish_targets() is None
    assert client.published[0][0] == "fanout"


# --- gate 10: persistence stores ciphertext only + restart hydrates -----------


@pytest.fixture
def real_db(tmp_path, monkeypatch):
    # raising=False: a prior test's monkeypatch teardown REMOVES the
    # auto-created Mock attribute; setattr would then fail on setup.
    monkeypatch.setattr(
        GLib, "get_user_data_dir", lambda: str(tmp_path / "data"), raising=False
    )
    return Database()


def test_restart_rehydrates_from_encrypted_rows(real_db):
    client_a = FakeClient()
    device_a = make_store(client_a, db=real_db, debounce_s=0)
    event_id = device_a.put_namespace(
        "draftptr", {"nevent": "nevent1xyz", "kind": 30023}
    )

    device_b = make_store(db=real_db)  # no relay traffic yet
    # Restart path: hydrate BEFORE any get_namespace call touches the cold map.
    assert device_b.hydrate_from_db() >= 1
    assert device_b.get_namespace("draftptr") == {"nevent": "nevent1xyz", "kind": 30023}
    assert device_b.merged_events()[0]["id"] == event_id


def test_database_never_holds_plaintext(real_db):
    marker = "draft-pointer-secret-value"
    store = make_store(FakeClient(), db=real_db, debounce_s=0)
    store.put_namespace("draftptr", {"pointer": marker, "cols": ["feed"]})
    real_db.conn.commit()
    raw = pathlib.Path(real_db.db_path).read_bytes()
    assert marker.encode() not in raw
    assert b'"pointer"' not in raw
    assert store.get_namespace("draftptr") == {"pointer": marker, "cols": ["feed"]}


def test_persistence_failure_does_not_break_local_state():
    class BrokenDb:
        def save_event(self, event):
            raise RuntimeError("disk full")

        def get_event_by_a(self, kind, pubkey, d_tag):
            return None

    client = FakeClient()
    store = make_store(client, db=BrokenDb(), debounce_s=0)
    store.put_namespace("layout", SPEC_PAYLOAD)
    assert store.get_namespace("layout") == SPEC_PAYLOAD
    assert len(client.published) == 1


# --- gate 11: packaging --------------------------------------------------------


def test_meson_install_list_ships_appdata():
    build = (
        pathlib.Path(__file__).parent.parent / "src" / "gnostr" / "meson.build"
    ).read_text()
    assert "'appdata.py'" in build
