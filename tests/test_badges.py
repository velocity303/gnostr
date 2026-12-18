"""NIP-58 badges (spec badges-ux-v1, P0+P1).

Covers the acceptance criteria that are unit-testable without network:
- criterion 7: unpaired-`a` vector from the spec test_vectors block
- §Q4 monogram ladder vectors
- criterion 6: fetch_badge_definitions TTL dedupe + authors+#d REQ shape
  (never `#a` — relays empirically ignore it; spec bans the filter)
- kind-8 award REQ shape + dedupe
- DB: thumb column round-trip + migration from the pre-thumb schema,
  badge_awards save/get
- source guards: ingest wiring, signal refresh, strip cap, dialog pattern

Client methods are exercised via the test_follow_sync.py AST-extraction
pattern (GObject.Object is a Mock under the conftest gi mocks).
"""

import ast
import os
import sqlite3
import types

from gi.repository import GLib  # noqa: E402 - resolves to the conftest mock

import gnostr.profile_nips as profile_nips

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.normpath(os.path.join(_HERE, ".."))
_CLIENT_PATH = os.path.join(_ROOT, "src", "gnostr", "client.py")
_VIEW_PATH = os.path.join(_ROOT, "src", "gnostr", "ui", "profile_view.py")
_DIALOG_PATH = os.path.join(_ROOT, "src", "gnostr", "ui", "badge_dialog.py")
_MAIN_PATH = os.path.join(_ROOT, "src", "gnostr", "main.py")

_client_src = open(_CLIENT_PATH, encoding="utf-8").read()


