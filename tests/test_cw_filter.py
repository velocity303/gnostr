"""GNOSTR-CWFILTER tier-1 tests: global feed respects NIP-51 mutes +
collapses content warnings (kanban card t_b4bf794c).

Contract under test (card scope):
1. Global feed applies the own NIP-51 mute list (kind 10000 p/word rules)
   via MainWindow.shield_feed_filter(feed_type='global'); the
   'feed-hide-muted' toggle (default True) can let muted content through
   on GLOBAL only — following/me feeds keep the unconditional §4.3 tier.
2. 'content-warning'/'spoiler' tagged kind-1 notes render as a collapsed
   CWStubWidget (warning text + Reveal button) via MainWindow.make_post_
   widget, GLOBAL feed only, toggle-gated ('feed-hide-content-warnings',
   default True); MainWindow.cw_reveal expands and _cw_revealed keeps the
   event expanded for the session.
3. Following-feed behaviour unchanged everywhere.

Harness: pure modules import directly (nip36, nip51, feed_model);
GTK-bound MainWindow methods are ast-extracted from real source
(test_mute_ux.py pattern) with recorder widgets standing in for the
PostWidget/CWStubWidget/TrustStubWidget ctors — a constructor swap is
exactly the decision these tests are about. Settings/meson wiring is
source-pinned like test_gsettings_wiring.py.
"""

import ast
import json
import os
import re
import sys
import time
import traceback
import types
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

import gnostr  # noqa: E402
from gnostr import nip36  # noqa: E402  (gi-free — direct import)
from gnostr import nip51, shield_settings  # noqa: E402
from gnostr.service.feed_model import FeedModel  # noqa: E402

MAIN_PY = str(ROOT / "src" / "gnostr" / "main.py")
PEER_A = "a" * 64
PEER_B = "b" * 64
PEER_C = "c" * 64
MINE = "d" * 64


# ------------------------------------------------------------------ ast harness
def _extract(path, class_name, method_name, extra_ns=None):
    """Bind MainWindow.<method> from real source without importing the
    GTK-bound module (tests/test_mute_ux.py pattern)."""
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
        "time": time,
        "os": os,
        "re": re,
        "traceback": traceback,
        "collapse_util": types.SimpleNamespace(collapse_chars=lambda: 500),
        "GLib": types.SimpleNamespace(
            idle_add=lambda fn, *a, **k: fn(*a, **k),
            timeout_add=lambda ms, fn, *a: fn(*a),
        ),
    }
    try:
        from gi.repository import Adw

        ns["Adw"] = Adw
    except Exception:
        ns["Adw"] = MagicMock()
    if extra_ns:
        ns.update(extra_ns)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), path, "exec"), ns)
    return ns[method_name]


def _row(eid, pubkey, created, content="hello", tags=None, kind=1):
    """FeedModel global-feed row shape (SELECT e.*; tags JSON TEXT)."""
    return {
        "id": eid,
        "pubkey": pubkey,
        "created_at": created,
        "content": content,
        "tags": json.dumps(tags if tags is not None else []),
        "kind": kind,
    }


class FakeWindow:
    """self for extracted MainWindow.shield_feed_filter: own mute state from
    a db stub, Community-Shield overlay tier stubbed independently."""

    def __init__(self, own_state, overlay=None):
        self.db = types.SimpleNamespace(get_mute_state=lambda: own_state)
        self._overlay = overlay

    def _shield_active_sets(self):
        return self._overlay


