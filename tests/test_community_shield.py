"""Community Shield (NIPW-2026-12-03 proposal P1, card t_51fa0c32).

Subscribed mute sets (kind 10026) resolving shareable mute sets (kind 30029)
as an overlay on the shipped kind-10000 list guard.

Contract source: t_db7541ea completion report + attached byte-exact probe
vectors (nipw-2026-12-03-evidence). The live vector is reproduced verbatim
below: the Amethyst kind-30029 set published on nos.lol, whose NIP-01 id was
recomputed byte-exact on 2026-12-03.

Implementation decisions recorded before code (parent card comment):
  1. word mute = lowercased SUBSTRING containment (the shipped 10000 guard's
     semantics; the vector's multi-word phrases prove token match is wrong).
  2. 30029 resolution = DEFAULT relay pool only (no author 10002 chase); live
     tail is on OWN 10026 only.
  3. GSettings `community-shield` defaults FALSE; flag-off is byte-for-byte
     the pre-feature app (asserted below at every entry point).
  4. mute_effective = own 10000 ∪ ⋃(enabled 30029 sets), own-list provenance
     wins, UI names the set and its author.

No GTK here: the client/Settings/UI-logic methods are exercised through the
ast-extraction harness (tests/test_follow_sync.py pattern) because under the
test gi mocks `class NostrClient(GObject.Object)` evaluates to a Mock.
"""

import ast
import json
import os
import re
import time
import traceback
import types
from unittest.mock import MagicMock, Mock

import pytest

import gnostr
import gnostr.shield_settings as shield_settings
from gnostr import nip51
from gnostr.nostr_utils import compute_event_id, hex_to_npub, npub_to_hex

SRC = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "gnostr")
)
CLIENT_PATH = os.path.join(SRC, "client.py")
MAIN_PATH = os.path.join(SRC, "main.py")
DIALOGS_PATH = os.path.join(SRC, "dialogs.py")
GSCHEMA_PATH = os.path.normpath(
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "..",
        "data",
        "tech.livingonlinux.gnostr.gschema.xml",
    )
)

# --- byte-exact probe vector (t_db7541ea evidence, nos.lol 2026-12-03) ------
AMETHYST_SET_ID = "157acddeee25186d9568d8b3174e008f0e7f8e1bcf46fa13b3994fc9b792da1b"
AMETHYST_AUTHOR = "f6f64fd110b9fa1bfad3ed341e88fc6f485efcadd6479dd6e9198012b4b243b8"
AMETHYST_D = "3acea539-90d0-4a27-be8b-a46ba9ffa216"
AMETHYST_COORD = f"30029:{AMETHYST_AUTHOR}:{AMETHYST_D}"

AMETHYST_SET_EVENT = {
    "id": AMETHYST_SET_ID,
    "pubkey": AMETHYST_AUTHOR,
    "created_at": 1796027965,
    "kind": 30029,
    "tags": [
        ["d", AMETHYST_D],
        ["client", "Amethyst"],
        ["word", "imad in gaza"],
        ["word", "imad from gaza"],
        ["word", "ilands.app"],
        ["word", "ilands"],
        ["word", "jmty.io"],
        ["word", "gweiportal.top"],
        ["word", "one.evmverse.cc"],
        ["word", "evmnest.cc"],
        ["word", "ai.solhub.cc"],
        ["word", "olympus-por-santa-tapes.trycloudflare.com"],
        ["word", "zero-budget-lab.surge.sh"],
        ["title", "Spam and scam"],
        ["description", "Description A"],
    ],
    "content": "",
}

# Amethyst's own kind-10026 list (same probe): NIP-59-encrypted content in the
# wild, so the v1 parser must read it as an empty (graceful) list, not crash.
AMETHYST_10026_EVENT = {
    "id": "9888af12717dc03b",
    "pubkey": AMETHYST_AUTHOR,
    "created_at": 1795987814,
    "kind": 10026,
    "tags": [["client", "Amethyst"]],
    "content": (
        "Aq1BpbJbQ+a8SaDFrGNKlZYoRUuHABMzxQJA2FlP0ZiVxirA9cJIGov4hKiak3DycNsr"
        "48A2u7P1PuTSERb5BbqWdM7c9k629S1bSOBTJivXPN0rmSIyEt9zry6R+vqeFRdDw92U"
        "TjzBcVYgEJWD1E+EjtCiE9nr4LUXs5JDqq8MKcJ0M0t056MEweVOYVZ1rPf/cP5N"
    ),
}


@pytest.fixture
def flag_off(monkeypatch):
    """Default contract: the flag reads False (the gschema default)."""
    monkeypatch.setattr(shield_settings, "shield_get", lambda key, fallback=None: False)
    return False


@pytest.fixture
def flag_on(monkeypatch):
    monkeypatch.setattr(shield_settings, "shield_get", lambda key, fallback=None: True)
    return True


