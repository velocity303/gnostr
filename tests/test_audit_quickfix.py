"""AUDIT-QUICKFIX regression tests (Gemini Neon audit, task t_84a4433d).

Three one-liner-class bugs, each with a deterministic vector:

1. Dead sweep timer — NostrClient.sweep_sub_budgets iterated
   getattr(self, "relays", {}) but the live relay map is self.active_relays
   (client.py __init__), so the 10 s timer in main.py
   (GLib.timeout_add_seconds(10, self._sweep_sub_budgets)) was a complete
   no-op: TTL'd queued subs and timed-out parked mandatory subs never
   expired/drained. Vector: an expired queued sub + an expired parked sub
   on a fake relay inside active_relays must be surfaced and dropped when
   the REAL sweep method runs.

2. close-request handler returns None — main.py wired
   lambda *_: (self._refresh_key_banner(), False)[0], indexing [0] (the
   banner-refresh return, None) instead of [1] (False). The handler
   contract (stated at main.py's _defer_present comment) is that a
   close-request handler MUST return False to allow the close. Vector:
   the REAL on_settings_clicked / _on_key_banner_backup handlers must
   return exactly False even when the banner refresh returns truthy.

3. Like counter can go negative — post_widget.py computed
   str(cur + (1 if self._liked else -1)) with no clamp, so an unlike
   against a "0" label rendered "-1". Vector: unlike at 0 stays at 0;
   the normal like/unlike cycle still counts 0 → 1 → 0.

House pattern throughout: real methods extracted from source via ast and
bound to lightweight fakes (test_req_budget.py / test_scroll_gate_wiring.py).
"""

import ast
import os
import time
from unittest.mock import MagicMock

_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.normpath(os.path.join(_HERE, "..", "src", "gnostr"))
_CLIENT_PATH = os.path.join(_SRC, "client.py")
_MAIN_PATH = os.path.join(_SRC, "main.py")
_POST_WIDGET_PATH = os.path.join(_SRC, "ui", "post_widget.py")


def _extract(path, cls_name, method_name, ns):
    """AST-extract cls.method from source and exec it into ns."""
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls_name
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    mod = ast.Module(body=[fn], type_ignores=[])
    exec(compile(mod, path, "exec"), ns)
    return ns[method_name]


def _extract_funcs(path, names, ns):
    """AST-extract top-level functions by name into ns."""
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    mods = [
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name in names
    ]
    assert len(mods) == len(names), f"missing functions in {path}: {names}"
    exec(compile(ast.Module(body=mods, type_ignores=[]), path, "exec"), ns)


# ---------------------------------------------------------------------------
# 1. Dead sweep timer
# ---------------------------------------------------------------------------


class FakeRelay:
    def __init__(self, url):
        self.url = url
        self.active_sub_ids = set()
        self.live_subs = set()
        self.ws = None  # drain no-ops without a socket
        self.is_connected = False
        self.surfaced = []

    def on_sub_limit(self, url):
        self.surfaced.append(url)


def _load_sweep_engine():
    """Real sweep_sub_budgets (NostrClient) + the real module-level budget
    engine it calls, in one namespace."""
    ns = {
        "time": time,
        "CLS_TTL": {3: 60.0, 4: 120.0},  # search / rank TTLs (spec §3)
        "SUB_BUDGET_PARK_S": 30.0,
        "relay_send_req_chunks": lambda *a, **k: None,
    }
    _extract_funcs(
        _CLIENT_PATH,
        ("budget_sweep", "_budget_surface", "_budget_drain", "sub_budget"),
        ns,
    )
    ns["sweep_sub_budgets"] = _extract(
        _CLIENT_PATH, "NostrClient", "sweep_sub_budgets", ns
    )
    return ns


class FakeClient:
    """Minimal self for the bound sweep method — ONLY active_relays, the
    attribute the real NostrClient.__init__ actually sets."""

    def __init__(self, relays):
        self.active_relays = relays


def test_sweep_expires_queued_and_parked_subs_via_active_relays():
    ns = _load_sweep_engine()
    relay = FakeRelay("wss://relay.example/ws")
    # Expired optional (search) queued sub: TTL 60 s, stamped 61 s ago.
    relay._budget_queue = [
        {
            "sub_id": "search-1",
            "cls": 3,
            "n_chunks": 1,
            "ts": time.monotonic() - 61.0,
            "filters": [{"search": "x"}],
            "snapshot": True,
        }
    ]
    # Expired parked mandatory sub: park bound 30 s, stamped 31 s ago.
    relay._budget_parked = {
        "dm-1": {"cls": 1, "ts": time.monotonic() - 31.0, "n_chunks": 1,
                 "filters": [{"#k": [4]}], "snapshot": False}
    }
    relay.live_subs.add("dm-1")

    client = FakeClient({"wss://relay.example/ws": relay})
    ns["sweep_sub_budgets"](client)

    # Both expired entries drained and surfaced exactly once each.
    assert relay._budget_queue == []
    assert relay._budget_parked == {}
    assert "dm-1" not in relay.live_subs
    assert relay.surfaced == ["wss://relay.example/ws", "wss://relay.example/ws"]


