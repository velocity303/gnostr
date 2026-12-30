"""GNOSTR-DEVICEHOOK tier-1: --open-page / --dump-page test-hook contract.

The on-device rig cannot inject touch (PureOS kernel drops ABS_MT writes,
uinput touchscreens never hotplug, ATK exposes no actions on that build),
so on-device gates drive gnostr with a hidden CLI flag instead of taps.
Headless coverage here:
- parse_test_hook_args: flag forms (--open-page X, --open-page=X,
  --dump-page), the GNOSTR_TEST_DUMP_PAGE env companion, argv cleaning
  (GApplication must never see the flags), unknown-page rejection;
- MainWindow.test_open_page dispatch (ast-extract, fake window): feed and
  global reuse the menu-row path (on_menu_selected), menu collapses the
  split view to the sidebar;
- MainWindow.test_page_id: login / menu / feed / global / pushed-page
  reporting;
- arm/tick: waits for the app view (async auto-login), dispatches exactly
  once, dumps exactly one GNOSTR_TEST_PAGE line, gives up navigating when
  the deadline expires on a logged-out device.

Real launch + visible-child assertion lives in
tests/test_devicehook_gtk_real.py (tier 2, meson-only).

main.py is ast-extracted (house pattern): under the conftest gi mocks the
imported MainWindow is a Mock and its class body never executes.
"""

import ast
import os
import sys
import time

MAIN_PATH = os.path.normpath(
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "src", "gnostr", "main.py"
    )
)


def _extract(names, class_name=None, extra_ns=None):
    """Extract top-level (or class-level) nodes by name from main.py."""
    src = open(MAIN_PATH, encoding="utf-8").read()
    tree = ast.parse(src)
    scope = tree
    if class_name:
        scope = next(
            n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name
        )
    nodes = []
    for n in scope.body:
        nname = getattr(n, "name", None)
        if nname is None and isinstance(n, ast.Assign):
            nname = n.targets[0].id if isinstance(n.targets[0], ast.Name) else None
        if nname in names:
            nodes.append(n)
    assert len(nodes) == len(
        names
    ), f"missing {set(names) - {getattr(n, 'name', None) for n in nodes}}"
    ns = {"os": os, "sys": sys, "time": time, "print": print}
    if extra_ns:
        ns.update(extra_ns)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), MAIN_PATH, "exec"), ns)
    return [ns[n] for n in names]


# ---------------------------------------------------------------- parser


def _parser():
    return _extract(["TEST_HOOK_PAGES", "parse_test_hook_args"])[1]


def test_parser_inert_without_flags(monkeypatch):
    monkeypatch.delenv("GNOSTR_TEST_DUMP_PAGE", raising=False)
    parse = _parser()
    open_page, dump, cleaned = parse(["gnostr", "--gapplication-welcome"])
    assert (open_page, dump) == (None, False)
    assert cleaned == ["gnostr", "--gapplication-welcome"]  # untouched


def test_parser_space_and_equals_forms(monkeypatch):
    monkeypatch.delenv("GNOSTR_TEST_DUMP_PAGE", raising=False)
    parse = _parser()
    assert parse(["gnostr", "--open-page", "feed", "--dump-page"]) == (
        "feed",
        True,
        ["gnostr"],
    )
    assert parse(["gnostr", "--open-page=global"]) == ("global", False, ["gnostr"])
    # flags land anywhere in argv; foreign args survive in order
    assert parse(["gnostr", "-v", "--open-page", "menu", "--x", "y"]) == (
        "menu",
        False,
        ["gnostr", "-v", "--x", "y"],
    )


def test_parser_env_dump_companion(monkeypatch):
    monkeypatch.setenv("GNOSTR_TEST_DUMP_PAGE", "1")
    parse = _parser()
    assert parse(["gnostr"]) == (None, True, ["gnostr"])
    monkeypatch.setenv("GNOSTR_TEST_DUMP_PAGE", "0")
    assert parse(["gnostr"]) == (None, False, ["gnostr"])


def test_parser_unknown_page_rejected(monkeypatch, capsys):
    monkeypatch.delenv("GNOSTR_TEST_DUMP_PAGE", raising=False)
    parse = _parser()
    open_page, dump, cleaned = parse(["gnostr", "--open-page", "settings"])
    assert open_page is None  # wrong page beats silent wrong navigation
    assert cleaned == ["gnostr"]
    err = capsys.readouterr().err
    assert "settings" in err and "menu" in err


