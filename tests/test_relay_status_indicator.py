"""GNOSTR-RELAYSTATUS: relay failures -> status-bar indicator (world icon swap).

Done-when contract, verified here:
- The Global Feed nav glyph is the bundled globe (network-server vacated).
- The relay indicator reuses network-server-symbolic + a dialog-warning badge.
- set_relay_status([]) is normal (dim/neutral); set_relay_status([issues]) is
  warning (color class + badge + count tooltip).
- Routine relay sync/failure noise no longer fires a top-of-window toast; it
  routes to the status-bar indicator instead.
- _relay_issue_list merges the client's live per-relay error map with the
  MainWindow-side transient advisories.

conftest mocks gi, so Sidebar/MainWindow are unconstructable; real methods are
ast-extracted and bound to fakes (house pattern from test_sidebar_trim.py), and
widget-construction contracts are read off the AST/source.
"""

import ast
import os
import types
from unittest.mock import Mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_MAIN_PATH = os.path.normpath(os.path.join(_HERE, "..", "src", "gnostr", "main.py"))
_SIDEBAR_PATH = os.path.normpath(
    os.path.join(_HERE, "..", "src", "gnostr", "ui", "sidebar.py")
)


def _extract(path, cls_name, *names):
    """Compile the named FunctionDefs out of one class (gi is mocked)."""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls_name
    )
    ns = {"__package__": "gnostr"}
    for name in names:
        fn = next(
            n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name
        )
        mod = ast.Module(body=[fn], type_ignores=[])
        exec(compile(mod, path, "exec"), ns)
    return ns


