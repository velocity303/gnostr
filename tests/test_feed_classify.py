"""FEED-FILTER: machine-generated kind-1 notes hidden from the Global
feed (tier-1 mock-gi).

Three layers under test: the pure classifier (feed_classify.
is_machine_note), the ingestion flag (events.machine_note stamped in
save_events), and the Global query exclusion behind the feed-hide-machine
toggle (default ON). My/'me' feed is never gated - author intent there
is the user's own.
"""

import ast
import json
import os
import time
from types import SimpleNamespace

import pytest

from gnostr.database import Database
from gnostr.feed_classify import is_machine_note
from gnostr.service.feed_pagination import make_source

# James' verbatim zone_presence heartbeat (the pollution this feature
# exists for). The second example he sent is byte-identical; the padded
# variant below covers the whitespace-tolerance half of the contract.
ZONE_PRESENCE = (
    '{"type":"zone_presence","zone":"7gS9HiiyJAlzX6DpcYoq","devicePk":'
    '"0f92c4a4aab613ff051f2a6e9cde7d0d131faa576a11ffe175ab82b4715c501b",'
    '"swarm":"70.162.9.155:4040","role":"gateway","relays":'
    '["ws://10.0.30.44:7447"],"hostPlatform":"linux","serviceVersion":'
    '"0.1.3","releaseChannel":"dev","releaseTrack":"local",'
    '"releaseBranch":"feat/gateway-managed-webrtc-31","metrics":{"clients":0,'
    '"cpuPct":50.0,"memPct":47.8,"memUsedMb":4816864,"memTotalMb":10075408,'
    '"loadPct":50.0,"ts":1797872614000},"ts":1797872624000,"ttl":120}'
)

HUMAN_NOTE = "Just pulled a clean double shot on the rebuilt lever rig."

MACHINE_PK = "aa" * 32
HUMAN_PK = "bb" * 32


def _ev(eid, content, kind=1, pubkey=MACHINE_PK, created_at=1700000000):
    return {
        "id": eid,
        "pubkey": pubkey,
        "created_at": created_at,
        "kind": kind,
        "content": content,
        "tags": [],
        "sig": "s" * 64,
    }


@pytest.fixture
def db(tmp_path, monkeypatch):
    import gnostr.database as gdb

    class _GLib:
        def get_user_data_dir(self):
            return str(tmp_path)

    monkeypatch.setattr(gdb, "GLib", _GLib())
    return Database()


@pytest.fixture
def seeded_db(db):
    """One human kind-1 note + one zone_presence heartbeat, both stored."""
    db.save_events(
        [
            _ev("h" * 64, HUMAN_NOTE, pubkey=HUMAN_PK, created_at=1700000001),
            _ev("m" * 64, ZONE_PRESENCE, pubkey=MACHINE_PK, created_at=1700000002),
        ]
    )
    return db


# -- classifier vectors --------------------------------------------------------


def test_zone_presence_verbatim_is_machine():
    assert is_machine_note(ZONE_PRESENCE) is True


def test_zone_presence_padded_is_machine():
    # the second example differed only in surrounding whitespace
    assert is_machine_note("  \n" + ZONE_PRESENCE + "\n") is True


def test_plain_text_note_is_human():
    assert is_machine_note(HUMAN_NOTE) is False


def test_json_note_with_long_prose_field_is_human():
    body = "I wrote a long reflection about coffee and Linux. " * 10
    assert len(body) > 280
    assert is_machine_note(json.dumps({"type": "longform", "body": body})) is False


def test_trivial_single_key_is_human():
    assert is_machine_note('{"text":"hello"}') is False


def test_repost_with_human_commentary_is_human():
    # retweet-style JSON: serialized original event (exactly one marker
    # key: pubkey) plus human commentary in content
    repost = json.dumps(
        {
            "id": "cc" * 32,
            "pubkey": "dd" * 32,
            "created_at": 1700000000,
            "kind": 1,
            "tags": [["e", "ee" * 32]],
            "content": "everyone really needs to read this thread!",
        }
    )
    assert is_machine_note(repost) is False


def test_two_marker_keys_is_machine():
    assert is_machine_note('{"ttl":120,"ts":1797872624000}') is True


def test_single_marker_key_is_human():
    assert is_machine_note('{"ttl":120}') is False


def test_non_string_type_needs_markers():
    assert is_machine_note('{"type":5,"ttl":1}') is False