class RecorderWindow:
    """self for extracted MainWindow.make_post_widget / cw_reveal: the three
    widget ctors are recorders that also register a stand-in widget in
    event_widgets (the real widgets do the same in __init__), so follow-on
    reveal logic can find the stub where the real feed path would."""

    def __init__(self, ev, feed_type, revealed=None, parent=None, built=None):
        self.active_feed_type = feed_type
        self._global_raw = False  # GNOSTR-CURATE-P1: raw toggle state
        self._cw_revealed = set(revealed or ())
        self.event_widgets = {}
        self.db = types.SimpleNamespace(get_event_by_id=lambda eid: ev)
        self.client = types.SimpleNamespace(
            trust_shield_decide=lambda pubkey, event=None: "normal"
        )
        self._fake_parent = parent
        self.built = built if built is not None else []

    def recorder(self, name):
        def _ctor(*args, **kwargs):
            self.built.append({"ctor": name, "args": args, "kwargs": kwargs})
            eid = args[3] if len(args) > 3 else kwargs.get("event_id")
            mw = args[0]
            widget = types.SimpleNamespace(
                event_id=eid,
                is_cw_stub=name == "CWStubWidget",
                is_trust_stub=name == "TrustStubWidget",
                get_parent=lambda: mw._fake_parent,
                get_next_sibling=lambda: None,
                get_prev_sibling=lambda: None,
            )
            mw.event_widgets[eid] = widget

        return _ctor

    def widget_ctors_ns(self):
        return {
            "PostWidget": self.recorder("PostWidget"),
            "TrustStubWidget": self.recorder("TrustStubWidget"),
            "CWStubWidget": self.recorder("CWStubWidget"),
        }


class FakeParent:
    """FeedFlowBox stand-in for cw_reveal's in-place swap: records
    insert_child_after/remove and sibling-walk order (stub second of two
    children). Mirrors the real Gtk.Box contract — Gtk.Box has no
    insert(widget, pos); the production swap uses insert_child_after."""

    def __init__(self, first_sibling, stub):
        first_sibling.get_next_sibling = lambda: stub
        self.removed = []
        self.inserted = []

        def _first_child():
            return first_sibling

        self.get_first_child = _first_child
        self.insert_child_after = lambda w, prev: self.inserted.append((w, prev))
        self.remove = lambda w: self.removed.append(w)


def _patch_toggle(monkeypatch, key, value):
    """Gate the in-method `from gnostr import shield_settings as cs` lookups:
    the import binds the module, so patching the module attribute is what the
    real code sees on the next call."""
    monkeypatch.setattr(shield_settings, "shield_get", lambda k, **kw: value)


CW_EV = {
    "id": "e" * 64,
    "pubkey": PEER_B,
    "kind": 1,
    "created_at": 1790000002,
    "content": "a graphic depiction of ...",
    "tags": [["content-warning", "graphic violence"]],
}
CLEAN_EV = {**CW_EV, "id": "f" * 64, "tags": [["t", "art"]]}


# --------------------------------------------------------------------- nip36 pure
class TestContentWarningText:
    def test_cw_tag_with_text(self):
        assert nip36.content_warning_text(
            [["content-warning", "graphic violence"]]
        ) == ("graphic violence")

    def test_spoiler_tag_with_text(self):
        assert nip36.content_warning_text([["spoiler", "Season 8 ending"]]) == (
            "Season 8 ending"
        )

    def test_bare_tag_gets_generic_label(self):
        assert (
            nip36.content_warning_text([["content-warning"]]) == nip36.GENERIC_CW_LABEL
        )
        assert (
            nip36.content_warning_text([["spoiler", "   "]]) == nip36.GENERIC_CW_LABEL
        )

    def test_non_cw_tags_are_not_warnings(self):
        assert (
            nip36.content_warning_text([["t", "spoiler-adjacent"], ["e", "x"]]) is None
        )

    def test_json_string_tags_column(self):
        # feed rows carry tags as JSON TEXT (nip51.event_from_feed_row idiom)
        assert nip36.content_warning_text('[["spoiler", "plot twist"]]') == "plot twist"
        assert nip36.content_warning_text("nonsense{") is None

    def test_first_matching_tag_wins(self):
        tags = [["spoiler", "first"], ["content-warning", "second"]]
        assert nip36.content_warning_text(tags) == "first"


class TestShouldCollapse:
    def test_global_toggle_on_cw_collapses(self):
        assert nip36.should_collapse(CW_EV, "global", True, set()) is True

    def test_following_feed_untouched(self):
        assert nip36.should_collapse(CW_EV, "following", True, set()) is False

    def test_toggle_off_shows_full_card(self):
        assert nip36.should_collapse(CW_EV, "global", False, set()) is False

    def test_revealed_id_expands_for_session(self):
        assert nip36.should_collapse(CW_EV, "global", True, {CW_EV["id"]}) is False

    def test_clean_event_passes(self):
        assert nip36.should_collapse(CLEAN_EV, "global", True, set()) is False

    def test_non_kind1_never_collapses(self):
        repost = {**CW_EV, "kind": 6}
        assert nip36.should_collapse(repost, "global", True, set()) is False


