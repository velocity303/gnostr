"""Mute Carrier Bridge (NIPW-2026-12-07 proposal P3, spec
nipw-mute-carrier-bridge-v1).

A followed friend's PUBLIC kind-10000 mute list acts as a second carrier:
separate follow-only snapshot REQs ({"kinds":[10000],"authors":[friend],
"limit":1} — kind-10000 is non-addressable, so a 10026 cannot a-tag it),
each parsed list handed to the pinned filter ABI as an additional list_id
'friend:<pubkey>' so house priority order (own list first) and the total-cap
guard apply unchanged. Flag friend-mute-bridge, DEFAULT OFF: flag-off is
byte-for-byte the pre-feature app.

Acceptance = vectors_20261207.json v3 (byte-exact friend event id, cap_used
2000, truncated false, hit hidden / miss visible). Harness = the
test_community_shield ast pattern (mock-gi turns NostrClient/MainWindow
into Mocks, so methods are extracted and run against fakes; real Database
for persistence).
"""

import ast
import hashlib
import json
import os
import re
import time
import traceback
import types
from unittest.mock import MagicMock

import pytest

import gnostr
import gnostr.shield_settings as shield_settings
from gnostr import nip51
from gnostr.nostr_utils import compute_event_id, get_public_key, sign_event

SRC = os.path.join(os.path.dirname(__file__), "..", "src", "gnostr")
CLIENT_PATH = os.path.join(SRC, "client.py")
MAIN_PATH = os.path.join(SRC, "main.py")
DIALOGS_PATH = os.path.join(SRC, "dialogs.py")
GSCHEMA_PATH = os.path.join(
    os.path.dirname(__file__),
    "..",
    "data",
    "tech.livingonlinux.gnostr.gschema.xml",
)

# ------------------------------------------------------------- v3 vectors
# vectors_20261207.json v3_mute_bridge — byte-exact, never recomputed-and-
# accepted: these constants are the spec.
FRIEND_PRIV = hashlib.sha256(b"mute-bridge-friend-key").hexdigest()
FRIEND_PUBKEY = "8d5b3d52b0eac797376687fc9fe32e838620ca1b60cf4f362850d549c5b63e2e"
FRIEND_EVENT_ID = "09a82e2bbfd3e4d530d5dc7f4e5c8a5e4326f7b4246def5cdef8f1d9b45b7a29"
FRIEND_TAGS = [["word", "crypto scam"], ["t", "giveaway"]]
THIRD_AUTHOR = hashlib.sha256(b"mute-bridge-third-author").hexdigest()
HIT_EVENT = {
    "pubkey": THIRD_AUTHOR,
    "kind": 1,
    "created_at": 1764900100,
    "tags": [["t", "ads"]],
    "content": "Visit CRYPTO SCAM giveaway now",
}
MISS_EVENT = {
    "pubkey": THIRD_AUTHOR,
    "kind": 1,
    "created_at": 1764900101,
    "tags": [],
    "content": "quiet linux thoughts",
}


def _friend_event():
    """Regenerate the v3 friend kind-10000 exactly as the vector generator
    did (repo mute_list_build + compute_event_id + sign_event)."""
    ev, cap_used, truncated = nip51.mute_list_build(
        FRIEND_PUBKEY,
        {"p": [], "word": ["crypto scam"], "t": ["giveaway"], "e": []},
        write_caps=None,
        created_at=1764900000,
    )
    ev["id"] = compute_event_id(ev)
    sign_event(ev, FRIEND_PRIV)
    return ev, cap_used, truncated


def _row(ev):
    """FeedModel row shape (tags as JSON text) for feed-filter tests."""
    return {
        "id": ev.get("id", ""),
        "pubkey": ev["pubkey"],
        "kind": ev["kind"],
        "created_at": ev["created_at"],
        "content": ev["content"],
        "tags": json.dumps(ev["tags"]),
    }


# ---------------------------------------------------------------- fixtures
def _flags(monkeypatch, community=False, bridge=False):
    vals = {"community-shield": community, "friend-mute-bridge": bridge}
    monkeypatch.setattr(
        shield_settings,
        "shield_get",
        lambda key, fallback=None: vals.get(key, False),
    )


@pytest.fixture
def bridge_on(monkeypatch):
    _flags(monkeypatch, bridge=True)


@pytest.fixture
def both_on(monkeypatch):
    _flags(monkeypatch, community=True, bridge=True)


@pytest.fixture
def flags_off(monkeypatch):
    _flags(monkeypatch)