def _src(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


# --- icon swap (scope 4) --------------------------------------------------


def test_global_feed_uses_globe_not_network_server():
    src = _src(_SIDEBAR_PATH)
    assert '("global", "Global Feed", "gnostr-globe")' in src
    assert '("global", "Global Feed", "network-server")' not in src


def test_relay_indicator_reuses_the_vacated_glyph_plus_warning_badge():
    src = _src(_SIDEBAR_PATH)
    assert 'new_from_icon_name("network-server-symbolic")' in src
    assert 'new_from_icon_name("dialog-warning-symbolic")' in src
    assert "self.relay_button.set_popover(self.relay_popover)" in src
    assert "self.status_row.append(self.relay_button)" in src


# --- set_relay_status state machine (scope 2) ------------------------------


def _sidebar_with_indicators():
    ns = _extract(_SIDEBAR_PATH, "Sidebar", "set_relay_status")
    sidebar = Mock()
    return ns["set_relay_status"], sidebar


def test_relay_status_normal_is_dim_and_hides_badge():
    fn, sidebar = _sidebar_with_indicators()
    fn(sidebar, [])
    sidebar.relay_icon.add_css_class.assert_called_once_with("dim-label")
    sidebar.relay_icon.remove_css_class.assert_called_with("warning")
    sidebar.relay_badge.set_visible.assert_called_once_with(False)
    tip = sidebar.relay_button.set_tooltip_text.call_args[0][0]
    assert "connected" in tip.lower()


def test_relay_status_warning_adds_color_and_badge_and_count_tooltip():
    fn, sidebar = _sidebar_with_indicators()
    issues = [
        {"relay": "wss://relay.example", "error": "boom", "last_publish": "Note OK"},
        {"relay": "wss://other.example", "error": "timeout", "last_publish": ""},
    ]
    fn(sidebar, issues)
    sidebar.relay_icon.add_css_class.assert_called_once_with("warning")
    sidebar.relay_icon.remove_css_class.assert_any_call("dim-label")
    sidebar.relay_badge.set_visible.assert_called_once_with(True)
    tip = sidebar.relay_button.set_tooltip_text.call_args[0][0]
    assert "2 relay" in tip and "details" in tip.lower()
    # The popover is rebuilt from the issue list on every state change.
    sidebar._rebuild_relay_popover.assert_called_once_with(issues)


# --- recurring relay noise no longer toasts (scope 2/5) -------------------


def _main_window():
    ns = _extract(
        _MAIN_PATH,
        "MainWindow",
        "on_relay_sync_conflicts",
        "on_relay_write_suggest",
        "on_relay_connected",
        "on_subscribe_failed",
        "_relay_issue_list",
    )
    win = Mock()
    win._relay_notes = {}
    win.client = types.SimpleNamespace(relay_last_error={}, relay_last_publish={})
    return ns, win


def test_sync_conflict_updates_indicator_not_toast():
    ns, win = _main_window()
    ns["on_relay_sync_conflicts"](win, Mock(), "Note differs from another device")
    win.add_toast.assert_not_called()
    win._refresh_relay_indicator.assert_called_once()
    assert win._relay_notes["__sync__"] == "Note differs from another device"


def test_write_suggest_updates_indicator_not_toast():
    ns, win = _main_window()
    ns["on_relay_write_suggest"](win, Mock(), "wss://bad.example")
    win.add_toast.assert_not_called()
    win._refresh_relay_indicator.assert_called_once()
    assert "wss://bad.example" in win._relay_notes


def test_sub_limit_updates_indicator_not_toast_but_live_failure_still_cards():
    ns, win = _main_window()
    ns["on_subscribe_failed"](win, Mock(), "sub-1", "wss://capped.example", "sub_limit")
    win.add_toast.assert_not_called()
    # sub_limit is degradation, not a refused live subscription: no failure card.
    win.failure_card.show_subscribe_failure.assert_not_called()
    assert "wss://capped.example" in win._relay_notes
    # The non-sub_limit path still routes to the legible failure card (kept).
    win2 = Mock()
    win2._relay_notes = {}
    ns["on_subscribe_failed"](win2, Mock(), "sub-2", "wss://gone.example", "closed")
    assert win2.failure_card.show_subscribe_failure.called


def test_relay_connected_clears_the_stale_advisory():
    ns, win = _main_window()
    win._relay_notes["wss://flaky.example"] = "boom"
    ns["on_relay_connected"](win, Mock(), "wss://flaky.example")
    assert "wss://flaky.example" not in win._relay_notes
    win._refresh_relay_indicator.assert_called_once()


def test_handler_bodies_no_longer_call_add_toast_for_relay_noise():
    src = _src(_MAIN_PATH)
    for name in ("on_relay_sync_conflicts", "on_relay_write_suggest"):
        tree = ast.parse(src)
        cls = next(
            n
            for n in tree.body
            if isinstance(n, ast.ClassDef) and n.name == "MainWindow"
        )
        fn = next(
            n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name
        )
        calls = {
            c.func.attr
            for c in ast.walk(fn)
            if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
        }
        assert "add_toast" not in calls, f"{name} must not toast relay noise"
        assert "_refresh_relay_indicator" in calls


# --- _relay_issue_list merge (scope 3) -------------------------------------


def test_issue_list_merges_client_errors_with_notes_and_last_publish():
    ns, win = _main_window()
    win.client = types.SimpleNamespace(
        relay_last_error={"wss://down.example": "Connection refused"},
        relay_last_publish={
            "wss://down.example": "Note REJECTED",
            "wss://ok.example": "Note OK",
        },
    )
    win._relay_notes = {"wss://blocked.example": "Keeps blocking your posts"}
    issues = ns["_relay_issue_list"](win)
    by_relay = {i["relay"]: i for i in issues}
    assert by_relay["wss://down.example"]["error"] == "Connection refused"
    assert by_relay["wss://down.example"]["last_publish"] == "Note REJECTED"
    assert by_relay["wss://blocked.example"]["error"] == "Keeps blocking your posts"


def test_relay_indicator_refresh_is_inert_without_sidebar():
    # A duck-typed window fake with no sidebar must not raise.
    win = Mock()
    win.sidebar = None
    win._relay_notes = {}
    win.client = types.SimpleNamespace(relay_last_error={}, relay_last_publish={})
    ns = _extract(
        _MAIN_PATH, "MainWindow", "_refresh_relay_indicator", "_relay_issue_list"
    )
    ns["_refresh_relay_indicator"](win)  # no exception