# --------------------------------------------------- global mute gate (kind 10000)
FILTER = None  # extracted lazily below


def _filter():
    return _extract(MAIN_PY, "MainWindow", "shield_feed_filter")


class TestGlobalMuteGate:
    """Card acceptance: muted author hidden + muted word hidden on the global
    feed, by the user's kind-10000 list, toggle-respected."""

    OWN = {"p": {PEER_A}, "t": {"spamword"}, "e": set(), "word": {"spamword"}}

    def test_muted_author_and_word_hidden_on_global(self):
        filt = _filter()(FakeWindow(self.OWN), "global")
        assert filt is not None
        assert filt(_row("r1", PEER_A, 300)) is True  # muted author
        assert filt(_row("r2", PEER_B, 299, content="buy spamword now")) is True
        assert (
            filt(_row("r3", PEER_C, 298, tags=[["t", "SpamWord"]])) is True
        )  # hashtag
        assert filt(_row("r4", PEER_B, 297)) is False  # clean row passes

    def test_toggle_off_lets_muted_through_on_global(self, monkeypatch):
        _patch_toggle(monkeypatch, "feed-hide-muted", False)
        assert _filter()(FakeWindow(self.OWN), "global") is None

    def test_toggle_off_does_not_touch_following_feed(self, monkeypatch):
        _patch_toggle(monkeypatch, "feed-hide-muted", False)
        filt = _filter()(FakeWindow(self.OWN), "following")
        assert filt is not None and filt(_row("r1", PEER_A, 300)) is True

    def test_no_arg_call_keeps_old_behaviour(self, monkeypatch):
        # older call sites (tests) call filter(win) without a feed kind
        _patch_toggle(monkeypatch, "feed-hide-muted", False)
        filt = _filter()(FakeWindow(self.OWN))
        assert filt is not None and filt(_row("r1", PEER_A, 300)) is True

    def test_defaults_are_on_without_mutation(self):
        # no monkeypatch: schema-backed default (True) => filter present
        assert _filter()(FakeWindow(self.OWN), "global") is not None

    def test_empty_mute_list_returns_none(self):
        assert (
            _filter()(
                FakeWindow({"p": set(), "t": set(), "e": set(), "word": set()}),
                "global",
            )
            is None
        )


class TestFeedModelGlobalMuteIntegration:
    """End-to-end at the model level: FeedModel pulls the global page through
    make_source('global') and the hidden ids never enter the window, so they
    are never hydrated into widgets at all."""

    OWN = {"p": {PEER_A}, "t": set(), "e": set(), "word": {"spamword"}}

    def _db(self, rows):
        db = Mock()
        db.get_feed_global = lambda **kw: list(rows)
        return db

    def test_muted_ids_absent_from_window(self):
        rows = [
            _row("r4", PEER_C, 400),
            _row("r3", PEER_B, 399, content="spamword inside"),
            _row("r2", PEER_B, 398),
            _row("r1", PEER_A, 397),
        ]
        filt = _filter()(FakeWindow(self.OWN), "global")
        from gnostr.service.feed_pagination import make_source

        m = FeedModel(
            owner_pubkey=MINE,
            database=self._db(rows),
            source=make_source("global", self._db(rows), MINE),
            mute_filter=filt,
        )
        m.load_first()
        assert m.event_ids == ["r4", "r2"]  # muted author + word excluded

    def test_live_prepend_also_filtered(self):
        rows = [_row("r2", PEER_B, 398)]
        filt = _filter()(FakeWindow(self.OWN), "global")
        from gnostr.service.feed_pagination import make_source

        m = FeedModel(
            owner_pubkey=MINE,
            database=self._db(rows),
            source=make_source("global", self._db(rows), MINE),
            mute_filter=filt,
        )
        m.load_first()
        m.prepend_new([_row("live", PEER_A, 500)])  # muted author live event
        assert "live" not in m.event_ids
        assert "live" not in m.new_ids  # never even buffered

    def test_toggle_off_keeps_muted_in_window(self, monkeypatch):
        _patch_toggle(monkeypatch, "feed-hide-muted", False)
        rows = [_row("r1", PEER_A, 397)]
        filt = _filter()(FakeWindow(self.OWN), "global")
        assert filt is None
        from gnostr.service.feed_pagination import make_source

        m = FeedModel(
            owner_pubkey=MINE,
            database=self._db(rows),
            source=make_source("global", self._db(rows), MINE),
            mute_filter=filt,
        )
        m.load_first()
        assert m.event_ids == ["r1"]