# ----------------------------------------------------------------- harness
class _SyncThread:
    """Harness seam: fetch_friend_mute_lists moved its DB read + REQ fan-out
    onto a worker thread (GNOSTR-MAINSTALL); the stub runs the body inline so
    the existing synchronous assertions stay deterministic. The off-thread
    behaviour itself is guarded in tests/test_mainstall.py."""

    def __init__(self, target=None, daemon=None):
        self._target = target

    def start(self):
        self._target()


def _extract(path, class_name, method_name):
    """ast-extract one method and exec it against a hand-built namespace
    (house pattern, tests/test_community_shield.py) — mock-gi turns the
    GTK-bound classes into Mocks, so the module cannot be imported whole."""
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    ns = {
        "json": json,
        "gnostr": gnostr,
        "nip51": nip51,
        "shield_settings": shield_settings,
        "time": time,
        "os": os,
        "re": re,
        "traceback": traceback,
        "threading": types.SimpleNamespace(Thread=_SyncThread),
        "GLib": types.SimpleNamespace(
            idle_add=lambda fn, *a, **k: fn(*a, **k),
            timeout_add=lambda ms, fn, *a: fn(*a),
        ),
    }
    exec(compile(ast.Module(body=[fn], type_ignores=[]), path, "exec"), ns)
    return ns[method_name]


class FakeClient:
    def __init__(self, db=None, pubkey="a" * 64):
        self.db = db if db is not None else MagicMock()
        self.my_pubkey = pubkey
        self.my_privkey = "b" * 64
        self.requests = []
        self.emitted = []
        self.relays = ["wss://nos.lol"]
        self.seen_events = set()
        self.metrics = {}

    def request_once(self, sub_id, filters):
        self.requests.append((sub_id, filters))
        return True

    def _read_relays(self):
        return list(self.relays)

    def _shield_on(self):
        return bool(shield_settings.shield_get("community-shield"))

    def _friend_bridge_on(self):
        return bool(shield_settings.shield_get("friend-mute-bridge"))

    def emit(self, name, *args):
        self.emitted.append((name, args))

    def _buffer_event(self, ev):
        pass

    def _maybe_save_pubkey(self, ev):
        pass

    def _maybe_capture_media(self, ev, raw=None):
        pass


def _client_method(name, *helpers):
    fn = _extract(CLIENT_PATH, "NostrClient", name)

    def run(*args, **kwargs):
        client = args[0]
        for helper in ("_friend_bridge_on", "get_ref_id") + helpers:
            if not hasattr(client, helper):
                setattr(
                    client,
                    helper,
                    _extract(CLIENT_PATH, "NostrClient", helper).__get__(client),
                )
        return fn(*args, **kwargs)

    return run


def _db(tmp_path):
    """Real Database under a temp user-data dir (house pattern) — friend
    lists live in client_state rows; a fake db would test nothing."""
    from gi.repository import GLib

    from gnostr.database import Database

    GLib.get_user_data_dir = lambda: str(tmp_path / "data")
    return Database()


def _window(db):
    class FakeWindow:
        def __init__(self):
            self.db = db
            self.client = MagicMock()
            self.pub_key = "a" * 64
            self.active_feed_type = "following"
            self.feed_view = MagicMock()
            self._shield_state = None
            self._shield_signature = None
            self._shield_rebind_pending = False
            self.rebinds = []

        def switch_feed(self, feed_type):
            self.rebinds.append(feed_type)

    def method(name):
        m = _extract(MAIN_PATH, "MainWindow", name).__get__(window)
        setattr(window, name, m)
        return m

    window = FakeWindow()
    window._method = method
    for helper in (
        "_shield_active_sets",
        "_schedule_shield_rebind",
        "shield_hidden_reason",
        # GNOSTR-MAINSTALL: _shield_active_sets / _on_mute_sets_signal now
        # route through these helpers via self.
        "_shield_read_state",
        "_shield_signature_of",
        "_shield_overlay_of",
        "_shield_compute_state",
        "_shield_recompute_async",
    ):
        method(helper)
    return window


# ================================================= v3 acceptance vectors
def test_v3_friend_event_byte_exact():
    ev, cap_used, truncated = _friend_event()
    assert get_public_key(FRIEND_PRIV) == FRIEND_PUBKEY
    assert ev["id"] == FRIEND_EVENT_ID
    assert ev["pubkey"] == FRIEND_PUBKEY
    assert ev["kind"] == 10000
    assert ev["tags"] == FRIEND_TAGS
    assert cap_used == 2000
    assert truncated is False


