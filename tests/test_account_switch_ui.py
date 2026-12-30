"""Multi-account-switching-v1 Phase 2: switcher UI + orchestration (spec §E).

Tier-1 tests for the main.py / dialogs.py / sidebar.py seams. main.py and
dialogs.py import gi at module level and their classes derive from mocked
GObject types, so — same pattern as test_follow_sync.py /
test_startup_keyring_async.py — the methods under test are extracted from
source with ast and bound to lightweight fake selves. Widget-structure
assertions follow the source-scan style of test_relay_settings_ui.py.

Covered:
  * switch orchestration order: flush-before-unbind, teardown, async unlock,
    perform_login tail, FORCED relay pull (relays stay connected so the
    _relay_pull_pending CONNECTED edge never fires), follows reload;
  * logout: flush before set_keys(None, None); plain logout keeps the key
    (spec §E), purge=True keeps the destructive path;
  * login-page saved-account list rendering + one-tap unlock;
  * startup scheduling: registry -> current_account slot, empty registry ->
    legacy migration on a worker;
  * RelayPreferencesWindow Global toggle wiring -> client.set_relay_global
    and the clearly-marked global section routing;
  * sidebar switcher wiring (source-level: switch / add / logout delegates).
"""

import ast
import os
import traceback as _traceback
import types
from unittest.mock import MagicMock

import gnostr

_HERE = os.path.dirname(os.path.abspath(__file__))
_MAIN_PATH = os.path.normpath(os.path.join(_HERE, "..", "src", "gnostr", "main.py"))
_DIALOGS_PATH = os.path.normpath(
    os.path.join(_HERE, "..", "src", "gnostr", "dialogs.py")
)
_SIDEBAR_PATH = os.path.normpath(
    os.path.join(_HERE, "..", "src", "gnostr", "ui", "sidebar.py")
)
_MAIN_SRC = open(_MAIN_PATH, encoding="utf-8").read()
_DIALOGS_SRC = open(_DIALOGS_PATH, encoding="utf-8").read()
_SIDEBAR_SRC = open(_SIDEBAR_PATH, encoding="utf-8").read()

PK_A = "a" * 64
PK_B = "b" * 64


def _extract(src, path, cls_name, method_name):
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls_name
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    exec(compile(ast.Module(body=[fn], type_ignores=[]), path, "exec"), _ns)
    return _ns[method_name]


_ns = None


def main_ns(**extra):
    """Fresh exec namespace for ast-extracted MainWindow methods. The loads
    recorder captures every load_key_for_async(pk, cb) scheduling so tests
    can drive the completion by hand (the worker thread never runs here)."""
    loads = []
    workers = []
    ns = {
        "__package__": "gnostr",
        "gnostr": gnostr,
        "traceback": _traceback,
        "GLib": types.SimpleNamespace(idle_add=lambda fn, *a: (fn(*a), False)[1]),
        "Adw": MagicMock(),
        "Gtk": MagicMock(),
        "ImageLoader": MagicMock(),
        "KeyManager": MagicMock(),
        "load_key_for_async": lambda pk, cb: loads.append((pk, cb)) or True,
        "migrate_legacy_key": MagicMock(return_value=None),
        "run_off_main": lambda worker, cb: workers.append((worker, cb)),
    }
    ns.update(extra)
    globals()["_ns"] = ns
    return ns, loads, workers


def bind_main(name, win, ns):
    """Bind MainWindow.<name> (real source) onto the fake window."""
    global _ns
    _ns = ns
    meth = _extract(_MAIN_SRC, _MAIN_PATH, "MainWindow", name)
    tree = ast.parse(_MAIN_SRC)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MainWindow"
    )
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name)
    if any(
        isinstance(d, ast.Name) and d.id == "staticmethod" for d in fn.decorator_list
    ):
        setattr(win, name, meth)  # staticmethod: call without self
    else:
        setattr(win, name, types.MethodType(meth, win))
    return meth


class Rec:
    """Recording attribute stub: every method call appends `name.method`."""

    def __init__(self, name, log):
        self._name = name
        self._log = log

    def __getattr__(self, attr):
        def _rec(*a):
            self._log.append(f"{self._name}.{attr}:{a!r}")

        return _rec