def test_non_json_and_non_dict_are_human():
    assert is_machine_note("{not json") is False
    assert is_machine_note("[1, 2, 3]") is False
    assert is_machine_note("") is False
    assert is_machine_note(None) is False


# -- UX-STABILITY: Dec 2026 global-feed samples (all bypassed the v1 rules) --

# Encrypted-chat presence ping published as a kind-1 note (Sixcy). The
# 396-char enc:v2:gcm: content used to flip the `type` verdict back to
# human via the length-only prose guard; prose means WORDS now.
PRESENCE_WEBRTC = (
    '{"id":"0000000000000000000000000000000000000000000000000000000000000000",'
    '"type":"presence_webrtc","senderId":"622","senderName":"Sixcy",'
    '"senderUsername":"sixcy_622","content":"enc:v2:gcm:'
    + "aB9xYz" * 66
    + '","timestamp":1798021538921,"msgStatus":"sent","isTyping":false}'
)


def test_presence_webrtc_encrypted_content_is_machine():
    assert is_machine_note(PRESENCE_WEBRTC) is True


def test_nip44_envelope_is_machine():
    # raw {"iv","ct"} NIP-44 envelopes - two marker keys, no type needed
    env = json.dumps({"iv": "aB3d" * 60 + "=", "ct": "cD5f" * 60 + "="})
    assert is_machine_note(env) is True


def test_raw_base64_blob_is_machine():
    assert is_machine_note("QUJD" * 400) is True
    assert is_machine_note("a" * 999) is False  # under the length floor


def test_encoded_blob_needs_pure_alphabet_and_no_whitespace():
    # a long human note with URLs keeps spaces and URL punctuation
    note = ("check https://example.com/" + "x" * 50 + " ") * 40
    assert is_machine_note(note) is False


def test_long_spaceless_human_text_stays_human_in_json():
    # the prose guard now requires spaces; a dict with a type key and a
    # real (spaced) long paragraph still stays human
    body = "This is a genuine long human paragraph about many things. " * 10
    assert is_machine_note(json.dumps({"type": "post", "body": body})) is False


# -- ingestion flag ------------------------------------------------------------


def test_ingestion_stamps_machine_note(db):
    db.save_events(
        [
            _ev("m" * 64, ZONE_PRESENCE),
            _ev("h" * 64, HUMAN_NOTE, pubkey=HUMAN_PK),
        ]
    )
    flags = dict(db.conn.execute("SELECT id, machine_note FROM events").fetchall())
    assert flags["m" * 64] == 1
    assert flags["h" * 64] == 0


def test_non_kind1_json_never_flagged(db):
    # a kind-30023 article whose content is JSON stays unflagged: the
    # classifier only gates kind-1 ingestion.
    db.save_events([_ev("a" * 64, ZONE_PRESENCE, kind=30023)])
    flag = db.conn.execute(
        "SELECT machine_note FROM events WHERE id = ?", ("a" * 64,)
    ).fetchone()[0]
    assert flag == 0


# -- Global query exclusion ----------------------------------------------------


def _ids(rows):
    return {r["id"] for r in rows}


def test_global_hides_machine_when_on(seeded_db):
    ids = _ids(seeded_db.get_feed_global(hide_machine=True))
    assert ids == {"h" * 64}


def test_global_shows_machine_when_off(seeded_db):
    ids = _ids(seeded_db.get_feed_global(hide_machine=False))
    assert ids == {"h" * 64, "m" * 64}


def test_global_default_reads_toggle_default_on(seeded_db, monkeypatch):
    # hard fallback (no GSettings) => _DEFAULTS => default ON
    from gnostr import shield_settings as cs

    monkeypatch.setattr(cs, "_settings", lambda: None)
    assert cs.shield_get("feed-hide-machine") is True
    assert _ids(seeded_db.get_feed_global()) == {"h" * 64}


def test_me_feed_never_gated(seeded_db):
    # author intent in the 'me' feed is the user's own - machine notes
    # by the owner stay visible even with the filter ON
    ids = _ids(seeded_db.get_feed_global(pubkey=MACHINE_PK, hide_machine=True))
    assert ids == {"m" * 64}


def test_pulse_hides_machine_when_on_and_shows_off(seeded_db):
    assert _ids(seeded_db.get_feed_pulse(hide_machine=True)) == {"h" * 64}
    assert _ids(seeded_db.get_feed_pulse(hide_machine=False)) == {
        "h" * 64,
        "m" * 64,
    }