def _unbound(method_name):
    """Extract the real function object for NostrClient.<method_name> from
    client.py source without importing it under the mocked GObject."""
    import time as _time

    tree = ast.parse(_client_src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "NostrClient"
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    mod = ast.Module(body=[fn], type_ignores=[])
    # nip01_sub_id is a module-level helper the badge fetches wrap sub_ids
    # with (main's NIP-01 clamp contract) — extract it alongside.
    sub_id_fn = next(
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "nip01_sub_id"
    )
    sub_mod = ast.Module(body=[sub_id_fn], type_ignores=[])
    sub_ns = {"hashlib": __import__("hashlib")}
    exec(compile(sub_mod, _CLIENT_PATH, "exec"), sub_ns)
    ns = {
        "time": _time,
        "gnostr": __import__("gnostr"),
        "GLib": types.SimpleNamespace(idle_add=lambda fn, *a: fn(*a)),
        "nip01_sub_id": sub_ns["nip01_sub_id"],
    }
    exec(compile(mod, _CLIENT_PATH, "exec"), ns)
    return ns[method_name]


class FakeRelay:
    def __init__(self):
        self.reqs = []  # (sub_id, filter)

    def request_once(self, sub_id, filt):
        self.reqs.append((sub_id, filt))


class FakeClient:
    def __init__(self):
        self.requested_badge_defs = {}
        self.requested_badge_awards = {}
        self.active_relays = {"wss://relay.test": FakeRelay()}

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        try:
            fn = _unbound(name)
        except StopIteration:
            raise AttributeError(name)
        return fn.__get__(self)


ISSUER = "ec9bd7465546ba061f5dfde716a4f20f3f27ecc28ca4870775e5e853df11a9d0"
COORD = f"30009:{ISSUER}:Shaving-Kiwi-WoT-Pioneer"

# --- criterion 7: spec unpaired-`a` vector -------------------------------


def test_parse_unpaired_a_vector_from_spec():
    """Spec test_vector: 3 tags, last `a` has no following `e` -> exactly
    1 pair (the unpaired a is dropped; NIP: clients SHOULD ignore)."""
    event = {
        "kind": 10008,
        "tags": [
            ["a", COORD],
            ["e", "0197da02ff836c63e5110c5d57d509d3cbe858251dbd3b3f2de3afb3675ca6d4"],
            [
                "a",
                "30009:6e75e74e0000000000000000000000000000000000000000000000000000e74e:creator-of-burgers",
            ],
        ],
    }
    badges = profile_nips.parse_profile_badges(event)
    assert len(badges) == 1
    assert badges[0][0] == COORD


# --- §Q4 monogram ladder --------------------------------------------------


def test_monogram_spec_vectors():
    assert profile_nips.badge_monogram("Shaving Kiwi WoT Pioneer") == "S"
    assert profile_nips.badge_monogram("", f"30009:{ISSUER}:creator-of-burgers") == "C"
    # last resort only when BOTH name and d-tag are empty (0% in sample)
    assert profile_nips.badge_monogram("", "") == "🏅"


def test_parse_badge_coord():
    assert profile_nips.parse_badge_coord(COORD) == (
        "30009",
        ISSUER,
        "Shaving-Kiwi-WoT-Pioneer",
    )
    # d-tag may itself contain ':' — maxsplit=2 keeps it whole
    assert profile_nips.parse_badge_coord("30009:abc:foo:bar") == (
        "30009",
        "abc",
        "foo:bar",
    )
    assert profile_nips.parse_badge_coord("30008:abc:d") is None
    assert profile_nips.parse_badge_coord("garbage") is None
    assert profile_nips.parse_badge_coord("30009::d") is None
    assert profile_nips.parse_badge_coord("") is None


# --- criterion 6: definition REQ dedupe + shape ---------------------------


def test_badge_def_req_shape_authors_plus_d_never_hash_a():
    c = FakeClient()
    c.fetch_badge_definitions([COORD])
    assert len(c.active_relays["wss://relay.test"].reqs) == 1
    _sub, filt = c.active_relays["wss://relay.test"].reqs[0]
    assert filt == {
        "kinds": [30009],
        "authors": [ISSUER],
        "#d": ["Shaving-Kiwi-WoT-Pioneer"],
        "limit": 1,
    }
    assert "#a" not in filt


def test_badge_def_ttl_dedupe():
    c = FakeClient()
    c.fetch_badge_definitions([COORD])
    c.fetch_badge_definitions([COORD])
    c.fetch_badge_definitions([COORD])
    assert len(c.active_relays["wss://relay.test"].reqs) == 1


def test_badge_def_ttl_expiry():
    c = FakeClient()
    c.fetch_badge_definitions([COORD])
    c.requested_badge_defs[COORD] -= 3601  # age the cache entry past TTL
    c.fetch_badge_definitions([COORD])
    assert len(c.active_relays["wss://relay.test"].reqs) == 2


def test_badge_def_skips_non_30009_and_malformed():
    c = FakeClient()
    c.fetch_badge_definitions(["30008:x:y", "junk", f"30009:{ISSUER}:ok", ""])
    reqs = c.active_relays["wss://relay.test"].reqs
    assert len(reqs) == 1
    assert reqs[0][1]["#d"] == ["ok"]


def test_badge_def_colon_in_d_tag():
    c = FakeClient()
    c.fetch_badge_definitions([f"30009:{ISSUER}:foo:bar"])
    _sub, filt = c.active_relays["wss://relay.test"].reqs[0]
    assert filt["#d"] == ["foo:bar"]


# --- kind-8 award REQ ------------------------------------------------------


def test_badge_award_req_shape_and_dedupe():
    c = FakeClient()
    ids = [f"{i:064x}" for i in range(3)]
    c.fetch_badge_awards(ISSUER, ids)
    c.fetch_badge_awards(ISSUER, ids)
    reqs = c.active_relays["wss://relay.test"].reqs
    assert len(reqs) == 1
    _sub, filt = reqs[0]
    assert filt == {"ids": ids, "limit": 50}


def test_badge_award_chunks_at_50():
    c = FakeClient()
    ids = [f"{i:064x}" for i in range(75)]
    c.fetch_badge_awards(ISSUER, ids)
    reqs = c.active_relays["wss://relay.test"].reqs
    assert [len(f["ids"]) for _s, f in reqs] == [50, 25]


def test_badge_award_empty_ids_no_req():
    c = FakeClient()
    c.fetch_badge_awards(ISSUER, [])
    assert c.active_relays["wss://relay.test"].reqs == []


# --- DB: thumb column, migration, awards -----------------------------------


def _make_db(tmp_path, monkeypatch):
    # house pattern (test_profile_db.py): patch get_user_data_dir BEFORE
    # Database() — the path is read in __init__ and init_db runs there.
    # raising=False: pytest>=9.2 monkeypatch teardown delattrs this off the
    # shared GLib mock (house pattern, see conftest.py + test_profile_db.py).
    monkeypatch.setattr(
        GLib, "get_user_data_dir", lambda: str(tmp_path / "data"), raising=False
    )
    from gnostr.database import Database

    return Database()


def test_badge_definition_thumb_roundtrip(tmp_path, monkeypatch):
    db = _make_db(tmp_path, monkeypatch)
    ev = {
        "id": "a" * 64,
        "pubkey": ISSUER,
        "created_at": 1761552493,
        "tags": [
            ["d", "Shaving-Kiwi-WoT-Pioneer"],
            ["name", "Shaving Kiwi WoT Pioneer"],
            ["image", "https://otherstuff.shaving.kiwi/big.png"],
            ["thumb", "https://otherstuff.shaving.kiwi/thumb.png"],
            ["description", "pioneer"],
        ],
    }
    db.save_badge_definition(ev)
    row = db.get_badge_definition(COORD)
    assert row["thumb"] == "https://otherstuff.shaving.kiwi/thumb.png"
    assert row["name"] == "Shaving Kiwi WoT Pioneer"


def test_badge_definitions_thumb_migration(tmp_path, monkeypatch):
    """Pre-thumb DBs get the column via ALTER (same migration pattern as
    the profiles columns)."""
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / "gnostr.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE badge_definitions (coordinate TEXT PRIMARY KEY, "
        "pubkey TEXT, d_tag TEXT, name TEXT, image TEXT, description TEXT, "
        "updated_at INTEGER)"
    )
    conn.execute(
        "INSERT INTO badge_definitions VALUES (?,?,?,?,?,?,?)",
        (COORD, ISSUER, "d", "Old", "img", "desc", 1),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(GLib, "get_user_data_dir", lambda: str(data_dir), raising=False)
    from gnostr.database import Database

    db = Database()
    row = db.get_badge_definition(COORD)
    assert row["name"] == "Old"
    assert row["thumb"] is None  # column exists, old row NULL


def test_badge_award_save_get(tmp_path, monkeypatch):
    db = _make_db(tmp_path, monkeypatch)
    award = {
        "id": "ed5bccb195b741323e0cb696dd7ec176fc8136b75c65e090605f99c26df549ae",
        "pubkey": ISSUER,
        "created_at": 1761552493,
        "tags": [["p", ISSUER], ["a", COORD]],
    }
    db.save_badge_award(award)
    got = db.get_badge_award(ISSUER, COORD)
    assert got["awarded_at"] == 1761552493
    assert got["award_id"] == award["id"]


def test_badge_award_needs_p_and_a(tmp_path, monkeypatch):
    db = _make_db(tmp_path, monkeypatch)
    db.save_badge_award({"id": "x", "created_at": 1, "tags": [["a", COORD]]})
    assert db.get_badge_award(ISSUER, COORD) is None


# --- source guards ----------------------------------------------------------


def test_client_never_uses_hash_a_filter():
    """Spec bans the `#a` coord REQ for BADGE fetches (relays don't honor
    it). Scoped to the badge methods: main's goal code legitimately uses
    #a for kind-9041 subscriptions elsewhere in the file."""
    tree = ast.parse(_client_src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "NostrClient"
    )
    for name in ("fetch_badges", "fetch_badge_definitions", "fetch_badge_awards"):
        fn = next(
            n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name
        )
        seg = ast.get_source_segment(_client_src, fn) or ""
        # the quoted form is the REQ dict key; prose mentions of `#a` are fine
        assert '"#a"' not in seg, name


def test_client_ingest_wiring():
    assert "fetch_badge_definitions(missing)" in _client_src  # 10008 -> defs
    assert "save_badge_award(ev)" in _client_src  # kind 8 stored
    assert '"badge-definition-updated"' in _client_src  # 30009 -> signal


def test_view_refresh_and_cap():
    src = open(_VIEW_PATH, encoding="utf-8").read()
    assert 'connect("badges-updated"' in src
    assert '"badge-definition-updated", self._on_badge_def_updated' in src
    assert "BADGE_STRIP_CAP = 16" in src
    assert 'f"+{extra}"' in src
    # bare 🏅 placeholder chip is gone (monogram ladder instead); the glyph
    # may only appear in prose, never as a label= value
    assert 'label="🏅"' not in src


def test_dialog_is_adw_dialog_with_issuer_nav():
    src = open(_DIALOG_PATH, encoding="utf-8").read()
    assert "class BadgeDialog(Adw.Dialog)" in src
    assert "class BadgeListDialog(Adw.Dialog)" in src
    assert "show_profile(issuer)" in src


def test_monogram_css_ink_palette():
    src = open(_MAIN_PATH, encoding="utf-8").read()
    assert ".badge-monogram" in src
    assert "#282620" in src


# --- GNOSTR-BADGESCROLL: the '+N' overflow sheet must scroll -------------


def test_badge_list_scrolled_window_contract():
    """Source guard: 20+ rows used to overflow the flat clamp>box sheet and
    the tail was unreachable. Rows must live in a vertical-only kinetic
    ScrolledWindow capped by the sheet-height formula, with the summary
    label appended BEFORE the scroller (pinned above the scroll area)."""
    src = open(_DIALOG_PATH, encoding="utf-8").read()
    seg = src[src.index("class BadgeListDialog") :]
    for needle in (
        "Gtk.ScrolledWindow()",
        "set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)",
        "set_propagate_natural_height(True)",
        "set_max_content_height",
        "set_kinetic_scrolling(True)",
        "scroller.set_child(box)",
        # Adw.ActionRow IS a GtkListBoxRow: a plain Box row container trips
        # gtk_list_box_row_grab_focus (Gtk-CRITICAL) and keyboard focus never
        # reaches the rows — the rows must live in a real Gtk.ListBox.
        "box = Gtk.ListBox()",
        "set_selection_mode(Gtk.SelectionMode.NONE)",
        "box.append(row)",
    ):
        assert needle in seg, needle
    assert "clamp.set_child(box)" not in seg  # the old flat wiring is gone
    assert seg.index("outer.append(summary)") < seg.index("outer.append(scroller)")


def _extract_list_height_helpers():
    """ast-extract the GTK-free height helpers from badge_dialog.py — the
    module imports gi at top level and breaks under the mock-gi conftest
    (house pattern, test_follow_sync._unbound)."""
    src = open(_DIALOG_PATH, encoding="utf-8").read()
    tree = ast.parse(src)
    names = {"_monitor_height", "_scroll_cap", "_list_content_height"}
    consts = {"_LIST_ROW_H", "_LIST_CHROME_H", "_SCROLL_CAP_FRACTION"}
    body = [
        n
        for n in tree.body
        if (isinstance(n, ast.FunctionDef) and n.name in names)
        or (
            isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id in consts for t in n.targets)
        )
    ]
    ns = {}
    exec(compile(ast.Module(body=body, type_ignores=[]), _DIALOG_PATH, "exec"), ns)
    return ns


def test_list_content_height_natural_then_capped():
    h = _extract_list_height_helpers()["_list_content_height"]
    # 20+ badges on 1080-class desktop: capped at 70% -> 756, never 1608
    assert h(24, 1080) == 756
    assert h(20, 1080) == 756
    # Librem 5 (720 logical height): cap 504 -> sheet always fits the phone
    assert h(24, 720) == 504
    # 0-3 badges stay natural: no scrollbar, no dead space
    assert h(3, 1080) == 264
    assert h(2, 1080) == 200
    assert h(1, 1080) == 136
    assert h(0, 1080) == 136  # single-row minimum
    # headless (no display metrics): legacy 520 cap preserved
    assert h(24, 0) == 520
    assert h(5, 0) == 392