class FakeClient:
    def __init__(self, win, registry=None, current=None, my_pubkey=None):
        self.accounts_registry = registry if registry is not None else {}
        self.current_account = current
        self.my_pubkey = my_pubkey
        self._win = win
        self._accounts = []

    def flush_relay_list_publish(self):
        self._win.calls.append("flush")

    def set_keys(self, pub, priv):
        self._win.calls.append(("set_keys", pub, priv))

    def remove_account_row(self, pk):
        self._win.calls.append(("remove_account_row", pk))

    def purge_account(self, pk):
        self._win.calls.append(("purge_account", pk))

    def fetch_user_relays(self, replace=False):
        self._win.calls.append(("fetch_user_relays", replace))

    def pull_relay_list(self, reason="pull"):
        # GNOSTR-RELAYCFG-R3: the forced §D pull opens the collect window.
        self._win.calls.append(("pull_relay_list", reason))

    def fetch_contacts(self):
        self._win.calls.append("fetch_contacts")

    def fetch_own_mute_list(self):
        self._win.calls.append("fetch_own_mute_list")

    def add_account(self, pk):
        self._win.calls.append(("add_account", pk))

    def list_accounts(self):
        return list(self._accounts)


class FakeWin:
    """Fake MainWindow for the switch / logout / startup orchestration."""

    def __init__(self, registry=None, current=None, my_pubkey=None):
        self.calls = []
        self.client = FakeClient(self, registry, current, my_pubkey)
        self.priv_key = "p" * 64
        self.pub_key = my_pubkey
        self.active_feed_type = "following"
        self.main_stack = Rec("main_stack", self.calls)
        self.feed_view = Rec("feed_view", self.calls)
        self.sidebar = Rec("sidebar", self.calls)
        self.event_widgets = {"stale": "row"}
        self.saved_accounts_box = Rec("saved_box", self.calls)
        self._startup_login_superseded = False
        self.toasts = []
        self.logins = []
        self.feeds = []
        self.startup_keys = []
        self.refreshes = 0

    def add_toast(self, toast):
        self.toasts.append(toast)

    def perform_login(self, nsec):
        self.logins.append(nsec)

    def switch_feed(self, feed_type):
        self.feeds.append(feed_type)

    def _pop_to_feed_root(self):
        self.calls.append("pop_to_root")

    def _stop_appdata_sync(self):
        self.calls.append("stop_appdata")

    def _refresh_key_banner(self):
        self.calls.append("key_banner")

    def _refresh_saved_accounts(self):
        self.refreshes += 1

    def _on_startup_key(self, saved):
        self.startup_keys.append(saved)


# ----------------------------------------------------------- switch (§E)


def test_switch_order_flush_first_teardown_async_unlock_forced_pull():
    ns, loads, workers = main_ns()
    win = FakeWin(my_pubkey=PK_A)
    for name in ("switch_to_account", "_teardown_account_ui", "_on_switch_key"):
        bind_main(name, win, ns)

    win.switch_to_account(PK_B)

    # 1. flush the OUTGOING account's kind-10002 FIRST (R2) ...
    assert win.calls[0] == "flush"
    # 2. ... then render teardown + read-side unbind, in that order.
    assert ("set_keys", None, None) in win.calls
    assert win.calls.index("flush") < win.calls.index(("set_keys", None, None))
    assert "pop_to_root" in win.calls and "feed_view.end_feed:()" in win.calls
    assert win.event_widgets == {}  # previous account's rows dropped
    assert "sidebar.update_dm_badge:(0,)" in win.calls
    assert "sidebar.update_account_identity:()" in win.calls
    # 3. keyring unlock scheduled off the main thread, not run inline.
    assert [pk for pk, _ in loads] == [PK_B]

    # completion on the main thread: perform_login tail + FORCED pull.
    loads[0][1]("nsec-test")
    assert win.logins == ["nsec-test"]
    assert ("pull_relay_list", "login") in win.calls  # R3: forced reconcile pull
    assert "fetch_user_relays" not in [c[0] for c in win.calls if isinstance(c, tuple)]
    assert "fetch_contacts" in win.calls and "fetch_own_mute_list" in win.calls
    assert win.feeds == ["following"]  # §E.3 landing feed


def test_switch_same_account_is_noop():
    ns, loads, workers = main_ns()
    win = FakeWin(my_pubkey=PK_A)
    bind_main("switch_to_account", win, ns)
    win.switch_to_account(PK_A)
    assert win.calls == []
    assert loads == []


def test_switch_failed_unlock_falls_back_to_login_page():
    ns, loads, workers = main_ns()
    win = FakeWin(my_pubkey=PK_A)
    for name in ("switch_to_account", "_teardown_account_ui", "_on_switch_key"):
        bind_main(name, win, ns)
    win.switch_to_account(PK_B)
    loads[0][1](None)  # keyring slot gone / user cancelled the unlock
    assert win.logins == []
    assert "main_stack.set_visible_child_name:('login',)" in win.calls
    assert win.refreshes == 1  # saved list refreshed (manual entry fallback)
    assert len(win.toasts) == 1