def test_liked_hides_machine_when_on_and_shows_off(seeded_db):
    assert _ids(seeded_db.get_feed_liked(hide_machine=True)) == {"h" * 64}
    assert _ids(seeded_db.get_feed_liked(hide_machine=False)) == {
        "h" * 64,
        "m" * 64,
    }


def test_filtered_hides_machine_when_on_and_shows_off(seeded_db):
    # the spam heuristic needs the author to have follows
    seeded_db.save_contacts(MACHINE_PK, [HUMAN_PK])
    seeded_db.save_contacts(HUMAN_PK, [MACHINE_PK])
    assert _ids(seeded_db.get_feed_filtered(hide_machine=True)) == {"h" * 64}
    assert _ids(seeded_db.get_feed_filtered(hide_machine=False)) == {
        "h" * 64,
        "m" * 64,
    }


def test_circle_hides_machine_when_on_and_shows_off(seeded_db):
    # Trusted Circle: owner 'oo' follows 'mid', 'mid' follows MACHINE_PK
    owner = "oo" * 32
    mid = "mm" * 32
    seeded_db.save_contacts(owner, [mid])
    seeded_db.save_contacts(mid, [MACHINE_PK, HUMAN_PK])
    assert _ids(seeded_db.get_feed_circle(owner, hide_machine=True)) == {"h" * 64}
    assert _ids(seeded_db.get_feed_circle(owner, hide_machine=False)) == {
        "h" * 64,
        "m" * 64,
    }


def test_legacy_null_machine_note_rows_stay_visible(db):
    # pre-migration rows carry NULL machine_note; COALESCE keeps them
    db.save_events([_ev("l" * 64, HUMAN_NOTE, pubkey=HUMAN_PK)])
    db.conn.execute("UPDATE events SET machine_note = NULL WHERE id = ?", ("l" * 64,))
    db.conn.commit()
    assert _ids(db.get_feed_global(hide_machine=True)) == {"l" * 64}


# -- live-prepend gate (FEED-FILTER follow-up) ---------------------------------
# The page queries above exclude flagged rows; this section pins the LIVE
# path: a heartbeat arriving while the user watches the feed must not
# prepend (toggle ON), must prepend (OFF), and the 'me' feed is never
# gated. Both live paths (single event in on_event_received, coalesced
# batch in _live_flush) decide membership through FeedSource.accepts, and
# the batch path additionally through main._live_accept_prepend - which is
# ast-extracted below and driven with a real source + recording fakes.

_MAIN_PATH = os.path.normpath(
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "src", "gnostr", "main.py"
    )
)


def _main_method(name):
    """ast-extract MainWindow.<name> from main.py source (house pattern,
    cf. tests/test_dm_ui_wiring._class_method): the imported MainWindow is
    a Mock under conftest's gi mocks, so the real body must be compiled
    from source."""
    src = open(_MAIN_PATH, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MainWindow"
    )
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name)
    ns = {"time": time}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), _MAIN_PATH, "exec"), ns)
    return ns[name]


class _LiveHarness:
    """Fake MainWindow self for _live_accept_prepend: real FeedSource under
    test, recording feed_model/feed_view. No is_live on the model (absent
    => treated live); _freshness_hold pinned in the past so kept rows
    reach prepend_new instead of the buffered path."""

    def __init__(self, source):
        self.prepended = []
        self.buffered = []
        self._model = SimpleNamespace(
            source=source, prepend_new=self._prepend, at_top=True
        )
        self.feed_view = SimpleNamespace(
            feed_model=self._model,
            buffered_new=self.buffered.append,
            flush_new=lambda: None,
        )
        self._freshness_hold = time.monotonic() - 10

    def _prepend(self, rows):
        self.prepended.extend(rows)
        return len(rows)

    def __call__(self, rows):
        _main_method("_live_accept_prepend")(self, rows)


def _machine_toggle(monkeypatch, value):
    """Deterministic feed-hide-machine: None routes through the hard
    fallback (_DEFAULTS => ON); True/False via a fake Gio.Settings."""
    from gnostr import shield_settings as cs

    if value is None:
        monkeypatch.setattr(cs, "_settings", lambda: None)
    else:
        monkeypatch.setattr(
            cs, "_settings", lambda: SimpleNamespace(get_boolean=lambda key: value)
        )