# ------------------------------------------------------- CW widget decision path
def _make_pw():
    return _extract  # placeholder anchor


class TestCWWidgetDecision:
    """make_post_widget is the render decision point: CWStubWidget (collapsed)
    vs PostWidget (full) under toggle/feed/reveal matrix, on global only."""

    def _run(
        self, monkeypatch, ev, feed_type, hide=True, revealed=None, trust="normal"
    ):
        _patch_toggle(monkeypatch, "feed-hide-content-warnings", hide)
        win = RecorderWindow(ev, feed_type, revealed=revealed)
        win.client.trust_shield_decide = lambda pubkey, event=None: trust
        method = _extract(
            MAIN_PY, "MainWindow", "make_post_widget", extra_ns=win.widget_ctors_ns()
        )
        method(win, ev["id"], event=ev)
        ctors = [b["ctor"] for b in win.built]
        return win, ctors

    def test_cw_collapses_on_global(self, monkeypatch):
        win, ctors = self._run(monkeypatch, CW_EV, "global")
        assert ctors == ["CWStubWidget"]
        built = win.built[0]
        # the stub receives the tag list (it renders the warning text from it)
        assert built["args"][4] == CW_EV["tags"]
        assert CW_EV["id"] in win.event_widgets
        assert win.event_widgets[CW_EV["id"]].is_cw_stub

    def test_spoiler_tag_collapses(self, monkeypatch):
        ev = {**CW_EV, "tags": [["spoiler", "Season 8 ending"]]}
        _ctors = self._run(monkeypatch, ev, "global")[1]
        assert _ctors == ["CWStubWidget"]

    def test_following_feed_unchanged(self, monkeypatch):
        _ctors = self._run(monkeypatch, CW_EV, "following")[1]
        assert _ctors == ["PostWidget"]

    def test_me_feed_unchanged(self, monkeypatch):
        _ctors = self._run(monkeypatch, CW_EV, "me")[1]
        assert _ctors == ["PostWidget"]

    def test_toggle_off_shows_full_card_on_global(self, monkeypatch):
        _ctors = self._run(monkeypatch, CW_EV, "global", hide=False)[1]
        assert _ctors == ["PostWidget"]

    def test_revealed_event_stays_full_for_session(self, monkeypatch):
        _ctors = self._run(monkeypatch, CW_EV, "global", revealed={CW_EV["id"]})[1]
        assert _ctors == ["PostWidget"]

    def test_clean_post_full_card(self, monkeypatch):
        _ctors = self._run(monkeypatch, CLEAN_EV, "global")[1]
        assert _ctors == ["PostWidget"]

    def test_trust_stub_takes_precedence_over_cw_stub(self, monkeypatch):
        # trust collapse is decided first (unchanged path); a CW from a
        # low-trust author shows the trust stub, not the reveal card
        _ctors = self._run(monkeypatch, CW_EV, "global", trust="collapse")[1]
        assert _ctors == ["TrustStubWidget"]

    def test_non_kind1_with_cw_tag_full_card(self, monkeypatch):
        repost = {**CW_EV, "kind": 6}
        _ctors = self._run(monkeypatch, repost, "global")[1]
        assert _ctors == ["PostWidget"]

    def test_toggle_read_happens_only_via_named_key(self, monkeypatch):
        # the CW branch must read the documented key, not any other shield key
        seen = []
        monkeypatch.setattr(
            shield_settings, "shield_get", lambda k, **kw: seen.append(k) or True
        )
        win = RecorderWindow(CW_EV, "global")
        method = _extract(
            MAIN_PY, "MainWindow", "make_post_widget", extra_ns=win.widget_ctors_ns()
        )
        method(win, CW_EV["id"], event=CW_EV)
        assert "feed-hide-content-warnings" in seen