# ------------------------------------------------------------- logout (§E)


def test_logout_flushes_before_unbind_and_keeps_key():
    ns, loads, workers = main_ns()
    win = FakeWin(my_pubkey=PK_A)
    bind_main("on_logout_clicked", win, ns)

    win.on_logout_clicked()

    assert win.calls[0] == "flush"  # R2: while the signer still exists
    assert ("set_keys", None, None) in win.calls
    assert win.calls.index("flush") < win.calls.index(("set_keys", None, None))
    # plain logout KEEPS the key + registry row (spec §E):
    ns["KeyManager"].delete_key.assert_not_called()
    ns["KeyManager"].delete_key_for.assert_not_called()
    assert ("remove_account_row", PK_A) not in win.calls
    assert ("purge_account", PK_A) not in win.calls
    assert "sidebar.update_account_identity:()" in win.calls
    assert win.refreshes == 1  # logged-out account now a one-tap row


def test_logout_purge_keeps_destructive_behavior():
    ns, loads, workers = main_ns()
    win = FakeWin(my_pubkey=PK_A)
    bind_main("on_logout_clicked", win, ns)

    win.on_logout_clicked(purge=True)

    assert win.calls[0] == "flush"
    ns["KeyManager"].delete_key.assert_called_once_with()
    ns["KeyManager"].delete_key_for.assert_called_once_with(PK_A)
    assert ("remove_account_row", PK_A) in win.calls
    assert ("purge_account", PK_A) in win.calls


# ------------------------------------------------- login page saved list (§E)


class RecBox:
    def __init__(self):
        self.appended = []
        self.visible = None

    def get_first_child(self):
        return None

    def remove(self, _child):
        pass

    def append(self, widget):
        self.appended.append(widget)

    def set_visible(self, v):
        self.visible = v


def test_saved_accounts_list_renders_and_hides():
    ns, loads, workers = main_ns()
    win = FakeWin()
    win.saved_accounts_box = RecBox()
    win.client._accounts = [
        {"pubkey": PK_A, "display_name": "Alice", "name": None, "picture": None},
        {"pubkey": PK_B, "display_name": None, "name": None, "picture": None},
    ]
    bind_main("_refresh_saved_accounts", win, ns)
    bind_main("_saved_account_label", win, ns)

    win._refresh_saved_accounts()

    assert win.saved_accounts_box.visible is True
    # label + 2 account buttons
    assert len(win.saved_accounts_box.appended) == 3
    labels = [
        c.kwargs.get("label")
        for c in ns["Gtk"].Label.call_args_list
        if c.kwargs.get("label")
    ]
    assert "Alice" in labels
    npub_stub = win._saved_account_label({"pubkey": PK_B})
    assert npub_stub.startswith("npub1") and "…" in npub_stub
    assert npub_stub in labels
    # each button wired to the one-tap unlock
    for btn in win.saved_accounts_box.appended[1:]:
        signals = [c.args[0] for c in btn.connect.call_args_list]
        assert "clicked" in signals

    # empty registry -> section hidden
    win.client._accounts = []
    win._refresh_saved_accounts()
    assert win.saved_accounts_box.visible is False


def test_one_tap_unlock_runs_login_tail():
    ns, loads, workers = main_ns()
    win = FakeWin()
    for name in ("on_saved_account_clicked", "_on_saved_account_unlock"):
        bind_main(name, win, ns)

    win.on_saved_account_clicked(PK_B)
    assert win._startup_login_superseded is True
    assert [pk for pk, _ in loads] == [PK_B]
    loads[0][1]("nsec-x")
    assert win.logins == ["nsec-x"]
    assert win.feeds == ["following"]

    # missing slot: toast + manual entry fallback, no login
    win2 = FakeWin()
    for name in ("on_saved_account_clicked", "_on_saved_account_unlock"):
        bind_main(name, win2, ns)
    win2.on_saved_account_clicked(PK_B)
    loads[-1][1](None)
    assert win2.logins == []
    assert len(win2.toasts) == 1


# ----------------------------------------------------------- startup (§E)


def test_startup_registry_unlocks_current_account():
    ns, loads, workers = main_ns()
    win = FakeWin(registry={PK_B: {"pubkey": PK_B}}, current=PK_B)
    bind_main("_startup_keyring_lookup", win, ns)

    win._startup_keyring_lookup()

    assert [pk for pk, _ in loads] == [PK_B]
    assert workers == []  # no migration when the registry exists


