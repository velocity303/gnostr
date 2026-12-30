#!/usr/bin/env python3
"""Sidebar relay-popover real-GTK harness (never pytest-collected;
conftest ignores *_gtk_real.py — run standalone:

    xvfb-run -a /usr/bin/python3 tests/test_sidebar_relay_popover_gtk_real.py

Regression pass for the blade17-found blank-feed crash (invisible to
Tier-1: conftest mocks gi, so _rebuild_relay_popover's body was only ever
AST-read, never executed):

  * Gtk.Clamp does not exist (it is Adw.Clamp). The AttributeError aborted
    _rebuild_relay_popover AFTER a manual old.unparent() had already freed
    the popover's previous child, leaving the popover holding a dangling
    pointer. The next rebuild's get_child() returned whatever widget had
    reused that memory — in the live app, FeedView's box — and unparent()
    detached it, blanking the entire feed (no header, no list).

Checks (real widget tree, duck-typed self — house pattern from
test_sidebar_account_gtk_real.py):
  1. set_relay_status([]) constructs the healthy popover without raising;
  2. set_relay_status([issue]) constructs the warning popover without
     raising; child is an Adw.Clamp with one row per issue;
  3. repeated rebuilds never raise and the popover child stays live;
  4. a sentinel page+box allocated between rebuilds keeps its parent —
     the exact corruption that blanked the feed;
  5. no Gtk criticals during any of the above.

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
# installed build) — same pattern as test_sidebar_account_gtk_real.py.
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


GLib.log_set_handler(
    None,
    GLib.LogLevelFlags.LEVEL_ERROR | GLib.LogLevelFlags.LEVEL_CRITICAL,
    _log_handler,
)

from gi.repository import Adw  # noqa: E402
from gnostr.ui.sidebar import Sidebar  # noqa: E402

failures = []


def check(label, ok):
    print(("PASS: " if ok else "FAIL: ") + label)
    if not ok:
        failures.append(label)


def make_self():
    fake = types.SimpleNamespace()
    fake.relay_icon = Gtk.Image()
    fake.relay_badge = Gtk.Image()
    fake.relay_button = Gtk.MenuButton()
    fake.relay_popover = Gtk.Popover()
    fake.relay_popover.set_child(Gtk.Box())  # mirrors Sidebar.__init__
    for name in (
        "set_relay_status",
        "_rebuild_relay_popover",
        "_relay_issue_row",
    ):
        raw = inspect.getattr_static(Sidebar, name)
        fn = getattr(Sidebar, name)
        setattr(fake, name, fn if isinstance(raw, staticmethod) else fn.__get__(fake))
    return fake


ISSUES = [
    {"relay": "wss://relay.nostr.band", "error": "🟡 Warning/Error", "last_publish": ""},
    {"relay": "wss://relay.damus.io", "error": "connection refused", "last_publish": "ok"},
]

sf = make_self()

# 1. healthy path must not raise
try:
    sf.set_relay_status([])
    check("set_relay_status([]) does not raise", True)
except Exception as e:
    check(f"set_relay_status([]) does not raise ({e!r})", False)

# 2. warning path must not raise; child is an Adw.Clamp with one row per issue
try:
    sf.set_relay_status(ISSUES)
    child = sf.relay_popover.get_child()
    ok = isinstance(child, Adw.Clamp)
    inner = child.get_child() if ok else None
    rows = list(inner) if inner is not None else []
    check("warning popover child is Adw.Clamp", ok)
    check("one popover row per issue", len(rows) == len(ISSUES))
except Exception as e:
    check(f"set_relay_status(issues) does not raise ({e!r})", False)

# 3. repeated rebuilds stay live (this is what flapped on a fresh install)
try:
    for i in range(5):
        sf.set_relay_status(ISSUES if i % 2 else [])
    check("repeated rebuilds do not raise", True)
    check(
        "popover child still live",
        isinstance(sf.relay_popover.get_child(), Adw.Clamp),
    )
except Exception as e:
    check(f"repeated rebuilds do not raise ({e!r})", False)

# 4. sentinel parentage: the exact corruption that blanked the feed. A page
#    with a box child, built between rebuilds, must keep its parent after
#    further rebuilds (dangling popover child used to unparent strangers).
try:
    page = Adw.NavigationPage()
    victim = Gtk.Box()
    victim.append(Gtk.HeaderBar())
    page.set_child(victim)
    for i in range(6):
        sf.set_relay_status(ISSUES if i % 2 else [])
    check("sentinel box keeps its parent across rebuilds", victim.get_parent() is page)
    check("sentinel page still reports its child", page.get_child() is victim)
except Exception as e:
    check(f"sentinel check did not raise ({e!r})", False)

# 5. no Gtk criticals
check(f"no Gtk criticals ({criticals[:3]})", not criticals)

sys.exit(1 if failures else 0)