def test_hydrated_rows_surface_machine_note(seeded_db):
    # the live gate reads the flag off the hydrated row; position 10 in
    # _rows_to_events must surface it (0 for human, 1 for flagged)
    assert seeded_db.get_event_by_id("m" * 64)["machine_note"] == 1
    assert seeded_db.get_event_by_id("h" * 64)["machine_note"] == 0


def test_live_global_source_drops_machine_note_when_on(seeded_db, monkeypatch):
    _machine_toggle(monkeypatch, None)  # hard fallback = default ON
    src = make_source("global", seeded_db, "oo" * 32)
    assert src.accepts(seeded_db.get_event_by_id("m" * 64)) is False
    assert src.accepts(seeded_db.get_event_by_id("h" * 64)) is True


def test_live_global_source_keeps_machine_note_when_off(seeded_db, monkeypatch):
    _machine_toggle(monkeypatch, False)
    src = make_source("global", seeded_db, "oo" * 32)
    assert src.accepts(seeded_db.get_event_by_id("m" * 64)) is True


def test_live_ranked_global_sources_gate_too(seeded_db, monkeypatch):
    # pulse/filtered/liked/circle page queries already exclude flagged
    # rows; their live accepts must match
    _machine_toggle(monkeypatch, None)
    machine = seeded_db.get_event_by_id("m" * 64)
    for kw in (
        {},
        {"ranking": "pulse"},
        {"ranking": "filtered"},
        {"ranking": "liked"},
        {"ranking": "circle"},
    ):
        src = make_source("global", seeded_db, "oo" * 32, **kw)
        assert src.accepts(machine) is False, kw


def test_live_me_feed_never_gated(seeded_db, monkeypatch):
    _machine_toggle(monkeypatch, None)
    src = make_source("me", seeded_db, MACHINE_PK)
    assert src.accepts(seeded_db.get_event_by_id("m" * 64)) is True


def test_live_legacy_null_row_still_accepted(seeded_db, monkeypatch):
    # pre-migration NULL flag: hydrated row lacks the key entirely and
    # reads human, matching the queries' COALESCE(machine_note, 0)
    _machine_toggle(monkeypatch, None)
    seeded_db.conn.execute(
        "UPDATE events SET machine_note = NULL WHERE id = ?", ("m" * 64,)
    )
    seeded_db.conn.commit()
    row = seeded_db.get_event_by_id("m" * 64)
    assert "machine_note" not in row
    assert make_source("global", seeded_db, "oo" * 32).accepts(row) is True


def test_live_prepend_path_drops_machine_note_when_on(seeded_db, monkeypatch):
    # full decision path: the flagged row never reaches prepend_new, and
    # a pure-machine batch is dropped silently (no buffered count either)
    _machine_toggle(monkeypatch, None)
    h = _LiveHarness(make_source("global", seeded_db, "oo" * 32))
    h([seeded_db.get_event_by_id("m" * 64)])
    assert h.prepended == [] and h.buffered == []
    # a mixed batch keeps only the human row
    h([seeded_db.get_event_by_id("h" * 64), seeded_db.get_event_by_id("m" * 64)])
    assert [r["id"] for r in h.prepended] == ["h" * 64]


def test_live_prepend_path_keeps_machine_note_when_off(seeded_db, monkeypatch):
    _machine_toggle(monkeypatch, False)
    h = _LiveHarness(make_source("global", seeded_db, "oo" * 32))
    h([seeded_db.get_event_by_id("m" * 64)])
    assert [r["id"] for r in h.prepended] == ["m" * 64]


# -- FEED-FILTER2: Dec 2026 FuriPhone global samples -------------------------
# Seven unique machine signatures all leaked past the v1 rules (verified
# human against main @ 113abee). Verbatim content below; the classifier
# v2 rules (short-blob, pure-hex, bridge marker keys/values, presence
# ping + status pair) must catch every one.