def test_startup_empty_registry_migrates_on_worker():
    ns, loads, workers = main_ns()
    ns["migrate_legacy_key"] = MagicMock(return_value=PK_A)
    win = FakeWin()
    for name in ("_startup_keyring_lookup", "_on_legacy_migrated"):
        bind_main(name, win, ns)

    win._startup_keyring_lookup()

    assert len(workers) == 1  # keyring work off the main thread
    worker, cb = workers[0]
    assert worker() == PK_A
    ns["migrate_legacy_key"].assert_called_once_with({}, win.client.add_account)
    cb(PK_A)
    assert [pk for pk, _ in loads] == [PK_A]

    # nothing to migrate -> same completion as "no key" (bunker restore path)
    win2 = FakeWin()
    bind_main("_on_legacy_migrated", win2, ns)
    win2._on_legacy_migrated(None)
    assert win2.startup_keys == [None]


# ------------------------------------------------- relay Global toggle (§E)


def _bind_dialogs(name, win):
    tree = ast.parse(_DIALOGS_SRC)
    cls = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "RelayPreferencesWindow"
    )
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name)
    ns = {"__package__": "gnostr"}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), _DIALOGS_PATH, "exec"), ns)
    meth = ns[name]
    setattr(win, name, types.MethodType(meth, win))
    return meth


class FakeRelayWin:
    def __init__(self):
        self.client = MagicMock()


def test_global_toggle_calls_set_relay_global():
    win = FakeRelayWin()
    _bind_dialogs("_on_global_toggled", win)
    switch = MagicMock()
    switch.get_active.return_value = True
    win._on_global_toggled(switch, None, "wss://relay.x")
    win.client.set_relay_global.assert_called_once_with("wss://relay.x", True)
    switch.get_active.return_value = False
    win._on_global_toggled(switch, None, "wss://relay.y")
    win.client.set_relay_global.assert_called_with("wss://relay.y", False)


def _dialogs_src_of(cls_name, method_name):
    tree = ast.parse(_DIALOGS_SRC)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls_name
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    return ast.unparse(fn)


def test_relay_row_exposes_global_switchrow():
    src = _dialogs_src_of("RelayPreferencesWindow", "_build_relay_row")
    assert "Adw.SwitchRow" in src
    assert "title='Global'" in src  # ast.unparse normalizes to single quotes
    assert "entry.get('global')" in src  # reflects current flag
    assert "_on_global_toggled" in src  # wired to the client API


def test_relay_page_renders_global_rows_inline():
    # RELAY-GLOBAL-FIX: the separate (never-populated) Global section is gone;
    # refresh renders the EFFECTIVE set (account ∪ global) into the single
    # list, and the row builder carries a clear 'Global' indicator.
    page = _dialogs_src_of("RelayPreferencesWindow", "_build_relay_page")
    assert "global_relay_group" not in page
    refresh = _dialogs_src_of("RelayPreferencesWindow", "refresh")
    assert "global_relay_group" not in refresh
    assert "effective_relay_entries" in refresh  # merged account ∪ global
    row = _dialogs_src_of("RelayPreferencesWindow", "_build_relay_row")
    assert "entry.get('global')" in row  # indicator decision
    assert "'Global'" in row  # the pill label


# ------------------------------------------- RELAY-GLOBAL-FIX regression


class _RecWidget:
    """Records children/suffixes so tests can assert on built rows."""

    def __init__(self, **kw):
        self.kw = kw
        self.rows = []
        self.suffixes = []

    def add_row(self, r):
        self.rows.append(r)

    def add_suffix(self, s):
        self.suffixes.append(s)

    def set_subtitle(self, s):
        self.subtitle = s

    def set_size_request(self, *a):
        pass

    def set_valign(self, *a):
        pass

    def set_sensitive(self, *a):
        pass

    def set_activatable(self, *a):
        pass

    def set_active(self, v):
        self.active = v

    def set_can_focus(self, *a):
        pass

    def add_css_class(self, c):
        pass

    def connect(self, *a):
        pass

    def get_expanded(self):
        return False

    def set_expanded(self, v):
        pass


class _RecordingGroup:
    def __init__(self):
        self.rows = []

    def add(self, r):
        self.rows.append(r)

    def remove(self, r):
        if r in self.rows:
            self.rows.remove(r)


def _bind_relay_win_method(win, name, ns):
    tree = ast.parse(_DIALOGS_SRC)
    cls = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "RelayPreferencesWindow"
    )
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name)
    fn.decorator_list.clear()
    exec(compile(ast.Module(body=[fn], type_ignores=[]), _DIALOGS_PATH, "exec"), ns)
    setattr(win, name, types.MethodType(ns[name], win))