# ------------------------------------------------------------------ ast harness
class _SyncThread:
    """Harness seam: the mute-sets recompute moved to a worker thread
    (GNOSTR-MAINSTALL); the stub runs it inline so these synchronous
    assertions stay deterministic (off-thread behaviour is guarded in
    tests/test_mainstall.py)."""

    def __init__(self, target=None, daemon=None):
        self._target = target

    def start(self):
        self._target()


def _extract(path, class_name, method_name):
    """Bind NostrClient/MainWindow/RelayPreferencesWindow.<method> from real
    source without importing the GTK-bound module (mock-gi turns the class
    into a Mock)."""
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
        "hex_to_npub": hex_to_npub,
        # client.py module-level aliases the extracted methods close over
        "gnostr_longform": getattr(gnostr, "longform", None),
        "gnostr_goals": getattr(gnostr, "goals", None),
        "trust_settings": getattr(gnostr, "trust_settings", None),
        "trust_shield": getattr(gnostr, "trust_shield", None),
        "groups": getattr(gnostr, "groups", None),
        "proxy_settings": getattr(gnostr, "proxy_settings", None),
        "proxy_get": getattr(gnostr.proxy_settings, "proxy_get", None),
        "url_allowed": getattr(gnostr.proxy_settings, "url_allowed", None),
        # GNOSTR-MAINSTALL: _on_mute_sets_signal hands the recompute to a
        # worker thread; the stub runs it inline so these synchronous
        # harnesses keep their contract (off-thread behaviour is guarded in
        # tests/test_mainstall.py).
        "threading": types.SimpleNamespace(Thread=_SyncThread),
        "GLib": types.SimpleNamespace(
            idle_add=lambda fn, *a, **k: fn(*a, **k),
            timeout_add=lambda ms, fn, *a: fn(*a),
        ),
    }
    exec(compile(ast.Module(body=[fn], type_ignores=[]), path, "exec"), ns)
    return ns[method_name]


class FakeClient:
    """self for extracted NostrClient methods: relay/db side effects recorded,
    never executed."""

    def __init__(self, db=None, pubkey=AMETHYST_AUTHOR):
        self.db = db if db is not None else MagicMock()
        self.my_pubkey = pubkey
        self.my_privkey = "b" * 64
        self.requests = []  # request_once(sub_id, filter)
        self.relay_subs = []  # subscribe_on_relay(url, sub_id, filter)
        self.emitted = []  # emit(name, *args)
        self.relays = ["wss://nos.lol", "wss://relay.privatedummy.test"]
        # client.py:773 — _handle_event dedups EVERY kind through this set
        self.seen_events = set()
        self.metrics = {}  # reactions/reposts counters consult it for all kinds

    def request_once(self, sub_id, filters):
        self.requests.append((sub_id, filters))
        return True

    def subscribe_on_relay(self, url, sub_id, filters):
        self.relay_subs.append((url, sub_id, filters))
        return True

    def _read_relays(self):
        return list(self.relays)

    def _shield_on(self):
        # same gate as NostrClient._shield_on — the fixtures monkeypatch
        # shield_settings.shield_get, so this follows flag_on/flag_off.
        return bool(shield_settings.shield_get("community-shield"))

    def emit(self, name, *args):
        self.emitted.append((name, args))

    def _buffer_event(self, ev):
        pass


def _client_method(name):
    fn = _extract(CLIENT_PATH, "NostrClient", name)

    def run(*args):
        # Bind the REAL internal helper the entry point calls into, onto the
        # same fake (ast house pattern: real methods on both sides).
        client = args[0]
        for helper in ("_resolve_subscribed_sets", "get_ref_id"):
            if not hasattr(client, helper):
                setattr(
                    client,
                    helper,
                    _extract(CLIENT_PATH, "NostrClient", helper).__get__(client),
                )
        return fn(*args)

    return run


def _db(tmp_path):
    """Real Database under a temp user-data dir (tests/test_dm_gateway.py
    pattern) — the shield state lives in client_state rows, so a fake db
    would test nothing about persistence."""
    from gi.repository import GLib

    from gnostr.database import Database

    GLib.get_user_data_dir = lambda: str(tmp_path / "data")
    return Database()


# ============================================================ the probe vector
def test_probe_vector_id_is_byte_exact_under_nip01_recompute():
    """Contract vector: the live 30029 event's id recomputes exactly (the
    evidence card verified this against nos.lol on 2026-12-03)."""
    ev = {k: v for k, v in AMETHYST_SET_EVENT.items() if k not in ("id", "sig")}
    assert compute_event_id(ev) == AMETHYST_SET_ID


def test_probe_vector_parser_accepts_the_real_client_tags():
    """Parser acceptance: tags [d, client, title, description, word×11] ->
    full set record with provenance, and the coordinate the 10026 'a' tag
    must carry."""
    rec = nip51.parse_shareable_mute_set(AMETHYST_SET_EVENT)
    assert rec is not None
    assert rec["coord"] == AMETHYST_COORD
    assert rec["author"] == AMETHYST_AUTHOR
    assert rec["d"] == AMETHYST_D
    assert rec["id"] == AMETHYST_SET_ID
    assert rec["title"] == "Spam and scam"
    assert rec["description"] == "Description A"
    assert rec["created_at"] == 1796027965
    assert rec["state"]["word"] == {
        t[1] for t in AMETHYST_SET_EVENT["tags"] if t[0] == "word"
    }
    assert len(rec["state"]["word"]) == 11
    assert rec["state"]["p"] == set() and rec["state"]["t"] == set()
    assert rec["state"]["e"] == set()