BLOB_992_BASE64 = (
    "PII/nD9DWDBJJ7OZ49cmu0h/YnHwMejd9Sige/eVFMIfnUFoOv8faewRGon/cH1O"
    "OA3HxZoetL+uLwLJIazgt2t9+A5qijIHAS9pXgemUjCoXhXLMFXuLzkh4kdeJXzl"
    "b3UAA0kSrb8iAf/ww5mGYtfsfNmT9s3MTGeocErcOoF4DrFlXezgLI+hTsJ+/qA2"
    "ugMQ8iVJdVJEF9hVCoRmfHGUL7psypIBvVvBQG1Ob6OP8H+r8zRjhQN0aismu86G"
    "GncMxUz3B4D6ZvrCmP7RNK7tNPrzqn2E1b4soG84bER7Wa0QTQ5Cb3NtjTGEEuJF"
    "ry5w3UvLaUbN1h351k9Tr7husVn27IGXZfhyAyh0F9mLYe6DeLRQxdTay3J0z0fM"
    "tfzuSBkZs1cXJC3rorhsekoMZQADZHwhunlx9lINK4ZFAoljtSdwMnckW2fBXYEX"
    "TvrTo8oJRqmHM1O3h6m/c0UAfbZCLM2rNekWY1vBva5fRBy4OKpO9yq3pUp4mVam"
    "tKL8RWgv7N/rYLoXCtHR3c3//WK9wLRUu3uZ27aCvXnXt2eF3/RdkYK7gFfTWik3"
    "SrIwaCTLk+1IcvGrumj9/B729kLTNljtcCYqLQTxHsk1WpDG3Lm11wCE79eVxDo3"
    "8+1EiAJuRh6Kt44FVD6EiZmEyQSbdQIICH/7FrjRWcWl1VM/x37qv1tW2PRI202o"
    "PcuRRuWbH3pfNU28ZG+AUI7DrqwgZBbAyTBO+ac0oJ1GIhgk6OLNkiAeA1zmUZvF"
    "Qex/xRTzveZPGOJ0RxxajySJ8Npt0cNOxAQTqLXECtWFRV2HuJIvxCRct0ofVxut"
    "3SNZ6k6P390xkzjZ56z9VaGkYSyH3fMP7l90Gog5uBJNqb/TC+YCr6wvPELSFEYt"
    "7BWaMhecbJPhq2rBW4dwNZMyif2Bt6cIzLNQyf/DUaPgmPmbxJFC7ZiAsp8znO0o"
    "nIUx5lRT/LXz3rkSBtjEo9yY8RWLeA=="
)

BRIDGE_TG_PING = (
    '{"id":"de026f40-7bd3-4829-83e8-58e5e64bab1d","ts":1798283302430,'
    '"tp":"TG_PING","c":"BRIDGE","f":0,"st":0,"rk":0,"to":"ALL",'
    '"rm":"ZONE-PUBLIC","rad":40}'
)

BRIDGE_SYNC_REQ = (
    '{"id":"870a1348-c53b-46e2-a5ea-e61ca73d9659","ts":1798283266534,'
    '"tp":"SYNC_REQ","c":"SHAMAN","f":4,"st":0,"rk":0,"to":"ALL",'
    '"rm":"ZONE-PUBLIC","m":"Запрос синхронизации","rad":40}'
)

PRESENCE_PING = (
    '{"id":"p1798283290226530","n":"محمد","t":"",' '"ts":1798283290226,"ty":"p"}'
)

PRESENCE_STATUS_ONLINE = '{"username": "jetyusuf", "status": "online"}'

BLOB_128_BASE64 = (
    "UDJQTQMm+LssXlYAivSwuLc6j3UEqaLH7iy8fPBEvhAd9CvhzQO8e5phWre8e5phka"
    "+8e5phr5EAAABjay+gGmBZUgcBnXLGz5hYLzEDUziMTVY59wWbsiTgPAIIKYEJ"
)

HEX_ID_48 = "792d70fb1cae3986e681982ccf7629cbdea93c981695e7ad"


def test_blob_992_base64_is_machine():
    # just UNDER the old _ENCODED_MIN_LEN=1000 floor; the short-blob
    # rule (len>=64, zero whitespace, base64 alphabet, letters+digits)
    # catches it.
    assert len(BLOB_992_BASE64) == 992
    assert is_machine_note(BLOB_992_BASE64) is True


def test_bridge_tg_ping_is_machine():
    assert is_machine_note(BRIDGE_TG_PING) is True


def test_bridge_sync_req_is_machine():
    # same bridge shape, SYNC_REQ transport + human-readable message
    # field - marker VALUES (TG_PING/SYNC_REQ/ZONE-PUBLIC) fire even
    # if the marker-key count ever changes.
    assert is_machine_note(BRIDGE_SYNC_REQ) is True