def test_global_toggle_keeps_row_in_list():
    # RELAY-GLOBAL-FIX regression: toggling 'global' used to drop the row
    # from the relay list entirely — refresh only iterated the account
    # bucket, so the entry (and its edit/remove affordances) vanished.
    from types import SimpleNamespace

    from test_relay_settings_ui import FakeClient

    ns = {
        "__package__": "gnostr",
        "Adw": SimpleNamespace(
            ExpanderRow=_RecWidget, SwitchRow=_RecWidget, ActionRow=_RecWidget
        ),
        "Gtk": SimpleNamespace(
            Button=_RecWidget,
            Box=_RecWidget,
            Label=_RecWidget,
            Align=SimpleNamespace(CENTER=0),
            Orientation=SimpleNamespace(HORIZONTAL=0),
        ),
        "vocab": SimpleNamespace(text=lambda k: k),
    }

    class Win:
        def __init__(self, client):
            self.client = client
            self.relay_rows = {}
            self.relay_group = _RecordingGroup()
            self.add_relay_row = object()

        def _role_summary(self, roles):
            return "roles"

        def _fill_details(self, url):
            pass

        def _set_row_badges(self, url, box):
            pass

        def _refresh_seed_rows(self):
            pass

        def _refresh_sync_status(self):
            # RELAYCFG-R5: refresh() ends with the sync-status/conflict pass;
            # this fake only exercises the relay-row path.
            pass

        def _on_enabled_toggled(self, *a):
            pass

        def _on_role_toggled(self, *a):
            pass

        def _on_global_toggled(self, *a):
            pass

        def _on_add_search_seed(self, *a):
            pass

    c = FakeClient(
        entries=[{"url": "wss://relay.x", "roles": ["read", "write"], "enabled": True}]
    )
    c.global_relay_entries = []
    win = Win(c)
    for m in ("refresh", "_build_relay_row"):
        _bind_relay_win_method(win, m, ns)

    win.refresh()
    assert "wss://relay.x" in win.relay_rows

    assert c.set_relay_global("wss://relay.x", True) is True
    win.refresh()
    # the row survives the toggle ...
    assert "wss://relay.x" in win.relay_rows
    assert (
        c.global_relay_entries and c.global_relay_entries[0]["url"] == "wss://relay.x"
    )
    # ... carries the Global indicator ...
    row = win.relay_rows["wss://relay.x"]["row"]
    assert any(getattr(s, "kw", {}).get("label") == "Global" for s in row.suffixes)
    # ... and stays manageable: global switch + remove button are wired.
    assert "global" in win.relay_rows["wss://relay.x"]["switches"]
    assert any(
        getattr(s, "kw", {}).get("icon_name") == "user-trash-symbolic"
        for s in row.suffixes
    )

    assert c.set_relay_global("wss://relay.x", False) is True
    win.refresh()
    assert "wss://relay.x" in win.relay_rows


# ------------------------------------------------------ sidebar switcher (§E)


def _sidebar_src_of(method_name):
    tree = ast.parse(_SIDEBAR_SRC)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Sidebar"
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    return ast.unparse(fn)


def test_sidebar_switcher_delegates_to_main_window():
    init = _sidebar_src_of("__init__")
    assert "account_button" in init and "MenuButton" in init
    # GtkMenuButton is not a GtkToggleButton in GTK 4.20+ (runtime 51):
    # connect("toggled", ...) crashes startup with "unknown signal name".
    # House signal for active-state is notify::active (see dialogs.py Enabled
    # switch note). Phone-found regression 2026-12-29.
    # ast.unparse normalizes string quotes to single quotes.
    init_q = init.replace('"', "'")
    assert "account_button.connect('toggled'" not in init_q
    assert "account_button.connect('notify::active'" in init_q
    # Adw.ActionRow exposes add_prefix()/add_suffix() only — set_prefix()
    # raised AttributeError and the popover rendered blank on the phone.
    assert "set_prefix(" not in _SIDEBAR_SRC and "set_suffix(" not in _SIDEBAR_SRC
    assert "account_popover" in init
    pop = _sidebar_src_of("_rebuild_account_popover")
    assert "list_accounts" in pop  # registry-driven rows
    assert "switch_to_account" in _sidebar_src_of("_on_account_row_activated")
    assert "on_login_clicked" in _sidebar_src_of("_on_account_add_clicked")
    assert "confirm_logout" in _sidebar_src_of("_on_account_logout_clicked")
    ident = _sidebar_src_of("update_account_identity")
    assert "list_accounts" in ident and "set_text" in ident
