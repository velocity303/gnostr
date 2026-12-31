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
import re
import textwrap
import types
from unittest.mock import Mock

from gnostr import failure_copy

_HERE = os.path.dirname(os.path.abspath(__file__))
_MAIN_PATH = os.path.normpath(os.path.join(_HERE, "..", "src", "gnostr", "main.py"))
_SIDEBAR_PATH = os.path.normpath(
    os.path.join(_HERE, "..", "src", "gnostr", "ui", "sidebar.py")
)
_CARD_PATH = os.path.normpath(
    os.path.join(_HERE, "..", "src", "gnostr", "ui", "failure_card.py")
)
_CLIENT_PATH = os.path.normpath(os.path.join(_HERE, "..", "src", "gnostr", "client.py"))


def _extract(path, cls_name, *names):
    """Compile the named FunctionDefs out of one class (gi is mocked)."""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls_name
    )
    ns = {"__package__": "gnostr"}
    # main.py handlers call the copy engine as a module global; bind it here so
    # an ast-extracted method can call it exactly as the live class does
    # (failure_copy is gi-free, so importing it in the suite is safe).
    ns["failure_copy"] = failure_copy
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


def test_sub_limit_updates_indicator_not_toast():
    ns, win = _main_window()
    ns["on_subscribe_failed"](win, Mock(), "sub-1", "wss://capped.example", "sub_limit")
    win.add_toast.assert_not_called()
    win.failure_card.show_subscribe_failure.assert_not_called()
    assert "wss://capped.example" in win._relay_notes


def test_live_subscribe_failure_routes_to_indicator_not_card():
    """GNOSTR-RELAYSTATUS-FIX: a refused live subscription is recurring
    connection/sync noise. It writes a per-relay note (so the popover has a
    row for that relay) and refreshes the indicator — the window-disrupting
    failure card is gone from this path entirely."""
    ns, win = _main_window()
    ns["on_subscribe_failed"](win, Mock(), "sub-2", "wss://gone.example", "closed")
    win.add_toast.assert_not_called()
    win.failure_card.show_subscribe_failure.assert_not_called()
    assert "wss://gone.example" in win._relay_notes
    assert win._relay_notes["wss://gone.example"]  # a real plain-language note
    win._refresh_relay_indicator.assert_called_once()


def test_connection_shaped_publish_failure_routes_to_indicator():
    """A publish no sync server answered is connection noise, not a verdict
    on the user's post: it writes the __publish__ note and never paints the
    card, so an offline device stays quiet across auto-retry rounds."""
    ns = _extract(_MAIN_PATH, "MainWindow", "on_publish_result")
    win = Mock()
    win._relay_notes = {}
    ns["on_publish_result"](
        win, Mock(), "abc", False, "no relay acknowledged", "", "Post"
    )
    win.add_toast.assert_not_called()
    win.failure_card.show_publish_failure.assert_not_called()
    assert "__publish__" in win._relay_notes
    win._refresh_relay_indicator.assert_called_once()


def test_policy_rejection_still_gets_the_failure_card():
    """A genuine one-shot verdict on the user's own event (a relay refusing
    the content) keeps the failure card with Retry now / Later."""
    ns = _extract(_MAIN_PATH, "MainWindow", "on_publish_result")
    win = Mock()
    win._relay_notes = {}
    client = types.SimpleNamespace(publish_stats={}, device_queue_count=lambda: 0)
    ns["on_publish_result"](
        win, client, "abc", False, "blocked: content policy", "", "Post"
    )
    win.failure_card.show_publish_failure.assert_called_once()
    assert "__publish__" not in win._relay_notes


def test_bare_device_backlog_does_not_paint_the_card():
    """Waiting posts alone are connection noise: set_queue_count must record
    the count but must not paint/surface the card by itself any more."""
    ns = _extract(_CARD_PATH, "FailureCard", "set_queue_count")
    card = Mock()
    card._active_failure = False
    ns["set_queue_count"](card, 3)
    assert card._queued == 3
    card._paint.assert_not_called()
    card.set_visible.assert_not_called()
    # A live failure still owns the card: a backlog update must not hide it.
    card2 = Mock()
    card2._active_failure = True
    ns["set_queue_count"](card2, 0)
    card2.set_visible.assert_not_called()