def test_parser_pages_match_dispatch():
    """The advertised page set is exactly what test_open_page handles."""
    pages = _extract(["TEST_HOOK_PAGES"])[0]
    assert pages == ("menu", "feed", "global")


# ------------------------------------------------------- dispatch / id


class _FakeWin:
    def __init__(self, visible="login", show_content=True, nav_page="feed"):
        self.menu_calls = []
        self.show_calls = []
        self._visible = visible
        self._show = show_content
        self.main_stack = type(
            "S", (), {"get_visible_child_name": lambda s: self._visible}
        )()
        self.split_view = self  # get/set_show_content below
        self.content_nav = type(
            "N",
            (),
            {
                "get_visible_page": lambda s: (
                    "feed_view" if nav_page == "feed" else "other"
                )
            },
        )()
        self.feed_view = "feed_view"
        self.active_feed_type = "following"

    def on_menu_selected(self, r_id):
        self.menu_calls.append(r_id)

    def set_show_content(self, v):
        self.show_calls.append(v)
        self._show = v

    def get_show_content(self):
        return self._show


def _win_method(name):
    return _extract([name], class_name="MainWindow")[0]


def test_dispatch_feed_and_global_use_menu_row_path():
    dispatch = _win_method("test_open_page")
    w = _FakeWin()
    dispatch(w, "feed")
    assert w.menu_calls == ["following"]  # feed == default (following) row
    dispatch(w, "global")
    assert w.menu_calls == ["following", "global"]
    assert w.show_calls == []


def test_dispatch_menu_collapses_split_view():
    dispatch = _win_method("test_open_page")
    w = _FakeWin(show_content=True)
    dispatch(w, "menu")
    assert w.show_calls == [False]
    assert w.menu_calls == []


def test_page_id_reporting():
    page_id = _win_method("test_page_id")
    assert page_id(_FakeWin(visible="login")) == "login"
    assert page_id(_FakeWin(visible="app", show_content=False)) == "menu"
    assert (
        page_id(_FakeWin(visible="app", show_content=True, nav_page="feed"))
        == "following"
    )
    w = _FakeWin(visible="app", show_content=True, nav_page="feed")
    w.active_feed_type = "global"
    assert page_id(w) == "global"
    assert (
        page_id(_FakeWin(visible="app", show_content=True, nav_page="other")) == "app"
    )


# ------------------------------------------------------------- arm/tick


class _FakeGLib:
    def __init__(self):
        self.cb = None

    def timeout_add(self, _ms, cb):
        self.cb = cb
        return 1


class _FakeTime:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


def _arm_and_tick():
    ns_glib, ns_time = _FakeGLib(), _FakeTime()
    arm, tick = _extract(
        ["arm_test_hook", "_test_hook_tick"],
        class_name="MainWindow",
        extra_ns={"GLib": ns_glib, "time": ns_time},
    )
    return arm, tick, ns_glib, ns_time


def _armed_win(open_page, dump_page, visible="login"):
    """FakeWin with the extracted tick bound (arm_test_hook hands
    self._test_hook_tick to GLib.timeout_add)."""
    arm, tick, glib, ft = _arm_and_tick()
    w = _FakeWin(visible=visible)
    w.test_open_page = lambda p: w.menu_calls.append(p)
    w.test_page_id = lambda: "following" if w._visible == "app" else "login"
    w._test_hook_tick = lambda: tick(w)
    arm(w, open_page, dump_page)
    return w, tick, glib, ft


def test_tick_waits_for_app_then_dispatches_and_dumps_once(capsys):
    w, tick, glib, _ft = _armed_win("feed", True)
    assert glib.cb is not None
    assert tick(w) is True  # still on login: keep polling
    assert w.menu_calls == []
    w._visible = "app"
    assert tick(w) is False  # one-shot: source removed
    assert w.menu_calls == ["feed"]
    out = capsys.readouterr().out
    assert out.count("GNOSTR_TEST_PAGE following") == 1


def test_tick_dump_only_never_navigates(capsys):
    w, tick, _glib, _ft = _armed_win(None, True, visible="app")
    assert tick(w) is False
    assert w.menu_calls == []
    assert "GNOSTR_TEST_PAGE following" in capsys.readouterr().out


def test_tick_deadline_on_logged_out_device(capsys):
    w, tick, _glib, ft = _armed_win("feed", True)
    ft.now += 21.0  # past the 20 s deadline, still logged out
    assert tick(w) is False
    assert w.menu_calls == []  # cannot navigate a logged-out app
    assert "GNOSTR_TEST_PAGE login" in capsys.readouterr().out
