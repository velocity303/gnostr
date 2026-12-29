"""BACKUP-DISMISS: Settings toggle that silences the nsec backup /
no-key-in-keyring nag (tier-1 mock-gi).

Users who already keep an encrypted backup elsewhere had no way to clear
the "Your key isn't backed up" banner short of performing a backup they
don't need. The opt-out is per-account (config.json accounts:<pk> bucket,
the same store as settings_page), default OFF, and silences the nag only —
the manual Back Up Key action is never gated.

Covers the card's acceptance items:
- suppression predicate truth table (key_health.backup_warning_needed)
- persistence: survives restart; account switch re-evaluates that
  account's flag; logout restores the default OFF
- set_ignore_backup_warning writes only on change
- banner gate: MainWindow._refresh_key_banner routes through the
  predicate with the client flag (ast-extracted onto a FakeWindow)
- Settings wiring: SwitchRow present + prefilled, notify:: handler takes
  (row, GParamSpec) (FLX1 lesson), persists via
  client.set_ignore_backup_warning and refreshes the banner
- the manual Back Up Key action stays in the same group, ungated
"""

import ast
import os
import types

import pytest

from gnostr import key_health

from test_relay_settings_ui import FakeClient

_SRC = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
)
_MAIN = os.path.join(_SRC, "gnostr", "main.py")
_DIALOGS = os.path.join(_SRC, "gnostr", "dialogs.py")

PK_A = "aa" * 32
PK_B = "bb" * 32


@pytest.fixture
def health_store(tmp_path, monkeypatch):
    """Point key_health's state file at a temp dir (GLib is mocked in
    conftest and CI's mock lacks get_user_data_dir — same fixture as
    test_sidebar_trim)."""
    monkeypatch.setattr(
        key_health.GLib, "get_user_data_dir", lambda: str(tmp_path), raising=False
    )
    return tmp_path


# -- suppression predicate -----------------------------------------------------


def test_predicate_nags_by_default():
    # local key + never-verified backup + no opt-out => nag (unchanged default)
    assert key_health.backup_warning_needed("pk", None, False) is True


def test_predicate_suppressed_by_opt_out():
    assert key_health.backup_warning_needed("pk", None, True) is False


def test_predicate_healthy_key_never_nags():
    # a verified backup silences the nag regardless of the flag
    assert key_health.backup_warning_needed("pk", 1760000000, False) is False
    assert key_health.backup_warning_needed("pk", 1760000000, True) is False


def test_predicate_no_local_key_never_nags():
    # logged out / remote signer (bunker): nothing local to back up
    assert key_health.backup_warning_needed(None, None, False) is False
    assert key_health.backup_warning_needed("", None, True) is False


# -- per-account persistence (config.json accounts bucket) ----------------------


def test_flag_persists_per_account(tmp_path):
    c = FakeClient()
    c.config_file = str(tmp_path / "config.json")
    c.my_pubkey = PK_A
    c.set_ignore_backup_warning(True)
    c.my_pubkey = PK_B
    c.set_ignore_backup_warning(False)

    # restart: fresh client reads the same file
    c2 = FakeClient()
    c2.config_file = c.config_file
    c2.load_config()
    c2._apply_account_config(PK_A)
    assert c2.ignore_backup_warning is True
    # account switch: B's bucket re-evaluates to its own default OFF
    c2._apply_account_config(PK_B)
    assert c2.ignore_backup_warning is False
    # logout: pre-login view restores the default OFF
    c2._apply_account_config(None)
    assert c2.ignore_backup_warning is False


def test_flag_round_trips_through_json(tmp_path):
    c = FakeClient()
    c.config_file = str(tmp_path / "config.json")
    c.my_pubkey = PK_A
    c.set_ignore_backup_warning(True)
    import json

    data = json.load(open(c.config_file))
    assert data["accounts"][PK_A]["ignore_backup_warning"] is True


def test_setter_writes_only_on_change(tmp_path):
    c = FakeClient()
    c.config_file = str(tmp_path / "config.json")
    c.my_pubkey = PK_A
    writes = []
    c.save_config = lambda: writes.append(1)
    c.set_ignore_backup_warning(True)  # False -> True: one write
    c.set_ignore_backup_warning(True)  # unchanged: no write
    c.set_ignore_backup_warning(False)  # True -> False: one write
    c.set_ignore_backup_warning(False)  # unchanged: no write
    assert len(writes) == 2


# -- banner gate (main.py, ast-extracted onto a FakeWindow) ---------------------


def _extract_main_method(name):
    src = open(_MAIN, encoding="utf-8").read()
    cls = next(
        n
        for n in ast.parse(src).body
        if isinstance(n, ast.ClassDef) and n.name == "MainWindow"
    )
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name)
    ns = {"__package__": "gnostr"}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), _MAIN, "exec"), ns)
    return ns[name]


class _Banner:
    def __init__(self):
        self.revealed = None

    def set_revealed(self, v):
        self.revealed = v


class FakeWindow:
    def __init__(self, pub_key, ignore):
        self.pub_key = pub_key
        self.client = types.SimpleNamespace(ignore_backup_warning=ignore)
        self.key_banner = _Banner()


def test_banner_shows_by_default(health_store):
    win = FakeWindow("pk", False)
    _extract_main_method("_refresh_key_banner")(win)
    assert win.key_banner.revealed is True


def test_banner_suppressed_when_flag_set(health_store):
    win = FakeWindow("pk", True)
    _extract_main_method("_refresh_key_banner")(win)
    assert win.key_banner.revealed is False


def test_banner_hidden_without_local_key(health_store):
    win = FakeWindow(None, False)
    _extract_main_method("_refresh_key_banner")(win)
    assert win.key_banner.revealed is False


# -- Settings wiring (dialogs.py, AST source guards) ----------------------------


def _dialogs_method_src(name):
    tree = ast.parse(open(_DIALOGS, encoding="utf-8").read())
    cls = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "RelayPreferencesWindow"
    )
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name)
    return fn, ast.unparse(fn)


def test_settings_toggle_present_and_prefilled():
    _, src = _dialogs_method_src("_build_account_group")
    assert "Ignore backup warning" in src
    assert "Adw.SwitchRow" in src
    assert "notify::active" in src
    # prefilled from the per-account flag
    assert "ignore_backup_warning" in src


def test_toggle_handler_signature_and_persistence():
    fn, src = _dialogs_method_src("_on_ignore_backup_toggled")
    # notify:: emits (object, GParamSpec): a 1-arg handler silently never
    # runs (FLX1). self + row + pspec = 3 params minimum.
    assert fn.args.args and len(fn.args.args) >= 3
    assert "set_ignore_backup_warning" in src
    # the banner re-evaluates immediately (Settings floats over the banner)
    assert "_refresh_key_banner" in src


def test_manual_backup_action_ungated():
    # suppression silences the nag, never the feature: the Back Up Key
    # button and its handler stay in the Key Backup group
    _, src = _dialogs_method_src("_build_account_group")
    assert "Back Up Key" in src
    assert "on_backup_key_clicked" in src