# ---------------------------------------------------------------- cw_reveal path
class TestCwReveal:
    def _reveal_harness(self, monkeypatch, ev, stub_present=True):
        _patch_toggle(monkeypatch, "feed-hide-content-warnings", True)
        parent = FakeParent(
            types.SimpleNamespace(get_next_sibling=lambda: None),
            None,
        )
        win = RecorderWindow(ev, "global", parent=None)
        # build the stub first through the real decision path...
        ctors_ns = win.widget_ctors_ns()
        make_pw = _extract(MAIN_PY, "MainWindow", "make_post_widget", extra_ns=ctors_ns)
        # ...with a parent so the stub has a place in the flow box
        win._fake_parent = parent
        make_pw(win, ev["id"], event=ev)
        stub = win.event_widgets[ev["id"]]
        assert stub.is_cw_stub is stub_present
        parent.get_first_child = lambda: parent_first
        parent_first = types.SimpleNamespace()
        parent_first.get_next_sibling = lambda: stub
        stub.get_prev_sibling = lambda: parent_first
        reveal = _extract(MAIN_PY, "MainWindow", "cw_reveal", extra_ns=ctors_ns)
        return win, parent, stub, reveal

    def test_reveal_swaps_stub_for_full_card_in_place(self, monkeypatch):
        win, parent, stub, reveal = self._reveal_harness(monkeypatch, CW_EV)
        reveal(win, CW_EV["id"])
        assert CW_EV["id"] in win._cw_revealed
        ctors = [b["ctor"] for b in win.built]
        assert ctors == ["CWStubWidget", "PostWidget"]
        assert parent.removed == [stub]
        # inserted at the stub's slot: the real Gtk.Box contract lands the
        # full card right after the stub's previous sibling
        assert parent.inserted[0][1] is parent.get_first_child()
        assert parent.inserted[0][0] is win.event_widgets[CW_EV["id"]]
        # reveal builds the FULL card with the collapse cap (feed idiom)
        pw = win.built[-1]
        assert pw["kwargs"].get("collapse_cap") == 500

    def test_revealed_survives_rebuild(self, monkeypatch):
        win, parent, stub, reveal = self._reveal_harness(monkeypatch, CW_EV)
        reveal(win, CW_EV["id"])
        # a feed switch tears widgets down (event_widgets reset) but the
        # session reveal set persists -> the rebuild is the FULL card, not
        # a fresh stub (make_post_widget dedupes on event_widgets, so the
        # switch must clear it first, exactly like the real switch path)
        make_pw = _extract(
            MAIN_PY, "MainWindow", "make_post_widget", extra_ns=win.widget_ctors_ns()
        )
        win.built.clear()
        win.event_widgets.clear()
        make_pw(win, CW_EV["id"], event=CW_EV)
        assert [b["ctor"] for b in win.built] == ["PostWidget"]

    def test_reveal_of_missing_stub_is_safe(self, monkeypatch):
        win, parent, stub, reveal = self._reveal_harness(monkeypatch, CW_EV)
        reveal(win, CW_EV["id"])  # consumed...
        reveal(win, CW_EV["id"])  # ...safe no-op on the now-full card
        assert len(parent.removed) == 1
        reveal(win, "0" * 64)  # unknown id: flag-only, no crash, no widget built
        assert all(b["ctor"] != "PostWidget" for b in win.built[2:])


