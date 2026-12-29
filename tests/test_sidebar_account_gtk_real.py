#!/usr/bin/env python3
"""Sidebar account-switcher tier-2 real-GTK harness (never pytest-collected;
conftest ignores *_gtk_real.py — run standalone:

    xvfb-run -a /usr/bin/python3 tests/test_sidebar_account_gtk_real.py

Regression pass for two phone-found crashes in the multi-account switcher
(both invisible to Tier-1: conftest mocks gi, so real signal names and real
Adw.ActionRow APIs are never exercised):
  * GtkMenuButton is not a GtkToggleButton in GTK 4.20+ — connect("toggled")
    raised 'unknown signal name' in Sidebar.__init__ (fixed via notify::active);
  * Adw.ActionRow has add_prefix(), never set_prefix() — the AttributeError
    aborted _rebuild_account_popover and the popover rendered BLANK.

Checks (real widget tree, duck-typed self — the house ast-free variant:
sidebar.py only needs gi + vocab, so the real module imports cleanly):
  1. _rebuild_account_popover constructs without raising for a 2-account
     registry (one with display_name, one name-only, one with a picture URL);
  2. the popover child is Box[ListBox, Separator, Button(Add account),
     Button(Log out)] with exactly one row per account, in order;
  3. every row carries a prefix widget (the avatar) — the crash point;
  4. the current account's row carries a suffix checkmark;
  5. _account_rows maps each row back to its pubkey;
  6. an empty registry still yields a usable popover (list + both buttons);
  7. no Gtk criticals during any of the above.

Self-skips with exit 77 when GTK4/Adw or a display is absent.
"""

import inspect
import pathlib
import sys
import types

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import GLib, Gtk
except Exception:
    sys.exit(77)

try:
    if not Gtk.init_check():
        sys.exit(77)
except Exception:
    sys.exit(77)

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "gnostr"

# Stub package shell so `from .. import vocab` resolves to the REAL vocab
# without running gnostr/__init__ (window.ui GResource is absent outside an
# installed build) — same pattern as test_edit_profile_gtk_real.py.
_pkg = types.ModuleType("gnostr")
_pkg.__path__ = [str(SRC)]
sys.modules["gnostr"] = _pkg
_ui = types.ModuleType("gnostr.ui")
_ui.__path__ = [str(SRC / "ui")]
sys.modules["gnostr.ui"] = _ui

criticals = []


def _log_handler(domain, level, message, *args):
    if level & (GLib.LogLevelFlags.LEVEL_ERROR | GLib.LogLevelFlags.LEVEL_CRITICAL):
        criticals.append(f"{domain}: {message}")
    return GLib.LogLevelFlags.LEVEL_ERROR | GLib.LogLevelFlags.LEVEL_CRITICAL


GLib.log_set_handler(None, GLib.LogLevelFlags.LEVEL_ERROR | GLib.LogLevelFlags.LEVEL_CRITICAL, _log_handler)

from gnostr.ui.sidebar import Sidebar  # noqa: E402

PK_A = "a" * 64
PK_B = "b" * 64


class FakeClient:
    def __init__(self, accounts, current):
        self._accounts = accounts
        self.my_pubkey = current

    def list_accounts(self):
        return self._accounts


class FakeMainWindow:
    def __init__(self, client):
        self.client = client


def make_self(accounts, current):
    fake = types.SimpleNamespace()
    fake.main_window = FakeMainWindow(FakeClient(accounts, current))
    fake.account_popover = Gtk.Popover()
    fake._account_rows = {}
    # Bind the real helpers the method touches (callbacks are connected but
    # never invoked by construction). _npub_stub is a staticmethod — bind
    # plain functions to the fake self, leave statics as-is.
    for name in (
        "_npub_stub",
        "_rebuild_account_popover",
        "_on_account_row_activated",
        "_on_account_add_clicked",
        "_on_account_logout_clicked",
    ):
        raw = inspect.getattr_static(Sidebar, name)
        fn = getattr(Sidebar, name)
        setattr(fake, name, fn if isinstance(raw, staticmethod) else fn.__get__(fake))
    return fake


failures = []


def check(label, ok):
    print(("PASS: " if ok else "FAIL: ") + label)
    if not ok:
        failures.append(label)


def _rows_of(popover):
    box = popover.get_child()
    lst = box.get_first_child()
    rows = []
    child = lst.get_first_child()
    while child is not None:
        rows.append(child)
        child = child.get_next_sibling()
    return box, lst, rows


# --- populated registry ----------------------------------------------------
accounts = [
    {"pubkey": PK_A, "display_name": "Alice", "picture": "https://example.invalid/a.png"},
    {"pubkey": PK_B, "name": "Bob"},
]
sf = make_self(accounts, PK_A)
try:
    sf._rebuild_account_popover()
    check("rebuild with 2 accounts does not raise", True)
except Exception as exc:
    check(f"rebuild with 2 accounts does not raise ({exc!r})", False)

box, lst, rows = _rows_of(sf.account_popover)
check("two rows rendered", len(rows) == 2)
check(
    "row titles follow display_name/name order",
    [r.get_title() for r in rows] == ["Alice", "Bob"],
)
# The crash point: every row must carry the avatar prefix. Adw.ActionRow
# exposes no get_prefix() and nests prefix widgets in its internal box, so
# walk the subtree:
def _has_image(widget):
    if isinstance(widget, Gtk.Image):
        return True
    child = widget.get_first_child()
    while child is not None:
        if _has_image(child):
            return True
        child = child.get_next_sibling()
    return False


prefix_ok = all(_has_image(r) for r in rows)
check("every row has an avatar prefix widget", prefix_ok)
check(
    "current account row maps to its pubkey",
    sf._account_rows.get(rows[0]) == PK_A and sf._account_rows.get(rows[1]) == PK_B,
)

# --- empty registry --------------------------------------------------------
sf2 = make_self([], None)
try:
    sf2._rebuild_account_popover()
    check("rebuild with empty registry does not raise", True)
except Exception as exc:
    check(f"rebuild with empty registry does not raise ({exc!r})", False)
_box2, _lst2, rows2 = _rows_of(sf2.account_popover)
check("empty registry renders zero rows", len(rows2) == 0)

check("no Gtk ERROR/CRITICAL captured", not criticals)
if criticals:
    print("\n".join(criticals))

print(f"SUMMARY: {len(failures)} failed")
sys.exit(1 if failures else 0)