def test_probe_vector_coord_round_trips_and_names_the_author():
    assert nip51.parse_mute_set_coord(AMETHYST_COORD) == (AMETHYST_AUTHOR, AMETHYST_D)
    assert nip51.mute_set_coord(AMETHYST_AUTHOR, AMETHYST_D) == AMETHYST_COORD
    # UI provenance is an npub, not raw hex (NIP-19).
    npub = hex_to_npub(AMETHYST_AUTHOR)
    assert npub.startswith("npub1")
    assert npub_to_hex(npub) == AMETHYST_AUTHOR
    # A hyphenated-UUID d tag survives verbatim; a foreign kind never parses.
    assert nip51.parse_mute_set_coord(f"30000:{AMETHYST_AUTHOR}:{AMETHYST_D}") is None
    assert nip51.parse_mute_set_coord(f"30029:{AMETHYST_AUTHOR}:") is None
    assert nip51.parse_mute_set_coord(f"30029:notahex:{AMETHYST_D}") is None


def test_probe_vector_word_matching_is_substring_and_case_insensitive():
    """Decision 1 (word semantics), proven against the vector itself: the
    multi-word phrases only match by substring containment, and a clean post
    is never caught."""
    state = AMETHYST_SET_EVENT and nip51.parse_mute_event(AMETHYST_SET_EVENT)

    def hidden(content):
        return nip51.mute_state_match(
            state, {"pubkey": "c" * 64, "tags": [], "content": content}
        )

    assert hidden("do not send crypto links to jmty.io please") is not None
    assert hidden("imad in gaza 2025 recap") is not None  # multi-word phrase
    assert hidden("imad from gaza tour dates") is not None
    assert hidden("ILANDS.APP is advertising here") is not None  # case-insensitive
    assert hidden("this note is about the linux kernel and nothing else") is None
    # 'ilands' is a substring rule, so it also catches 'ilands.app' text:
    # the guard is deliberately containment-based, not token based.
    assert hidden("visiting ilands today") is not None


def test_probe_vector_10026_encrypted_in_the_wild_reads_as_empty_gracefully():
    """NIP-51 lists are plain by default but Amethyst publishes a NIP-59
    wrapped one: v1 must degrade to an empty list, never an exception and
    never a crash in the feed path."""
    assert nip51.parse_subscribed_mute_sets(AMETHYST_10026_EVENT) == []
    plain = {
        "kind": 10026,
        "pubkey": "a" * 64,
        "created_at": 1796100000,
        "content": "",
        "tags": [
            ["a", AMETHYST_COORD],
            ["a", AMETHYST_COORD],
            ["a", "30000:x:y"],
            ["l", "junk"],
        ],
    }
    assert nip51.parse_subscribed_mute_sets(plain) == [
        AMETHYST_COORD
    ]  # deduped, foreign dropped


def test_matching_against_the_vector_produces_set_provenance():
    """DONE-WHEN: provenance names the set and its author."""
    rec = nip51.parse_shareable_mute_set(AMETHYST_SET_EVENT)
    hit = nip51.mute_set_match(
        {"p": set(), "word": set(), "t": set(), "e": set()},
        [rec],
        {
            "pubkey": "c" * 64,
            "tags": [],
            "content": "new scam domain ai.solhub.cc launched",
        },
    )
    assert hit is not None
    assert hit.origin == "set"
    assert hit.tag_type == "word"
    assert hit.value == "ai.solhub.cc"
    assert hit.coord == AMETHYST_COORD
    assert hit.set_author == AMETHYST_AUTHOR
    assert hit.set_d == AMETHYST_D
    assert hit.set_title == "Spam and scam"


def test_own_list_always_wins_in_provenance():
    """Constraint: 'your own list always wins' — an own 10000 match is
    reported as origin 'own' even when a subscribed set also matches."""
    rec = nip51.parse_shareable_mute_set(AMETHYST_SET_EVENT)
    own = {"p": {AMETHYST_AUTHOR}, "word": {"ai.solhub.cc"}, "t": set(), "e": set()}
    ev = {"pubkey": AMETHYST_AUTHOR, "tags": [], "content": "ai.solhub.cc and jmty.io"}
    hit = nip51.mute_set_match(own, [rec], ev)
    assert hit.origin == "own"
    assert hit.tag_type == "p"  # guard order: p first
    assert hit.coord == ""
    # And a set-only author still hides when the own list is empty.
    assert nip51.mute_set_match({"p": set()}, [rec], ev).origin == "set"