def test_v3_pinned_abi_hidden_results():
    """apply_mute_filter (pinned ABI) on the parsed friend list: the CRYPTO
    SCAM candidate is hidden, the quiet post is not."""
    ev, _cap, _trunc = _friend_event()
    state = nip51.parse_mute_event(ev)
    assert nip51.apply_mute_filter(state, HIT_EVENT) is True
    assert nip51.apply_mute_filter(state, MISS_EVENT) is False


def test_v3_bridge_record_flows_through_mute_set_match():
    """Friend list as an additional list_id 'friend:<pubkey>' through the
    same mute_set_match ABI #77 shipped: origin provenance 'friend', own
    list still wins when both match."""
    ev, _cap, _trunc = _friend_event()
    rec = nip51.parse_friend_mute_list(ev)
    assert rec["list_id"] == "friend:" + FRIEND_PUBKEY
    assert rec["coord"] == "friend:" + FRIEND_PUBKEY
    assert rec["origin"] == "friend"
    empty = {"p": set(), "word": set(), "t": set(), "e": set()}
    m = nip51.mute_set_match(empty, [rec], HIT_EVENT)
    assert m is not None and m.origin == "friend"
    assert m.tag_type == "word" and m.value == "crypto scam"
    assert m.set_author == FRIEND_PUBKEY
    assert nip51.mute_set_match(empty, [rec], MISS_EVENT) is None
    # house priority order: own list first, own match wins the attribution
    own = {"p": set(), "word": {"crypto scam"}, "t": set(), "e": set()}
    m2 = nip51.mute_set_match(own, [rec], HIT_EVENT)
    assert m2.origin == "own"


def test_bridge_total_cap_guard_applies_unchanged():
    """The overlay cap is the same guard: a friend list past the cap is
    dropped whole, exactly like a subscribed set."""
    ev, _cap, _trunc = _friend_event()
    rec = nip51.parse_friend_mute_list(ev)
    active, dropped, total = nip51.overlay_sets([rec], cap=1)
    assert active == [] and dropped == 1 and total == 0
    active, dropped, total = nip51.overlay_sets([rec], cap=2)
    assert [r["list_id"] for r in active] == ["friend:" + FRIEND_PUBKEY]
    assert dropped == 0 and total == 2


# ================================================= pure bridge helpers
def test_friend_list_id_shape():
    assert nip51.friend_list_id(FRIEND_PUBKEY.upper()) == "friend:" + FRIEND_PUBKEY
    assert nip51.friend_list_id("nope") == ""
    assert nip51.friend_list_id("") == ""


def test_friend_bridge_reqs_pinned_shape():
    self_pk = "a" * 64
    reqs = nip51.friend_bridge_reqs(
        [FRIEND_PUBKEY.upper(), self_pk, "zz", FRIEND_PUBKEY], self_pubkey=self_pk
    )
    # one follow-only snapshot REQ per friend; self, non-hex and dupes gone
    assert reqs == [{"kinds": [10000], "authors": [FRIEND_PUBKEY], "limit": 1}]


def test_parse_friend_mute_list_public_tags_only():
    """A friend's private entries are NIP-44-encrypted in content — unread-
    able by design, never an error: only public word/t/p/e tags parse."""
    ev, _cap, _trunc = _friend_event()
    ev["content"] = "bobsyouruncle##[encrypted to friend]"
    rec = nip51.parse_friend_mute_list(ev)
    assert rec["state"]["word"] == {"crypto scam"}
    assert rec["state"]["t"] == {"giveaway"}
    assert nip51.parse_friend_mute_list({"kind": 1, "pubkey": FRIEND_PUBKEY}) is None
    assert nip51.parse_friend_mute_list({"kind": 10000, "pubkey": "zz"}) is None


def test_hidden_reason_label_pinned_copy():
    ev, _cap, _trunc = _friend_event()
    rec = nip51.parse_friend_mute_list(ev)
    empty = {"p": set(), "word": set(), "t": set(), "e": set()}
    m = nip51.mute_set_match(empty, [rec], HIT_EVENT)
    assert (
        nip51.hidden_reason_label(m, "alice")
        == "hidden by word 'crypto scam' from @alice's mute list"
    )
    # no petname: hex prefix fallback, still 'mute list' copy
    assert nip51.hidden_reason_label(m, "") == (
        f"hidden by word 'crypto scam' from @{FRIEND_PUBKEY[:8]}'s mute list"
    )
    own = {"p": set(), "word": {"crypto scam"}, "t": set(), "e": set()}
    m_own = nip51.mute_set_match(own, [], HIT_EVENT)
    assert nip51.hidden_reason_label(m_own) == "hidden by word 'crypto scam'"
    assert nip51.hidden_reason_label(None) == ""