def test_presence_ping_ty_p_is_machine():
    assert is_machine_note(PRESENCE_PING) is True


def test_presence_status_online_is_machine():
    assert is_machine_note(PRESENCE_STATUS_ONLINE) is True


def test_blob_128_base64_is_machine():
    # spaceless base64 with repeated 'e5ph' substrings, far under the
    # 1000 floor.
    assert len(BLOB_128_BASE64) == 128
    assert is_machine_note(BLOB_128_BASE64) is True


def test_bare_hex_id_is_machine():
    assert len(HEX_ID_48) == 48
    assert is_machine_note(HEX_ID_48) is True


# -- human regressions for the new short-blob / hex rules ---------------------


def test_url_only_post_is_human():
    # a single long URL (no spaces) must survive the short-blob rule
    url = (
        "https://livingonlinux.tech/posts/2026/12/"
        "why-i-switched-to-hyprland-and-never-looked-back"
    )
    assert len(url) >= 64
    assert is_machine_note(url) is False


def test_schemeless_url_post_is_human():
    # FEED-FILTER3: a schemeless URL has no '://' and no scheme prefix, and
    # the dot is its only non-base64 char (slashes/hyphens ARE base64
    # chars), so it used to pass the short-blob rule. The dot exemption
    # keeps domain/path bodies human.
    url = (
        "livingonlinux.tech/posts/2026/12/"
        "why-i-switched-to-hyprland-and-never-looked-back-ok"
    )
    assert len(url) >= 64
    assert is_machine_note(url) is False
    # two-dot domain variant (multi-level TLD): same shape, more dots
    url2 = (
        "www.example.com/posts/2026/12/"
        "why-i-switched-to-hyprland-and-never-looked-back"
    )
    assert len(url2) >= 64
    assert is_machine_note(url2) is False
    # dotted filename with digits and letters both present
    url3 = "files.example.co.uk/uploads/2026/12/why-i-switched-to-hyprland-final.png"
    assert len(url3) >= 64
    assert is_machine_note(url3) is False


def test_word_repeat_post_is_human():
    # spaceless repeated word: base64 alphabet, but no digits (the
    # bare-word guard) - stays human.
    assert is_machine_note("ab" * 40) is False
    # spaced word salad stays human via the whitespace test
    assert is_machine_note("the quick brown fox jumps over the lazy dog " * 5) is False


def test_hex_without_digits_is_human():
    # pure hex but no digits: same bare-word guard as the blob rule
    assert is_machine_note("abcdef" * 8) is False


# -- FEED-FILTER4: Dec 2026 Telegram-bridge + JWK handshake samples ----------
# Two new machine families leaked past v2 (all six verified to return
# False against main @ 1c907e2). Constants below are VERBATIM raw bytes
# from the global-feed capture (output.txt lines 1030-1041), generated
# programmatically — do not hand-edit (phone digits render masked in
# terminal output but are full E.164 numbers in the raw notes).

SYNC_PACKET_AR_1 = (
    '{"fromId":"7970937355","fromAlias":"مُثابر مجهول #930","roomCode":"CXP-6287","action":"SYNC_PACKET",'
    '"payload":{"type":"msg","msg":{"id":"m-1798390541450-0nvr","ts":1798390541450,"kind":"text",'
    '"text":"فهمت هالفقرة تماماً ✅"}}}'
)
SYNC_PACKET_AR_2 = (
    '{"fromId":"7970937355","fromAlias":"مُثابر مجهول #930","roomCode":"CXP-6287","action":"SYNC_PACKET",'
    '"payload":{"type":"msg","msg":{"id":"m-1798390536059-l9vh","ts":1798390536059,"kind":"text",'
    '"text":"فهمت هالفقرة تماماً ✅"}}}'
)
SYNC_PACKET_AR_3 = (
    '{"fromId":"7970937355","fromAlias":"مُثابر مجهول #930","roomCode":"CXP-6287","action":"SYNC_PACKET",'
    '"payload":{"type":"msg","msg":{"id":"m-1798390533622-won0","ts":1798390533622,"kind":"text",'
    '"text":"فهمت هالفقرة تماماً ✅"}}}'
)
SYNC_PACKET_AR_4 = (
    '{"fromId":"7970937355","fromAlias":"مُثابر مجهول #930","roomCode":"CXP-6287","action":"SYNC_PACKET",'
    '"payload":{"type":"msg","msg":{"id":"m-1798390532907-qajf","ts":1798390532907,"kind":"text",'
    '"text":"فهمت هالفقرة تماماً ✅"}}}'
)
JWK_HANDSHAKE_MANA = (
    '{"k":"h","from":"+201000000002","pub":{"crv":"P-256","ext":true,"key_ops":[],"kty":"EC",'
    '"x":"3wCmoxmtFX7qVKvkT1lll7v8i6ex_hGtIAThmryrj44",'
    '"y":"EsrxFgfu5SyLKUgJ1SQfBHPRfaeVXWYrHJ_wCfOUawI"},"name":"منى","avatar":""}'
)
JWK_HANDSHAKE_AHMED = (
    '{"k":"h","from":"+201000000001","pub":{"crv":"P-256","ext":true,"key_ops":[],"kty":"EC",'
    '"x":"3wCmoxmtFX7qVKvkT1lll7v8i6ex_hGtIAThmryrj44",'
    '"y":"EsrxFgfu5SyLKUgJ1SQfBHPRfaeVXWYrHJ_wCfOUawI"},"name":"أحمد","avatar":""}'
)


