"""WW-FYP-1 — the Welcome Wizard must lead new users to Find Your People.

James 2026-12-16: "the only change I'd like is the welcome screen bringing
you to the Find Your People follow packs. Best feature for new users:
0 follows -> full list quickly." Scope add: first-boot FYP auto-loads packs
(zero follows AND zero applied packs) so the new user is guided, not asked.

Tier-1 (mock-gi): FEATURES entry + persona routing (find-people leads every
persona incl. "skipped"/unknown), W1 Go-row wiring, _on_go dispatch order,
and the FindPeopleView first-boot auto-fetch seam. Real-GTK click-to-nav is
covered by tests/test_ww_fyp1_gtk_real.py (tier-2). Wizard exactly-once /
stage semantics stay in tests/test_welcome.py (untouched).
"""

import ast
import os
import types
from unittest.mock import MagicMock

from gnostr.ui import welcome

_UI_DIR = os.path.normpath(
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "src", "gnostr", "ui"
    )
)
_WELCOME_PATH = os.path.join(_UI_DIR, "welcome.py")
_FYP_PATH = os.path.join(_UI_DIR, "find_people.py")


def _class_method(path, class_name, method_name, extra_ns=None):
    """House pattern (cf. test_dm_ui_wiring): extract the real method from
    source — under conftest gi mocks the imported widget classes are Mocks
    whose bodies never run."""
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    ns = {"Adw": MagicMock(), "Gtk": MagicMock(), "Pango": MagicMock()}
    if extra_ns:
        ns.update(extra_ns)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), path, "exec"), ns)
    return ns[method_name]


# ---------------------------------------------------------------------------
# Routing tables
# ---------------------------------------------------------------------------


def test_features_entry_find_people_leads_the_table():
    entry = welcome.FEATURES["find-people"]
    assert entry["route"] == "find_people"
    assert entry["shipped"] is True
    # Friendly copy (V4 banned-token scan runs over FEATURES labels too).
    assert entry["label"] == "Find people to follow"
    # THE new-user action: first entry of the feature table.
    assert next(iter(welcome.FEATURES)) == "find-people"


def test_find_people_shipped_in_runtime_capabilities():
    assert welcome.persona_capabilities()["find-people"] is True


def test_find_people_leads_every_persona_routing_list():
    # Full-capability probe: find-people must be position 0 everywhere,
    # including the skipped persona and unknown/unselected personas (which
    # behave like skipped).
    caps = {
        "find-people": True,
        "messages": True,
        "follow-list": True,
        "backup-key": True,
        "circles": True,
        "auto-delete": True,
        "private-route": True,
    }
    for persona in ("family", "groups", "private", "skipped", "", "bogus"):
        assert welcome.persona_routing(persona, caps)[0] == "find-people", persona
    for persona, feats in welcome.PERSONA_FEATURES.items():
        assert feats[0] == "find-people", persona


# ---------------------------------------------------------------------------
# W1 (_step_people) Go row — boxed-list ActionRow, FLX1 lesson
# ---------------------------------------------------------------------------


class _FakeButton:
    def __init__(self, label=None):
        self.label = label
        self.css = []
        self.connects = []
        self.valign = None

    def add_css_class(self, c):
        self.css.append(c)

    def set_valign(self, v):
        self.valign = v

    def connect(self, signal, handler, *args):
        self.connects.append((signal, handler, args))


class _FakeActionRow:
    def __init__(self, title=None):
        self.title = title
        self.suffixes = []
        self.activatable = True

    def add_suffix(self, widget):
        self.suffixes.append(widget)

    def set_activatable(self, value):
        self.activatable = value


class _FakeListBox:
    def __init__(self):
        self.css = []
        self.selection_mode = None
        self.children = []

    def add_css_class(self, c):
        self.css.append(c)

    def set_selection_mode(self, mode):
        self.selection_mode = mode

    def append(self, widget):
        self.children.append(widget)


class _FakeLabel:
    def __init__(self, label=None):
        self.label = label
        self.css = []

    def set_wrap(self, _v):
        pass

    def set_xalign(self, _v):
        pass

    def add_css_class(self, c):
        self.css.append(c)


class _FakeContent:
    def __init__(self):
        self.appended = []

    def append(self, widget):
        self.appended.append(widget)


def _w1_render():
    adw = types.SimpleNamespace(ActionRow=_FakeActionRow)
    gtk = types.SimpleNamespace(
        ListBox=_FakeListBox,
        Button=_FakeButton,
        Label=_FakeLabel,
        SelectionMode=types.SimpleNamespace(NONE="none"),
        Align=types.SimpleNamespace(CENTER="center"),
    )
    content = _FakeContent()
    sentinels = {}

    def fake_page(title, body=None):
        sentinels["page"] = (title, body)
        return object(), content, object()

    on_go = object()  # sentinel: the row must wire self._on_go itself
    footers = []
    fake_self = types.SimpleNamespace(
        _on_go=on_go,
        _footer=lambda *a, **k: footers.append((a, k)),
    )
    step_people = _class_method(
        _WELCOME_PATH,
        "WelcomeWizard",
        "_step_people",
        extra_ns={
            "Adw": adw,
            "Gtk": gtk,
            "_page": fake_page,
            "WELCOME_STRINGS": welcome.WELCOME_STRINGS,
            "FEATURES": welcome.FEATURES,
        },
    )
    box = step_people(fake_self)
    return box, content, on_go, footers