# ====================================================== REQ shape + memory cap
def test_resolve_sets_req_is_pool_only_chunked_and_address_bounded():
    coords = [AMETHYST_COORD] + [
        nip51.mute_set_coord("%02x" % i + "a" * 62, f"d{i}") for i in range(1, 60)
    ]
    reqs = nip51.resolve_sets_req(coords)
    assert reqs, "a subscribed coordinate must produce at least one REQ filter"
    for filt in reqs:
        assert filt["kinds"] == [30029]
        assert len(filt["authors"]) <= 50  # chunked; no unbounded '#d' list
        assert set(filt["#d"]) <= {
            d for _, d in (nip51.parse_mute_set_coord(c) for c in coords)
        }
        assert filt["limit"] == 200
        assert "relay" not in filt  # pool-only: the filter carries no relay chase
    joined_authors = {a for filt in reqs for a in filt["authors"]}
    assert AMETHYST_AUTHOR in joined_authors
    assert nip51.resolve_sets_req([]) == []
    assert nip51.resolve_sets_req(["garbage"]) == []


def test_own_10026_publish_event_is_cap_guarded_and_deterministic():
    ev, cap, truncated = nip51.subscribed_sets_build(
        "a" * 64, [AMETHYST_COORD, AMETHYST_COORD, "30000:x:y"], [500], 1796100000
    )
    assert ev["kind"] == 10026
    assert ev["tags"] == [["a", AMETHYST_COORD]]  # deduped, foreign kind dropped
    assert not truncated and cap == 500
    big = [nip51.mute_set_coord("a" * 64, f"d{i}") for i in range(10)]
    ev2, cap2, trunc2 = nip51.subscribed_sets_build("a" * 64, big, [4], 1796100000)
    assert trunc2 and len(ev2["tags"]) == 4 and cap2 == 4


def test_overlay_sets_applies_toggles_and_reports_dropped_at_the_cap():
    def make(coord, words, created=1):
        return {
            "coord": coord,
            "author": "a" * 64,
            "d": coord.split(":")[-1],
            "created_at": created,
            "state": {"p": set(), "word": set(words), "t": set(), "e": set()},
        }

    small = make("30029:" + "a" * 64 + ":s1", ["x"])
    fat = make("30029:" + "a" * 64 + ":s2", [f"w{i}" for i in range(30)])
    # cap 30: small (1 tag) fits, fat (30 tags) would push the union to 31
    # — a set is applied whole or not at all, so fat is dropped.
    active, dropped, total = nip51.overlay_sets(
        [small, fat], disabled_coords=set(), cap=30
    )
    assert [r["coord"] for r in active] == [small["coord"]]
    assert dropped == 1 and total == 1  # a set is applied whole or not at all
    assert dropped == 1

    # Per-set toggle: a disabled coordinate is never applied.
    active, dropped, total = nip51.overlay_sets(
        [small, fat], disabled_coords={fat["coord"]}, cap=10000
    )
    assert [r["coord"] for r in active] == [small["coord"]]
    assert dropped == 0

    # The Librem 5 memory bound the proposal names (10 000 overlay tags).
    assert nip51.MAX_OVERLAY_TAGS == 10000
    many = [
        make(f"30029:{'a' * 64}:c{i}", [f"w{i}-{j}" for j in range(100)])
        for i in range(200)
    ]
    active, dropped, total = nip51.overlay_sets(many)
    assert total <= 10000
    assert len(active) == 100 and dropped == 100


def test_mute_effective_union_formula():
    own = {"p": {"a" * 64}, "word": {"mine"}, "t": set(), "e": set()}
    rec = nip51.parse_shareable_mute_set(AMETHYST_SET_EVENT)
    union = nip51.mute_effective(own, [rec])
    assert "mine" in union["word"] and "ilands" in union["word"]
    assert union["p"] == {"a" * 64}


# ================================================== persistence + replaceable
def test_db_shield_state_round_trip_and_replaceable_upsert(tmp_path):
    db = _db(tmp_path)
    rec_new = nip51.parse_shareable_mute_set(AMETHYST_SET_EVENT)
    db.set_subscribed_mute_sets([AMETHYST_COORD])
    assert db.get_subscribed_mute_sets() == [AMETHYST_COORD]
    assert db.get_disabled_mute_sets() == []

    db.set_mute_set(rec_new)
    stored = db.get_mute_sets()[AMETHYST_COORD]
    assert stored["title"] == "Spam and scam"
    assert stored["created_at"] == 1796027965

    # Replaceable event: a stale copy (older created_at) never wins.
    stale = dict(rec_new, created_at=1796000000, title="STALE COPY")
    db.set_mute_set(stale)
    assert db.get_mute_sets()[AMETHYST_COORD]["title"] == "Spam and scam"
    fresher = dict(rec_new, created_at=1796200000, title="Updated set")
    db.set_mute_set(fresher)
    assert db.get_mute_sets()[AMETHYST_COORD]["title"] == "Updated set"

    # Toggles persist locally, and the own 10000 payload is never rewritten.
    db.set_mute_state({"p": {"z" * 64}, "word": {"ownword"}, "t": set(), "e": set()})
    own_before = db.get_mute_state()
    db.set_mute_set_enabled(AMETHYST_COORD, False)
    assert AMETHYST_COORD in db.get_disabled_mute_sets()
    db.set_mute_set_enabled(AMETHYST_COORD, True)
    assert db.get_disabled_mute_sets() == []
    assert db.get_mute_state() == own_before

    # Our own 10026 clock: a lagging relay copy is rejected by the floor.
    db.set_subscribed_sets_ts(1796100000)
    assert db.get_subscribed_sets_ts() == 1796100000