def test_sync_packet_verbatim_is_machine():
    # Telegram-bridge sync envelope: the "type" is NESTED inside payload
    # (the v1 rule wants a top-level string type) and the inner text is
    # short human Arabic (prose guard never fires) — the
    # action=="SYNC_PACKET" value signature is what catches it.
    for text in (
        SYNC_PACKET_AR_1,
        SYNC_PACKET_AR_2,
        SYNC_PACKET_AR_3,
        SYNC_PACKET_AR_4,
    ):
        assert is_machine_note(text)


def test_sync_packet_long_arabic_still_machine():
    # The value signature runs BEFORE the prose guard: a bridge message
    # over the prose threshold must still classify as machine.
    long_ar = "كلام طويل " * 40  # > 280 chars of human-looking Arabic
    text = json.dumps(
        {
            "fromId": "7970937355",
            "fromAlias": "مُثابر مجهول #930",
            "roomCode": "CXP-6287",
            "action": "SYNC_PACKET",
            "payload": {"type": "msg", "msg": {"kind": "text", "text": long_ar}},
        },
        ensure_ascii=False,
    )
    assert is_machine_note(text)


def test_jwk_handshake_verbatim_is_machine():
    # WhatsApp-style JWK handshake: JWK fingerprint (crv+kty+key_ops
    # together) and the k:"h" short code beside from/pub.
    assert is_machine_note(JWK_HANDSHAKE_MANA)
    assert is_machine_note(JWK_HANDSHAKE_AHMED)


def test_jwk_handshake_signatures_individually():
    # Each value signature alone is machine-only.
    assert is_machine_note(
        '{"pub":{"crv":"P-256","kty":"EC","key_ops":[],"x":"AAA","y":"BBB"}}'
    )  # JWK fingerprint
    assert is_machine_note('{"k":"h","from":"+201012346789"}')  # k:"h" + from


def test_feed_filter4_human_guards_stay_human():
    # The bridge relays HUMAN Arabic text — the text alone, or human
    # JSON that merely mentions a full phone number, must stay visible
    # (no phone-based signature exists on purpose: humans post numbers).
    assert is_machine_note("فهمت هالفقرة تماماً ✅") is False
    assert (
        is_machine_note(
            '{"name": "Ahmed", "phone": "+201012346789", "note": "call me back please"}'
        )
        is False
    )
    # A bare k:"h" (no from/pub companion) is too generic to flag.
    assert is_machine_note('{"k":"h"}') is False
    # One bridge-ish key alone stays human (quantified-keys rule).
    assert is_machine_note('{"roomCode": "CXP-6287", "note": "great room!"}') is False


# --- FEED-FILTER5: Druns bridge encrypted DMs published as public notes ---