def test_no_card_or_toast_path_for_recurring_connection_errors():
    """Acceptance pin (b): no failure-card or top-of-window-toast call is
    reachable from the recurring connection/sync paths."""
    main_src = _src(_MAIN_PATH)
    tree = ast.parse(main_src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MainWindow"
    )

    def calls(name):
        fn = next(
            n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name
        )
        return {
            c.func.attr
            for c in ast.walk(fn)
            if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
        }

    sub = calls("on_subscribe_failed")
    assert "show_subscribe_failure" not in sub
    assert "add_toast" not in sub
    assert "_refresh_relay_indicator" in sub
    # The publish path keeps the card ONLY for genuine one-shot rejections:
    # the connection-shape gate must sit in front of every card/toast call.
    pub_src = ast.unparse(
        next(
            n
            for n in cls.body
            if isinstance(n, ast.FunctionDef) and n.name == "on_publish_result"
        )
    )
    assert "is_connection_shaped" in pub_src
    assert pub_src.index("is_connection_shaped") < pub_src.index("show_publish_failure")


# --- plain-language copy for connection-shaped failures --------------------


def test_connection_shape_gate_matches_the_retry_bucket():
    """The routing decision and the auto-retry decision must be the SAME
    bucket, so a failure can never be both auto-retried and carded."""
    # The exact string _fail_publish emits when no relay answered at all.
    assert failure_copy.is_connection_shaped("no relay acknowledged")
    assert failure_copy.is_connection_shaped("")
    assert failure_copy.is_connection_shaped("not connected")
    assert not failure_copy.is_connection_shaped("blocked: content policy")
    assert not failure_copy.is_connection_shaped("pow: compute a higher difficulty")


def test_plain_language_connection_reasons():
    assert failure_copy.connect_error_text("[Errno 111] Connection refused") == (
        "Connection refused"
    )
    assert failure_copy.connect_error_text("ping/pong timed out") == (
        "Stopped responding"
    )
    assert (
        failure_copy.connect_error_text("getaddrinfo failed")
        == "Server name could not be resolved"
    )
    assert failure_copy.connect_error_text("SSL: CERTIFICATE_VERIFY_FAILED") == (
        "Secure connection failed"
    )
    assert failure_copy.connect_error_text("weird") == "Connection problem"
    # Popover notes stay free of protocol jargon.
    assert failure_copy.subscribe_note("auth: need sig") == (
        "Sign-in needed to read from this server"
    )
    assert "blocked" in failure_copy.subscribe_note("blocked: policy").lower()


def test_client_on_err_parks_a_plain_language_detail():
    """The websocket error callback must park a plain phrase into
    relay_last_error (via a WARNING ConnectionState), not the raw exception,
    because the popover renders that value verbatim."""
    tree = ast.parse(_src(_CLIENT_PATH))
    on_err = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "on_err"
    )
    body = ast.unparse(on_err)
    assert "connect_error_text" in body
    assert 'status="WARNING"' in body.replace("'", '"')


# --- popover content (acceptance pin (a)) ----------------------------------


class _W:
    """Recording stand-in for a Gtk widget (gi is mocked in this suite)."""

    def __init__(self, tag="box", **kw):
        self.tag = tag
        self.text = kw.get("label", "")
        self.children = []
        self.css = []
        self._child = None

    def append(self, w):
        self.children.append(w)

    def set_child(self, c):
        self._child = c
        self.children.append(c)

    def get_child(self):
        return self._child

    def add_css_class(self, c):
        self.css.append(c)

    def set_text(self, t):
        self.text = t

    def get_text(self):
        return self.text

    def __getattr__(self, name):
        def _noop(*a, **k):
            return None

        return _noop