# ================================================= flag discipline
def test_flag_default_off_in_gschema_and_settings():
    schema = open(GSCHEMA_PATH, encoding="utf-8").read()
    m = re.search(
        r'<key name="friend-mute-bridge" type="b">\s*<default>(.*?)</default>',
        schema,
    )
    assert m and m.group(1).strip() == "false"
    assert shield_settings.DEFAULT_FRIEND_MUTE_BRIDGE is False
    assert shield_settings._DEFAULTS["friend-mute-bridge"] is False


def test_flag_off_settings_hard_fallback_is_false(monkeypatch):
    # no GSettings schema available -> shield_get falls back to the module
    # default, which must be False (DEFAULT OFF is the contract).
    monkeypatch.setattr(shield_settings, "_settings", lambda: None)
    assert shield_settings.shield_get("friend-mute-bridge") is False


# ================================================= client wiring
def test_client_fetch_flag_off_is_inert(flags_off):
    client = FakeClient()
    _client_method("fetch_friend_mute_lists")(client)
    assert client.requests == []
    client.db.get_following_list.assert_not_called()


def test_client_fetch_flag_on_one_snapshot_req_per_friend(bridge_on):
    client = FakeClient()
    client.db.get_following_list.return_value = [FRIEND_PUBKEY, client.my_pubkey]
    _client_method("fetch_friend_mute_lists")(client)
    assert [f for _sid, f in client.requests] == [
        {"kinds": [10000], "authors": [FRIEND_PUBKEY], "limit": 1}
    ]
    client.db.get_following_list.assert_called_once_with(client.my_pubkey)


def test_client_fetch_debounced_but_forced(bridge_on):
    client = FakeClient()
    client.db.get_following_list.return_value = [FRIEND_PUBKEY]
    fetch = _client_method("fetch_friend_mute_lists")
    fetch(client)
    assert len(client.requests) == 1
    fetch(client)  # 60 s debounce: login fires first-connect + own contacts
    assert len(client.requests) == 1
    fetch(client, force=True)  # flag flip bypasses
    assert len(client.requests) == 2


def test_client_ingest_followed_friend_persists_and_emits(bridge_on, tmp_path):
    db = _db(tmp_path)
    client = FakeClient(db=db)
    db.get_following_list = lambda pk: [FRIEND_PUBKEY]
    ev, _cap, _trunc = _friend_event()
    _client_method("_handle_event")(client, dict(ev), None)
    stored = db.get_friend_mute_lists()
    assert list(stored) == ["friend:" + FRIEND_PUBKEY]
    rec = stored["friend:" + FRIEND_PUBKEY]
    assert rec["origin"] == "friend" and rec["id"] == FRIEND_EVENT_ID
    assert "crypto scam" in rec["state"]["word"]
    assert ("friend-lists-updated", (FRIEND_PUBKEY,)) in client.emitted


def test_client_ingest_gated_on_follow_set_and_flag(bridge_on, tmp_path):
    db = _db(tmp_path)
    client = FakeClient(db=db)
    db.get_following_list = lambda pk: []  # stranger's list
    ev, _cap, _trunc = _friend_event()
    _client_method("_handle_event")(client, dict(ev), None)
    assert db.get_friend_mute_lists() == {}
    assert not any(n == "friend-lists-updated" for n, _ in client.emitted)


def test_client_ingest_flag_off_inert(flags_off, tmp_path):
    db = _db(tmp_path)
    client = FakeClient(db=db)

    def _no_read(pk):
        raise AssertionError("flag-off must not read the follow set")

    db.get_following_list = _no_read
    ev, _cap, _trunc = _friend_event()
    _client_method("_handle_event")(client, dict(ev), None)
    assert db.get_friend_mute_lists() == {}
    assert not any(n == "friend-lists-updated" for n, _ in client.emitted)


def test_client_own_10000_never_enters_friend_store(both_on, tmp_path):
    db = _db(tmp_path)
    client = FakeClient(db=db, pubkey=FRIEND_PUBKEY)
    client.my_privkey = FRIEND_PRIV
    ev, _cap, _trunc = _friend_event()
    _client_method("_handle_event")(client, dict(ev), None)
    assert db.get_friend_mute_lists() == {}  # own branch owns it
    assert db.get_mute_state() is not None