def test_sweep_is_noop_for_fresh_entries():
    ns = _load_sweep_engine()
    relay = FakeRelay("wss://relay.example/ws")
    relay._budget_queue = [
        {
            "sub_id": "search-1",
            "cls": 3,
            "n_chunks": 1,
            "ts": time.monotonic(),  # just queued — within TTL
            "filters": [{"search": "x"}],
            "snapshot": True,
        }
    ]
    client = FakeClient({"wss://relay.example/ws": relay})
    ns["sweep_sub_budgets"](client)
    assert len(relay._budget_queue) == 1
    assert relay.surfaced == []


def test_sweep_does_not_regress_to_dead_relays_attr():
    """The old bug iterated getattr(self, 'relays', {}) — an attribute that
    does not exist on NostrClient (the live map is active_relays). A client
    carrying ONLY the legacy 'relays' name must not sweep anything, proving
    the method reads active_relays and not a phantom attribute."""
    ns = _load_sweep_engine()
    relay = FakeRelay("wss://relay.example/ws")
    relay._budget_queue = [
        {
            "sub_id": "search-1",
            "cls": 3,
            "n_chunks": 1,
            "ts": time.monotonic() - 61.0,
            "filters": [{"search": "x"}],
            "snapshot": True,
        }
    ]

    class LegacyClient:
        relays = {"wss://relay.example/ws": relay}  # dead attribute name

    ns["sweep_sub_budgets"](LegacyClient())
    # Nothing swept: the queue survives untouched.
    assert len(relay._budget_queue) == 1
    assert relay.surfaced == []


# ---------------------------------------------------------------------------
# 2. close-request handler returns False
# ---------------------------------------------------------------------------


class FakePrefsWindow:
    instances = []

    def __init__(self, client, parent):
        self.client = client
        self.parent = parent
        self.handlers = {}
        self.presented = False
        self.visible_pages = []
        self.account_page = "ACCOUNT_PAGE"
        FakePrefsWindow.instances.append(self)

    def connect(self, signal, cb):
        self.handlers[signal] = cb

    def present(self):
        self.presented = True

    def set_visible_page(self, page):
        self.visible_pages.append(page)


def _load_main_handlers():
    ns = {"RelayPreferencesWindow": FakePrefsWindow}
    for name in ("on_settings_clicked", "_on_key_banner_backup"):
        _extract(_MAIN_PATH, "MainWindow", name, ns)
    return ns


class FakeMainWindow:
    def __init__(self):
        self.client = MagicMock()
        # Truthy banner refresh: the old [0] index returned THIS value from
        # the close-request handler instead of False.
        self._refresh_key_banner = lambda: "banner-refreshed"


def test_settings_close_request_handler_returns_false():
    FakePrefsWindow.instances.clear()
    ns = _load_main_handlers()
    mw = FakeMainWindow()
    ns["on_settings_clicked"](mw)
    win = FakePrefsWindow.instances[-1]
    assert win.presented is True
    assert "close-request" in win.handlers
    result = win.handlers["close-request"]()
    assert result is False, f"close-request must return False, got {result!r}"


def test_key_banner_backup_close_request_handler_returns_false():
    """The close-request HANDLER is the lambda wired inside
    _on_key_banner_backup — capture it off the fake window and assert it
    returns exactly False (the old [0] index returned the banner-refresh
    value instead)."""
    FakePrefsWindow.instances.clear()
    ns = _load_main_handlers()
    mw = FakeMainWindow()
    ns["_on_key_banner_backup"](mw, None)
    win = FakePrefsWindow.instances[-1]
    assert "close-request" in win.handlers
    result = win.handlers["close-request"]()
    assert result is False, f"close-request must return False, got {result!r}"


# ---------------------------------------------------------------------------
# 3. Like counter clamp
# ---------------------------------------------------------------------------


class FakeLabel:
    def __init__(self, text="0"):
        self._text = str(text)

    def get_label(self):
        return self._text

    def set_label(self, text):
        self._text = text


class FakePostWidget:
    def __init__(self, label="0", liked=False):
        self.event_id = "event-1"
        self.pubkey = "author-1"
        self._liked = liked
        self.lbl_likes = FakeLabel(label)
        self._activation_gated = lambda *_a: False
        self._update_like_icon = lambda: None
        self.main_window = MagicMock()
        self.main_window.pub_key = "me-1"
        self.main_window.client.publish_reaction.return_value = True


def _load_on_like():
    ns = {"Adw": MagicMock()}
    _extract(_POST_WIDGET_PATH, "PostWidget", "_on_like", ns)
    return ns["_on_like"]


def test_like_counter_clamps_at_zero():
    """Unlike against a '0' label must stay at 0, never render -1."""
    fn = _load_on_like()
    w = FakePostWidget(label="0", liked=True)
    fn(w, MagicMock())
    assert w.lbl_likes.get_label() == "0"
    w.main_window.client.publish_reaction.assert_called_once_with(
        "event-1", "author-1", "-"
    )


def test_like_counter_normal_cycle():
    """0 → like → 1 → unlike → 0 still counts correctly."""
    fn = _load_on_like()
    w = FakePostWidget(label="0", liked=False)
    fn(w, MagicMock())
    assert w.lbl_likes.get_label() == "1"
    assert w._liked is True
    fn(w, MagicMock())
    assert w.lbl_likes.get_label() == "0"
    assert w._liked is False


def test_like_counter_increments_from_nonzero():
    fn = _load_on_like()
    w = FakePostWidget(label="5", liked=False)
    fn(w, MagicMock())
    assert w.lbl_likes.get_label() == "6"