# ------------------------------------------------------------------ source pins
class TestSettingsWiring:
    """Schema/settings/UI/meson wiring pinned at source level, mirroring
    tests/test_gsettings_wiring.py — the runtime Gio round-trip needs a real
    schema and is covered by the flatpak smoke job."""

    def test_schema_keys_default_true(self):
        xml = open(
            ROOT / "data" / "tech.livingonlinux.gnostr.gschema.xml", encoding="utf-8"
        ).read()
        for key in ("feed-hide-muted", "feed-hide-content-warnings"):
            m = re.search(
                r'<key name="%s" type="b">\s*<default>true</default>' % key, xml
            )
            assert m, f"{key} missing or not default-true in gschema"

    def test_shield_settings_declares_keys_with_true_defaults(self):
        assert shield_settings._SHIELD_KEYS["feed-hide-muted"] == "b"
        assert shield_settings._SHIELD_KEYS["feed-hide-content-warnings"] == "b"
        assert shield_settings._DEFAULTS["feed-hide-muted"] is True
        assert shield_settings._DEFAULTS["feed-hide-content-warnings"] is True

    def test_defaults_are_read_through_shield_get_without_schema(self, monkeypatch):
        # _settings() yields None in tests (no compiled schema) -> documented
        # fallback defaults must be the documented ON values, not False
        monkeypatch.setattr(shield_settings, "_settings", lambda: None)
        assert shield_settings.shield_get("feed-hide-muted") is True
        assert shield_settings.shield_get("feed-hide-content-warnings") is True

    def test_dialogs_build_toggle_group_on_filters_page(self):
        src = open(ROOT / "src" / "gnostr" / "dialogs.py", encoding="utf-8").read()
        # SETUX-C1: the group moved Network -> Content filters (settings-ux-v1
        # §4 R1); the builder call site pins which page hosts it.
        assert "self._build_feed_filter_group(self.filters_page)" in src
        assert 'title="Hide muted posts"' in src
        assert 'title="Hide content warnings"' in src
        # notify:: handlers must accept the GParamSpec arg (FLX1 lesson;
        # static CI guard test_notify_handlers_accept_gparamspec also covers)
        handlers = re.findall(
            r'notify::active",\s*\n?\s*lambda (r, _ps):',
            src,
        )
        assert len(handlers) >= 2
        # toggling rebinds the live feed like mute updates do
        assert "_schedule_shield_rebind" in src

    def test_cw_stub_widget_source_contract(self):
        src = open(
            ROOT / "src" / "gnostr" / "ui" / "post_widget.py", encoding="utf-8"
        ).read()
        assert "class CWStubWidget(Adw.Bin):" in src
        assert 'Gtk.Button(label="Reveal"' in src
        # tux Q1 touch floor: 44px min-height fingertip target
        assert "reveal.set_size_request(-1, 44)" in src
        assert "cw_reveal(self.event_id)" in src
        assert "main_window.event_widgets[event_id] = self" in src

    def test_main_py_contract(self):
        src = open(MAIN_PY, encoding="utf-8").read()
        assert "def cw_reveal(self, event_id):" in src
        assert "self._cw_revealed = set()" in src
        assert "def shield_feed_filter(self, feed_type=None):" in src

    def test_feed_view_passes_feed_kind_to_filter(self):
        src = open(
            ROOT / "src" / "gnostr" / "ui" / "feed_view.py", encoding="utf-8"
        ).read()
        assert "shield_filter(kind) if callable(shield_filter)" in src

    def test_nip36_registered_in_meson(self):
        src = open(ROOT / "src" / "gnostr" / "meson.build", encoding="utf-8").read()
        assert "'nip36.py'" in src

    def test_stub_widgets_satisfy_profile_refresh_contract(self):
        # Regression (device crash 2026-12-29): main.on_profile_updated
        # refreshes every event_widget matching a pubkey via w.lbl_name /
        # w.avatar. Both collapsed-stub classes register in event_widgets,
        # so both MUST expose lbl_name — anonymous name labels crashed the
        # kind-0 signal handler with AttributeError on device.
        src = open(
            ROOT / "src" / "gnostr" / "ui" / "post_widget.py", encoding="utf-8"
        ).read()
        for cls in ("TrustStubWidget", "CWStubWidget"):
            body = src.split(f"class {cls}(", 1)
            assert len(body) == 2, f"{cls} missing"
            seg = body[1].split("\nclass ", 1)[0]
            assert "self.lbl_name = Gtk.Label(" in seg, (
                f"{cls} must store its name label as self.lbl_name "
                "(on_profile_updated contract)"
            )
            assert "self.avatar = Adw.Avatar(" in seg, (
                f"{cls} must store its avatar as self.avatar"
            )