def test_client_flag_flip_pulls(bridge_on):
    client = FakeClient()
    client.db.get_following_list.return_value = [FRIEND_PUBKEY]
    fetch = _client_method("fetch_friend_mute_lists")
    client.fetch_friend_mute_lists = lambda force=False: fetch(client, force)
    _client_method("on_shield_setting_changed")(client, "friend-mute-bridge")
    assert [f for _sid, f in client.requests] == [
        {"kinds": [10000], "authors": [FRIEND_PUBKEY], "limit": 1}
    ]


# ================================================= db persistence
def test_db_friend_list_replaceable_upsert(tmp_path):
    db = _db(tmp_path)
    ev, _cap, _trunc = _friend_event()
    rec = nip51.parse_friend_mute_list(ev)
    db.set_friend_mute_list(rec)
    stale = dict(rec, created_at=rec["created_at"] - 1, id="s" * 64)
    db.set_friend_mute_list(stale)  # lagging relay copy must not win
    assert db.get_friend_mute_lists()[rec["list_id"]]["id"] == FRIEND_EVENT_ID
    fresh = dict(rec, created_at=rec["created_at"] + 1, id="f" * 64)
    db.set_friend_mute_list(fresh)
    assert db.get_friend_mute_lists()[rec["list_id"]]["id"] == "f" * 64
    db.set_friend_mute_list(None)  # never a partial write
    assert list(db.get_friend_mute_lists()) == [rec["list_id"]]


# ================================================= MainWindow wiring
def test_window_both_flags_off_no_filter_no_db_reads(flags_off):
    win = _window(MagicMock())
    # mute-ux-v1 §4.3 (Q1 update): the OWN mute list is now always
    # evaluated, so `is None` holds only for an EMPTY own list; the fake
    # db's MagicMock mute state would otherwise look non-empty. Overlay
    # tiers must still contribute nothing (no friend-list reads below).
    win.db.get_mute_state.return_value = {
        "p": set(),
        "word": set(),
        "t": set(),
        "e": set(),
    }
    assert win._method("shield_feed_filter")() is None
    win.db.get_friend_mute_lists.assert_not_called()
    assert win._method("_on_mute_sets_signal")("c", "coord") is None
    win.db.get_friend_mute_lists.assert_not_called()


def test_window_bridge_on_shield_off_hides_friend_matches(bridge_on, tmp_path):
    db = _db(tmp_path)
    ev, _cap, _trunc = _friend_event()
    db.set_friend_mute_list(nip51.parse_friend_mute_list(ev))
    win = _window(db)
    filt = win._method("shield_feed_filter")()
    assert callable(filt)
    assert filt(_row(HIT_EVENT)) is True
    assert filt(_row(MISS_EVENT)) is False
    # shield OFF: the subscribed-set tables are never consulted
    db.get_subscribed_mute_sets = MagicMock(side_effect=AssertionError("no read"))
    win._shield_signature = None
    assert win._method("shield_feed_filter")() is not None


def test_window_hidden_reason_uses_petname(bridge_on, tmp_path):
    db = _db(tmp_path)
    ev, _cap, _trunc = _friend_event()
    db.set_friend_mute_list(nip51.parse_friend_mute_list(ev))
    db.save_profile(
        FRIEND_PUBKEY, json.dumps({"display_name": "alice", "name": "alice"}), 1
    )
    win = _window(db)
    assert win._method("shield_hidden_reason")(_row(HIT_EVENT)) == (
        "hidden by word 'crypto scam' from @alice's mute list"
    )
    assert win._method("shield_hidden_reason")(_row(MISS_EVENT)) == ""


def test_window_flag_flip_bridge_rebinds(bridge_on):
    win = _window(MagicMock())
    win._method("_on_shield_flag_changed")("friend-mute-bridge")
    assert win._shield_state is None and win._shield_signature is None
    assert win.rebinds == ["following"] or win._shield_rebind_pending is True


# ================================================= UI copy discipline
def test_friend_bridge_ui_copy_says_friend_lists():
    src = open(DIALOGS_PATH, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "RelayPreferencesWindow"
    )
    body = ""
    for fn in cls.body:
        if isinstance(fn, ast.FunctionDef) and fn.name in (
            "_build_friend_bridge_group",
            "_rebuild_friend_bridge_rows",
        ):
            body += ast.get_source_segment(src, fn) or ""
    assert body, "friend-list prefs group missing from SettingsDialog"
    low = body.lower()
    assert "friend list" in low
    assert "mute set" not in low  # contract: never teach set terminology