def test_w1_has_go_row_to_find_people():
    _box, content, on_go, _footers = _w1_render()
    listboxes = [w for w in content.appended if isinstance(w, _FakeListBox)]
    assert len(listboxes) == 1, "W1 must carry exactly one boxed list"
    rows_box = listboxes[0]
    # FLX1 lesson: Adw.ActionRow only renders inside a GtkListBox.
    assert "boxed-list" in rows_box.css
    assert rows_box.selection_mode == "none"
    assert len(rows_box.children) == 1
    row = rows_box.children[0]
    assert isinstance(row, _FakeActionRow)
    assert row.title == welcome.FEATURES["find-people"]["label"]
    # Go button uses the same pattern as the W4 rows.
    assert len(row.suffixes) == 1
    go = row.suffixes[0]
    assert isinstance(go, _FakeButton)
    assert go.label == welcome.WELCOME_STRINGS["w4_go"]
    assert "flat" in go.css
    assert go.valign == "center"
    assert go.connects == [("clicked", on_go, ("find_people",))]
    assert row.activatable is False  # the Go button is the tap target


def test_w1_keeps_circles_info_card():
    # The pre-existing W1 copy lane (info label, never a dead link) must
    # survive the new row: circles are unshipped today.
    assert welcome.FEATURES["circles"]["shipped"] is False
    _box, content, _on_go, _footers = _w1_render()
    assert any(not isinstance(w, _FakeListBox) for w in content.appended)


# ---------------------------------------------------------------------------
# _on_go dispatch
# ---------------------------------------------------------------------------


def test_on_go_find_people_closes_wizard_then_routes():
    order = []

    class FakeMW:
        def show_dm_inbox(self):
            order.append("dm")

        def show_follows(self, pk):
            order.append("follows")

        def show_find_people(self):
            order.append("find_people")

    class FakeWizard:
        main_window = FakeMW()

        def close(self):
            order.append("close")

    on_go = _class_method(_WELCOME_PATH, "WelcomeWizard", "_on_go")
    on_go(FakeWizard(), None, "find_people")
    # No wizard may strand over the new view: close BEFORE routing.
    assert order == ["close", "find_people"]


# ---------------------------------------------------------------------------
# FindPeopleView first-boot auto-fetch (James 2026-12-16 scope add)
# ---------------------------------------------------------------------------


def _autoload_case(follows=None, applied=None, db_raises=False, db_none=False):
    load_calls = []

    class DB:
        def get_following_list(self, _pk):
            if db_raises:
                raise RuntimeError("db probe failed")
            return follows

    client = types.SimpleNamespace(
        db=None if db_none else DB(),
        my_pubkey="ab" * 32,
        get_applied_packs=lambda: applied,
    )
    fake_self = types.SimpleNamespace(
        client=client,
        _on_load_packs=lambda *a: load_calls.append(a),
    )
    maybe = _class_method(_FYP_PATH, "FindPeopleView", "_maybe_autoload_packs")
    maybe(fake_self)
    return load_calls


def test_autoload_fires_once_for_brand_new_account():
    assert len(_autoload_case(follows=[], applied={})) == 1


def test_autoload_fires_when_follow_probe_has_no_rows():
    assert len(_autoload_case(follows=None, applied=None)) == 1


def test_autoload_skipped_when_account_has_follows():
    assert _autoload_case(follows=["pk" * 16], applied={}) == []


def test_autoload_skipped_when_account_has_applied_packs():
    assert _autoload_case(follows=[], applied={"39089:author:d": {"event": {}}}) == []


def test_autoload_skipped_conservatively_on_probe_failure():
    # Unknown state must not fetch behind a failing db: the manual Load
    # button stays the retry affordance.
    assert _autoload_case(follows=[], applied={}, db_raises=True) == []


def test_init_wires_autoload_after_pack_handler_is_connected():
    src = open(_FYP_PATH, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "FindPeopleView"
    )
    init = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "__init__"
    )
    body_src = ast.get_source_segment(src, init) or ""
    assert "_maybe_autoload_packs()" in body_src
    handler_line = body_src.find("self.client.connect(")
    autoload_line = body_src.find("_maybe_autoload_packs()")
    assert 0 <= handler_line < autoload_line, (
        "auto-fetch must run after the pack-event handler is connected so a "
        "fast relay answer lands in this view"
    )