def _fake_gi():
    class _Orient:
        HORIZONTAL = "h"
        VERTICAL = "v"

    class _Wrap:
        WORD_CHAR = "word_char"

    return {
        "Gtk": types.SimpleNamespace(
            Box=lambda **kw: _W("box", **kw),
            Label=lambda **kw: _W("label", **kw),
            Separator=lambda **kw: _W("sep", **kw),
            Widget=lambda **kw: _W("widget", **kw),
            Popover=lambda **kw: _W("popover", **kw),
            Orientation=_Orient,
            PackEnd=1,
            JustifyFill="fill",
        ),
        # The clamp is Adw.Clamp — GTK4 has no Gtk.Clamp (the shipped bug; see
        # tests/test_relay_popover_gtk_real.py). The fake stays typelib-accurate
        # so a regression cannot hide behind a permissive fake.
        "Adw": types.SimpleNamespace(Clamp=lambda **kw: _W("clamp", **kw)),
        "Pango": types.SimpleNamespace(WrapMode=_Wrap),
    }


def _popover_texts(issues):
    src = _src(_SIDEBAR_PATH)
    ns = _fake_gi()
    for name in ("_rebuild_relay_popover", "_relay_issue_row"):
        m = re.search(rf"^    def {name}\b.*?(?=\n    def |\Z)", src, re.M | re.S)
        assert m, name
        exec(textwrap.dedent(m.group(0)), ns)
    sidebar = Mock()
    sidebar.relay_popover = _W("popover")
    sidebar._relay_issue_row = types.MethodType(ns["_relay_issue_row"], sidebar)
    ns["_rebuild_relay_popover"](sidebar, issues)
    out = []

    def walk(node):
        text = getattr(node, "text", "")
        if text:
            out.append(text)
        for child in getattr(node, "children", []):
            walk(child)

    walk(sidebar.relay_popover.get_child())
    return out


def test_popover_lists_every_failing_relay_with_reason_and_publish_state():
    """Acceptance pin (a): with relay_last_error/_relay_notes populated the
    popover is NOT empty — every failing relay gets a row with its plain
    reason and its last publish state."""
    issues = [
        {
            "relay": "wss://down.example",
            "error": "Connection refused",
            "last_publish": "Note REJECTED",
        },
        {
            "relay": "wss://flaky.example",
            "error": "Stopped responding",
            "last_publish": "",
        },
    ]
    texts = _popover_texts(issues)
    assert "wss://down.example" in texts
    assert "Connection refused" in texts
    assert "Last publish: Note REJECTED" in texts
    assert "wss://flaky.example" in texts
    assert "Stopped responding" in texts
    assert "All relays connected" not in texts


def test_popover_healthy_row_and_is_never_constructed_blank():
    """The empty-state row exists, and the sidebar seeds the popover with it
    at construction — a blank panel was the reported bug."""
    assert _popover_texts([]) == ["All relays connected"]
    src = _src(_SIDEBAR_PATH)
    assert "self.relay_popover.set_child(Gtk.Box())" not in src
    assert src.index("self._rebuild_relay_popover([])") < src.index(
        "self.relay_button.set_popover(self.relay_popover)"
    )


def test_pseudo_relay_notes_get_plain_headings():
    """__sync__/__publish__ must never render as a hostname in the popover."""
    ns, win = _main_window()
    win._relay_notes = {"__sync__": "Note differs", "__publish__": "Couldn't reach"}
    by_relay = {i["relay"]: i["error"] for i in ns["_relay_issue_list"](win)}
    assert by_relay["Relay sync"] == "Note differs"
    assert by_relay["Publishing"] == "Couldn't reach"
    assert "__sync__" not in by_relay and "__publish__" not in by_relay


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


# --- STATUS-LONGPRESS: touch-reachable status summary -----------------------


def test_status_longpress_wiring_source_contract():
    """The footer status row carries a Gtk.GestureLongPress whose handler
    rebuilds + pops the info popover, and set_relay_status caches the issues
    the popover renders (mobile has no hover; this is the only path to the
    tooltip info on touch-only devices)."""
    src = _src(_SIDEBAR_PATH)
    assert "Gtk.GestureLongPress.new()" in src
    assert '_status_long.connect("pressed", self._on_status_long_press)' in src
    assert "self.status_row.add_controller(_status_long)" in src
    assert "self._status_info_popover.set_parent(self.status_row)" in src
    # issues cached for the popover, filtered the same way as the glyph logic
    assert "self._relay_issues = issues" in src
    # popover rebuilt fresh on every press (no stale data)
    assert "_rebuild_status_info_popover()" in src