# Real capture shape (~/Briefcase/output.txt, Dec 2026): the bridge topic
# in "t", the stringified JWE in "b" (inner {e,f,t,iv,c,pk:{JWK}}).
_DRUNS_SAMPLE = (
    '{"t":"druns_v3/druns-global-network-v2/chat/dm/uid_11c0629a904b39aa'
    '/uid_jzmpc40toolw","b":"{\\"e\\":1,\\"f\\":\\"uid_jzmpc40toolw\\",'
    '\\"t\\":\\"uid_11c0629a904b39aa\\",\\"iv\\":\\"sU5zwLeaxZDl2PTk\\",'
    '\\"c\\":\\"AkoJO78p5s+nuH7RxI03wou1Yy6GST5OZF8NeS0Nj2KL3OI5w7F3K5An'
    'i+kARFuedfZLtZMX63k49Ia6ybs3m12Wc63/XixeNqHF41LbdQdvOQbuCdJN+VyQKUE'
    '1yTl0Dzw6/d4d0N0yaiv93Kc/4sqt0PwWV4zPKX8YClEWRnJPcA2IDt0OjDtUDhBLDo'
    'vOPcLun2eJX1C9iUhO4h0EA0wGp/VDpI3MayqYLMMAsGouKMUnStak9p+2VRwB54KXr'
    'cKxYr6OLbm0mqszPqLjCgDOGt/MgSTZUETAb/TNn24DCzEGiDs17GMI4EqTyD7noAFU'
    'tfsQt6buEdt+QLsGbUJvI2OaM37CUpz8GMfR0HoNHXztBLpbRBK1CGNAVArjMr6SucO'
    '+q6XXUA1jCjZJCwxeRV8csTJUxPhn3FAAu5ALxqMP2bdmBqLm7Ydeq+fEbev1MRxofm'
    'XbZwdtBxco2gde2xY7SP8Yn5pIPOvHdL1SOIRfKKA15AFzUqO+KG+2h50GEm27yzJ9v'
    'wpW4OgsnRMTlUYAFoQVgVzFphsOT6YCaU96HudZFsy8vrRDKTh2E6tTqcN/WSKVskie'
    '+1volUffNNkZrd1oTu2K6nwZFNVhVxZIL2OyzffAB+SSrPAPemdwMMWKwf6Cn3tcDgIv'
    '4KrC5IvaHfPp2j0PigLz7FUEogEZ0z5I/eiX2zP0s2jdTzRgpWN5N7yhGVX3k264x0uR'
    'Fp5Msw6fyr6DCxwFQjY1uopJBTUXhPXVIa9CfBGNx378TpYij429IfTX18CF41EjqZWm'
    'G0Zf8/QaKd8MZy1NsDjTMDpXjCUy4Efh2kMr8mW0tj6HRGdV1RY8mozIkdFwDoNzmhfN'
    'O/2FOiBkvW8nMhiu5EdBIjKhRpQJwrrXvXMfOlZPoAx4wg/5n/QHsK8kxr1k7IfgkvJC'
    '4NIDc5Szb4IHDzdgreDfvjevp+C9uiJaeBz2FEUi3kO0nkkL51zUW2g5D5nC7fNprcR+m'
    'wYh8e26MdwXo++j3/1WHXDI0//iSCtKy/b6UJy0H4gfihRbOS7id1EDECxvAoywfvWaZ3I=\\",'
    '\\"pk\\":{\\"kty\\":\\"EC\\",\\"crv\\":\\"P-256\\",\\"x\\":\\"QZRIbZs1'
    '7ZM1UToPHB06FvWkuDuCN9_MJIz6xTY6a08\\",\\"y\\":\\"VxwnYLM2EomkGvecEjKn'
    'EMWZRt1oM0mu5-50q2PY3-o\\"}}"}'
)


def test_feed_filter5_druns_jwe_envelopes_are_machine():
    assert is_machine_note(_DRUNS_SAMPLE) is True
    # Minimal shape: any top-level string value that parses to a dict
    # with iv+c is a JWE envelope.
    assert is_machine_note('{"x":"{\\"iv\\":\\"a\\",\\"c\\":\\"b\\"}"}') is True


def test_feed_filter5_human_guards_stay_human():
    # A human note merely mentioning iv/c keys as prose stays visible.
    assert is_machine_note('{"note": "iv and c are my favorite letters"}') is False
    # Stringified JSON WITHOUT the JWE pair (no 'c') stays human.
    assert is_machine_note('{"share": "{\\"mood\\": \\"great day\\"}"}') is False
    # A dict value (not stringified) with iv+c alone is one marker key
    # short of any rule and no long prose: the {type:...} rule governs,
    # not the nested-JWE rule — shape must not over-fire on plain nesting.
    assert is_machine_note('{"payload": {"iv": "a", "note": "hi"}}') is False