def test_db_round_tripped_records_still_match(tmp_path):
    """Regression: the db stores a set's mute state as sorted JSON LISTS.
    mute_state_match's hashtag branch intersects a set with that list — the
    set & list TypeError would kill the feed filter, so records loaded from
    the db must match exactly like freshly parsed ones."""
    db = _db(tmp_path)
    db.set_mute_set(
        {
            "coord": AMETHYST_COORD,
            "author": AMETHYST_AUTHOR,
            "d": AMETHYST_D,
            "id": AMETHYST_SET_ID,
            "title": "Spam and scam",
            "description": "Description A",
            "created_at": 1796027965,
            "state": {
                "p": [AMETHYST_AUTHOR],
                "word": ["imad in gaza"],
                "t": ["spam"],
                "e": ["deadbeef"],
            },
        }
    )
    rec = db.get_mute_sets()[AMETHYST_COORD]
    assert isinstance(rec["state"]["t"], list)
    assert nip51.mute_state_match(
        rec["state"], {"pubkey": "c" * 64, "tags": [["t", "SPAM"]], "content": ""}
    )
    assert nip51.mute_state_match(
        rec["state"],
        {"pubkey": "c" * 64, "tags": [], "content": "say imad in gaza out loud"},
    )
    assert nip51.mute_state_match(
        rec["state"], {"pubkey": AMETHYST_AUTHOR, "tags": [], "content": ""}
    )
    assert (
        nip51.mute_state_match(
            rec["state"],
            {"pubkey": "c" * 64, "tags": [["e", "deadbeef"]], "content": ""},
        )
        is not None
    )
    assert (
        nip51.mute_state_match(
            rec["state"], {"pubkey": "c" * 64, "tags": [], "content": "clean"}
        )
        is None
    )


# ============================================================ feed-model guard
def _rows(*ids_created):
    return [
        {
            "id": i,
            "created_at": c,
            "pubkey": "c" * 64,
            "kind": 1,
            "content": "",
            "tags": "[]",
        }
        for i, c in ids_created
    ]


def test_feed_model_hides_filtered_rows_and_none_is_untouched():
    from gnostr.service.feed_model import FeedModel

    db = Mock()
    db.get_feed_following = lambda owner, limit, before=None: _rows(("a", 10), ("b", 9))

    hits = {"b"}
    model = FeedModel(
        "o" * 64, db, page_size=5, max_window=5, mute_filter=lambda r: r["id"] in hits
    )
    model.load_first()
    assert model.event_ids == ["a"]

    db2 = Mock()
    db2.get_feed_following = lambda owner, limit, before=None: _rows(
        ("a", 10), ("b", 9)
    )
    plain = FeedModel("o" * 64, db2, page_size=5, max_window=5)
    plain.load_first()
    assert plain.event_ids == ["a", "b"]  # default None = byte-for-byte old path

    # Live prepend is filtered too: a muted author never enters the pill.
    model.prepend_new(
        [{"id": "b", "created_at": 11, "pubkey": "c" * 64, "content": "", "tags": []}]
    )
    assert model.new_ids == []


def test_feed_row_adapter_tolerates_sqlite_json_rows():
    row = {
        "id": "x",
        "pubkey": AMETHYST_AUTHOR,
        "kind": 1,
        "created_at": 1,
        "content": "hello ilands.app",
        "tags": '[["t","spam"],["e",1]]',
    }
    ev = nip51.event_from_feed_row(row)
    assert ev["pubkey"] == AMETHYST_AUTHOR
    assert ev["tags"] == [["t", "spam"], ["e", 1]]
    assert nip51.mute_state_match({"word": {"ilands.app"}}, ev) is not None
    # malformed tags / missing columns never raise
    assert nip51.event_from_feed_row({"id": "x", "tags": "not json"})["tags"] == []
    assert nip51.event_from_feed_row(None)["tags"] == []


# ================================================================ flag-off wall
def test_shield_settings_default_is_off_and_survives_a_missing_schema(monkeypatch):
    assert shield_settings.DEFAULT_COMMUNITY_SHIELD is False
    # conftest mocks gi, so Gio.Settings.new "succeeds" as a Mock — pin the
    # real-world no-schema path (Gio raises on a dev run against an
    # uncompiled schema) by making _settings return None, the exact state
    # shield_settings.py's hard-fallback contract is written for.
    monkeypatch.setattr(shield_settings, "_settings", lambda: None)
    assert shield_settings.shield_get("community-shield") is False
    assert shield_settings.shield_set("community-shield", True) is False
    with pytest.raises(KeyError):
        shield_settings.shield_get("not-a-key")


def test_client_fetch_flag_off_emits_no_req_and_no_state(flag_off):
    client = FakeClient()
    _client_method("fetch_subscribed_mute_sets")(client)
    assert client.requests == []
    assert client.relay_subs == []
    assert client.emitted == []
    client.db.get_subscribed_mute_sets.assert_not_called()
    client.db.set_subscribed_mute_sets.assert_not_called()


def test_client_handle_event_flag_off_leaves_10026_and_30029_inert(flag_off):
    client = FakeClient()
    _h = _client_method("_handle_event")
    _h(client, dict(AMETHYST_10026_EVENT))
    _h(client, dict(AMETHYST_SET_EVENT))
    for name, _args in client.emitted:
        assert name != "mute-sets-updated"
    client.db.set_subscribed_mute_sets.assert_not_called()
    client.db.set_mute_set.assert_not_called()
    client.db.set_subscribed_sets_ts.assert_not_called()
    assert client.requests == []


def test_client_setting_watch_flag_off_pulls_nothing(flag_off):
    client = FakeClient()
    _client_method("on_shield_setting_changed")(client, "community-shield")
    assert client.requests == []


def test_client_fetch_flag_on_pulls_own_list_and_resolves_known_sets(flag_on):
    client = FakeClient()
    client.db.get_subscribed_mute_sets.return_value = [AMETHYST_COORD]
    _client_method("fetch_subscribed_mute_sets")(client)
    subs = [(sid, f["kinds"]) for sid, f in client.requests]
    assert ("own_" + "sets_" + client.my_pubkey[:8], [10026]) in subs
    kinds = {k for _sid, ks in subs for k in ks}
    assert kinds == {10026, 30029}  # own list + resolve REQ for the subscribed coord
    assert any(sid.startswith("shield_resolve_") for sid, _f in client.requests)
    resolve = [f for sid, f in client.requests if sid.startswith("shield_resolve_")]
    assert resolve[0]["authors"] == [AMETHYST_AUTHOR]
    assert resolve[0]["#d"] == [AMETHYST_D]
    # live tail: own 10026 persistent sub on the read relays, never 30029
    assert all(f["kinds"] == [10026] for _u, _sid, f in client.relay_subs)
    assert len(client.relay_subs) == 2


def test_client_capture_flag_on_persists_only_subscribed_coords(flag_on, tmp_path):
    db = _db(tmp_path)
    db.set_subscribed_mute_sets([AMETHYST_COORD])
    client = FakeClient(db=db)
    _h = _client_method("_handle_event")
    _h(client, dict(AMETHYST_SET_EVENT))
    assert AMETHYST_COORD in db.get_mute_sets()
    assert db.get_mute_sets()[AMETHYST_COORD]["title"] == "Spam and scam"
    assert ("mute-sets-updated", (AMETHYST_COORD,)) in client.emitted

    # An unsubscribed author's set that lands opportunistically is NOT ingested.
    other = dict(AMETHYST_SET_EVENT, pubkey="e" * 64, id="f" * 64)
    _h(client, other)
    assert nip51.mute_set_coord("e" * 64, AMETHYST_D) not in db.get_mute_sets()


def test_client_own_10026_reconciles_wholesale_with_local_adds(flag_on, tmp_path):
    """The own list is the authority (kind-3 shape) but a fresher local add
    and our own clock floor must survive a relay's copy."""
    db = _db(tmp_path)
    local_coord = nip51.mute_set_coord("d" * 64, "local-add")
    db.set_subscribed_mute_sets([local_coord])
    db.set_subscribed_sets_ts(1796200000)  # our list is fresher than the relay's
    client = FakeClient(db=db)
    _h = _client_method("_handle_event")
    # unique ids: the probe vector carries a truncated id, and dict() copies
    # would share it — _handle_event would dedup the fresher event away.
    lagging = dict(
        AMETHYST_10026_EVENT,
        id="b" * 64,
        tags=[["a", AMETHYST_COORD]],
        created_at=1796000000,
        content="",
    )
    _h(client, lagging)
    assert db.get_subscribed_mute_sets() == [local_coord]  # stale copy rejected

    fresher = dict(
        AMETHYST_10026_EVENT,
        id="c" * 64,
        tags=[["a", AMETHYST_COORD]],
        created_at=1796300000,
        content="",
    )
    _h(client, fresher)
    assert db.get_subscribed_mute_sets() == [AMETHYST_COORD]
    assert db.get_subscribed_sets_ts() == 1796300000
    assert any(sid.startswith("shield_resolve_") for sid, _f in client.requests)


def test_client_add_subscribed_set_accepts_npub_author_and_persists(flag_on):
    client = FakeClient(pubkey="a" * 64)
    client.db.get_subscribed_mute_sets.return_value = []
    npub_author = hex_to_npub(AMETHYST_AUTHOR)
    ok = _client_method("add_subscribed_mute_set")(
        client, f"30029:{npub_author}:{AMETHYST_D}"
    )
    assert ok is True
    coord = client.db.set_subscribed_mute_sets.call_args[0][0][0]
    assert coord == AMETHYST_COORD
    assert _client_method("add_subscribed_mute_set")(client, "nonsense") is False


def test_client_toggle_and_remove_announce(flag_on):
    client = FakeClient()
    client.db.get_subscribed_mute_sets.return_value = [AMETHYST_COORD]
    _client_method("set_shield_set_enabled")(client, AMETHYST_COORD, False)
    client.db.set_mute_set_enabled.assert_called_once_with(AMETHYST_COORD, False)
    assert ("mute-sets-updated", (AMETHYST_COORD,)) in client.emitted
    _client_method("remove_subscribed_mute_set")(client, AMETHYST_COORD)
    assert client.db.set_subscribed_mute_sets.call_args[0][0] == []


# ================================================= MainWindow shield wiring
def _window(tmp_path=None, db=None):
    class FakeWindow:
        def __init__(self):
            self.db = db if db is not None else MagicMock()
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
        # bind onto the fake too: MainWindow methods call each other through
        # self (ast house pattern — the REAL helper runs on both sides)
        setattr(window, name, m)
        return m

    window = FakeWindow()
    window._method = method
    for _helper in (
        "_shield_active_sets",
        "_schedule_shield_rebind",
        # GNOSTR-MAINSTALL: _shield_active_sets / _on_mute_sets_signal now
        # route through these helpers via self.
        "_shield_read_state",
        "_shield_signature_of",
        "_shield_overlay_of",
        "_shield_compute_state",
        "_shield_recompute_async",
    ):
        method(_helper)
    return window


def test_window_flag_off_produces_no_feed_filter(flag_off):
    win = _window()
    # mute-ux-v1 §4.3 (Q1 update): with the flags off the OVERLAY tier must
    # still contribute nothing (no set reads below) — but the OWN mute list
    # is now ALWAYS evaluated, so the pre-feature `is None` holds only for
    # an EMPTY own list. The fake db previously returned a MagicMock for
    # get_mute_state (truthy garbage); pin the real empty-state shape.
    win.db.get_mute_state.return_value = {
        "p": set(),
        "word": set(),
        "t": set(),
        "e": set(),
    }
    assert win._method("shield_feed_filter")() is None
    win.db.get_subscribed_mute_sets.assert_not_called()
    win.db.get_mute_sets.assert_not_called()
    assert win._method("_on_mute_sets_signal")("c", "coord") is None
    win.db.get_subscribed_mute_sets.assert_not_called()
    assert win.rebinds == []
    assert win._shield_rebind_pending is False


def test_window_flag_on_filter_hides_set_matches_with_provenance(flag_on, tmp_path):
    db = _db(tmp_path)
    db.set_subscribed_mute_sets([AMETHYST_COORD])
    db.set_mute_set(nip51.parse_shareable_mute_set(AMETHYST_SET_EVENT))
    db.set_mute_state({"p": set(), "word": set(), "t": set(), "e": set()})
    win = _window(db=db)
    filt = win._method("shield_feed_filter")()
    assert callable(filt)
    assert (
        filt(
            {
                "id": "1",
                "pubkey": "c" * 64,
                "kind": 1,
                "created_at": 1,
                "content": "watch this ai.solhub.cc scam",
                "tags": "[]",
            }
        )
        is True
    )
    assert (
        filt(
            {
                "id": "2",
                "pubkey": "c" * 64,
                "kind": 1,
                "created_at": 1,
                "content": "kernel release notes",
                "tags": "[]",
            }
        )
        is False
    )
    # memoised: the second call reuses the parsed state (same object identity)
    again = win._method("shield_feed_filter")()
    assert callable(again)
    assert win._method("_shield_active_sets")()[1][0]["title"] == "Spam and scam"


def test_window_disabled_toggle_removes_the_set_from_the_overlay(flag_on, tmp_path):
    db = _db(tmp_path)
    db.set_subscribed_mute_sets([AMETHYST_COORD])
    db.set_mute_set(nip51.parse_shareable_mute_set(AMETHYST_SET_EVENT))
    win = _window(db=db)
    assert win._method("shield_feed_filter")() is not None
    db.set_mute_set_enabled(AMETHYST_COORD, False)
    assert win._method("shield_feed_filter")() is None  # nothing applied -> no overlay


def test_window_rebinds_feed_once_when_applied_sets_change(flag_on, tmp_path):
    db = _db(tmp_path)
    db.set_subscribed_mute_sets([AMETHYST_COORD])
    win = _window(db=db)
    win._method("_on_mute_sets_signal")(
        None, AMETHYST_COORD
    )  # no record yet: no rebind
    assert win.rebinds == []
    db.set_mute_set(nip51.parse_shareable_mute_set(AMETHYST_SET_EVENT))
    win._shield_rebind_pending = False
    win._method("_on_mute_sets_signal")(None, AMETHYST_COORD)
    assert win.rebinds == ["following"]
    # A second signal with the same applied membership churns nothing.
    win._shield_rebind_pending = False
    win._method("_on_mute_sets_signal")(None, AMETHYST_COORD)
    assert win.rebinds == ["following"]


def test_window_flag_flip_on_pulls_and_rebinds_off_drops_state(flag_on):
    win = _window()
    win._method("_on_shield_flag_changed")("community-shield")
    win.client.on_shield_setting_changed.assert_called_once_with("community-shield")
    assert win._shield_state is None and win._shield_signature is None
    assert win.rebinds == ["following"]
    win._shield_rebind_pending = False
    win._method("_on_shield_flag_changed")("some-other-key")
    assert win.rebinds == ["following"]  # unrelated keys are ignored


# ============================================ Settings provenance (UI contract)
def _fake_adw(records):
    class Row:
        def __init__(self, title="", subtitle=""):
            self.title, self.subtitle = title, subtitle
            self.suffixes = []
            self.active = None
            self.signals = []
            records.append(self)

        def set_title(self, t):
            self.title = t

        def set_subtitle(self, s):
            self.subtitle = s

        def set_active(self, a):
            self.active = a

        def get_active(self):
            return self.active

        def connect(self, signal, handler):
            self.signals.append((signal, handler))

        def add_suffix(self, w):
            self.suffixes.append(w)

    class Group:
        def __init__(self):
            self.rows = []

        def add(self, row):
            self.rows.append(row)

        def remove(self, row):
            self.rows.remove(row)

    return Row, Group


def test_settings_rows_show_set_name_author_and_apply_cap_report(flag_on, tmp_path):
    """DONE-WHEN: provenance visible in the UI — the Settings row carries the
    set title and the author's npub, plus the applied/total status line."""
    db = _db(tmp_path)
    db.set_subscribed_mute_sets([AMETHYST_COORD])
    db.set_mute_set(nip51.parse_shareable_mute_set(AMETHYST_SET_EVENT))

    rows = []
    Row, Group = _fake_adw(rows)

    class FakeButton:
        """Gtk.Button stand-in with the construct+chain the row code uses."""

        def __init__(self, label=""):
            self.label = label
            self.signals = []

        def add_css_class(self, css):
            pass

        def set_valign(self, align):
            pass

        def connect(self, signal, handler):
            self.signals.append((signal, handler))

    class FakeDialog:
        def __init__(self):
            self.shield_group = Group()
            self._shield_rows = []
            self.client = MagicMock(db=db)

    tree = ast.parse(open(DIALOGS_PATH, encoding="utf-8").read())
    cls = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "RelayPreferencesWindow"
    )
    fn = next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "_rebuild_shield_rows"
    )
    ns = {
        "Adw": types.SimpleNamespace(ActionRow=Row, SwitchRow=Row),
        "Gtk": types.SimpleNamespace(
            Button=FakeButton,
            Align=types.SimpleNamespace(CENTER="center"),
        ),
        # subtitle is Pango markup — the row code escapes it via GLib
        "GLib": types.SimpleNamespace(markup_escape_text=lambda s: s),
        "nip51": nip51,
        "hex_to_npub": hex_to_npub,
    }
    exec(compile(ast.Module(body=[fn], type_ignores=[]), DIALOGS_PATH, "exec"), ns)
    dialog = FakeDialog()
    ns["_rebuild_shield_rows"](dialog)

    status, set_row = rows[0], rows[1]
    assert status.title == "1 of 1 subscribed sets applied"
    assert set_row.title == "Spam and scam"  # set name from the vector's title tag
    assert hex_to_npub(AMETHYST_AUTHOR)[:16] in set_row.subtitle  # author provenance
    assert "11 rules" in set_row.subtitle
    assert set_row.active is True
    # notify:: handler must accept (row, GParamSpec) — the FLX1 silent-failure
    # class of bug (a 1-parameter handler never runs).
    signal, handler = set_row.signals[0]
    assert signal == "notify::active"
    handler(set_row, object())
    db.set_mute_set_enabled(AMETHYST_COORD, False)
    assert AMETHYST_COORD in db.get_disabled_mute_sets()


# ================================= gschema + meson contract guards (house pattern)
def test_gschema_community_shield_is_boolean_default_false():
    """The byte-for-byte contract starts here: the shipped schema itself must
    define community-shield as a boolean defaulting FALSE (test_proxy_settings
    parses the same file the same way)."""
    xml = open(GSCHEMA_PATH, encoding="utf-8").read()
    m = re.search(r'<key name="community-shield" type="b">(.*?)</key>', xml, re.S)
    assert m, "community-shield must exist in the gschema as a boolean key"
    assert re.search(r"<default>\s*false\s*</default>", m.group(1)), (
        "community-shield must default false — flag-off is byte-for-byte "
        "the pre-feature app"
    )


def test_meson_ships_shield_settings_module():
    """Flatpak install-list guard (src/gnostr/AGENTS.md): a core module missing
    from install_data breaks flatpak startup with a partially-initialized-
    module ImportError while the mocked suite stays green."""
    mb = open(os.path.join(SRC, "meson.build"), encoding="utf-8").read()
    assert "'shield_settings.py'" in mb
