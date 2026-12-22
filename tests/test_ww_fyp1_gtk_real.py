#!/usr/bin/env python3
"""WW-FYP-1 tier-2 real-GTK harness (never pytest-collected; conftest
ignores *_gtk_real.py — run standalone:

    xvfb-run -a /usr/bin/python3 tests/test_ww_fyp1_gtk_real.py

Proves the two contracts mocks cannot fake:

A) Welcome wizard W1: the boxed Go row is a REAL Adw.ActionRow inside a
   REAL Gtk.ListBox (FLX1 lesson: rows outside a listbox fire
   gtk_list_box_row_grab_focus criticals), and emitting its real
   `clicked` signal routes the user to Find Your People via
   main_window.show_find_people AFTER the wizard closes (no stranded
   wizard over the new view).
B) Find Your People first-boot auto-fetch (James 2026-12-16): constructing
   the real FindPeopleView with zero follows AND zero applied packs fires
   client.fetch_interest_packs() exactly once with the loading label
   already set; accounts with follows or applied packs do NOT auto-fetch
   (manual Load button stays the only path for them).

Self-skips with exit 77 when GTK4/Adw or a display is absent.
"""

import os
import pathlib
import sys
import types

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, GLib, Gtk
except Exception:
    sys.exit(77)

try:
    if not Gtk.init_check():
        sys.exit(77)
except Exception:
    sys.exit(77)

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "gnostr"

# ---------------------------------------------------------------------------
# Stub packages (house pattern, cf. test_compose_gtk_real): importing the
# real gnostr package runs __init__ -> window.ui, a compiled GResource that
# is absent outside an installed build. Load the two views directly.
# heavy sibling imports inside find_people.py (packs/nostr_utils/renderer/
# vocab) are stubbed — this harness drives construction + navigation only,
# not protocol code. vocab is stubbed to identity so the loading label can
# be asserted by its key.
# ---------------------------------------------------------------------------

_pkg = types.ModuleType("gnostr")
_pkg.__path__ = [str(SRC)]
sys.modules["gnostr"] = _pkg
_ui = types.ModuleType("gnostr.ui")
_ui.__path__ = [str(SRC / "ui")]
sys.modules["gnostr.ui"] = _ui

_packs = types.ModuleType("gnostr.packs")
_packs.shortened_handle = lambda pk: (pk or "")[:8]
_packs.pack_title = lambda ev: "stub pack"
sys.modules["gnostr.packs"] = _packs
_nu = types.ModuleType("gnostr.nostr_utils")
_nu.hex_to_npub = lambda pk: "npub1stub"
_nu.resolve_profile_identifier = lambda *a, **k: None
sys.modules["gnostr.nostr_utils"] = _nu
_rend = types.ModuleType("gnostr.renderer")
_rend.ImageLoader = object
sys.modules["gnostr.renderer"] = _rend


def _load(name, path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# vocab is loaded REAL (its settings probe has a hard fallback; copy is
# asserted via the module's own text() so friendly/technical mode both
# pass the loading-label check).
vocab = _load("gnostr.vocab", SRC / "vocab.py")
welcome = _load("gnostr.ui.welcome", SRC / "ui" / "welcome.py")
find_people = _load("gnostr.ui.find_people", SRC / "ui" / "find_people.py")

# Hard-fallback settings path: the host may carry an older compiled gnostr
# schema; reading keys that schema lacks aborts (g_error/SIGTRAP), not a
# Python exception. Pin _settings() to None so the wizard takes its
# documented schema-missing path (writes become no-ops).
welcome._settings = lambda: None

# ---------------------------------------------------------------------------
# Gtk critical/error spy (FLX1: ActionRow-in-box criticals were invisible
# to mocks and to plain stdout).
# ---------------------------------------------------------------------------

CRITICALS = []


def _log_spy(_domain, level, message, _user_data):
    if level in (GLib.LogLevelFlags.LEVEL_CRITICAL, GLib.LogLevelFlags.LEVEL_ERROR):
        CRITICALS.append(message.strip())


GLib.log_set_handler(
    None,
    GLib.LogLevelFlags.LEVEL_ERROR | GLib.LogLevelFlags.LEVEL_CRITICAL,
    _log_spy,
    None,
)

FAILS = []


def check(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'}: {name}{' :: ' + detail if detail else ''}")
    if not ok:
        FAILS.append(name)


def _walk(node):
    yield node
    child = node.get_first_child()
    while child is not None:
        yield from _walk(child)
        child = child.get_next_sibling()


# ---------------------------------------------------------------------------
# A) Wizard W1 row -> real click -> navigation
# ---------------------------------------------------------------------------


class SpyMainWindow(Gtk.Window):
    def __init__(self):
        super().__init__()
        self.nav_calls = []  # records wizard visibility AT ROUTING TIME
        self.wizard = None

    def show_find_people(self):
        visible_at_route = self.wizard.get_visible() if self.wizard else None
        self.nav_calls.append(visible_at_route)


def scenario_wizard():
    mw = SpyMainWindow()
    wiz = welcome.WelcomeWizard(mw)
    mw.wizard = wiz
    w1 = wiz.steps[1]

    boxes = [
        w
        for w in _walk(w1)
        if isinstance(w, Gtk.ListBox) and "boxed-list" in w.get_css_classes()
    ]
    check("A1 W1 carries a real boxed-list Gtk.ListBox", len(boxes) == 1)
    if not boxes:
        return
    rows = [w for w in _walk(boxes[0]) if isinstance(w, Adw.ActionRow)]
    check("A2 the Go row is a real Adw.ActionRow inside the ListBox", len(rows) == 1)
    if not rows:
        return
    row = rows[0]
    check(
        "A3 Go row shows the FEATURES copy verbatim",
        row.get_title() == welcome.FEATURES["find-people"]["label"],
        repr(row.get_title()),
    )
    check(
        "A4 row is a GtkListBoxRow child of the listbox (FLX1 contract)",
        isinstance(row, Gtk.ListBoxRow) and row.get_parent() is boxes[0],
    )

    buttons = [
        w
        for w in _walk(row)
        if isinstance(w, Gtk.Button) and "flat" in w.get_css_classes()
    ]
    check("A5 Go button present (flat, W4 copy)", len(buttons) == 1)
    if not buttons:
        return
    go = buttons[0]
    check(
        "A6 Go button uses the shared W4 label",
        go.get_label() == welcome.WELCOME_STRINGS["w4_go"],
        repr(go.get_label()),
    )

    # Drive the REAL connected handler the house-real way.
    go.emit("clicked")
    # nav_calls records wiz.get_visible() AT the instant show_find_people
    # is called: False proves _on_go closed (hid) the wizard before
    # routing — no wizard may strand over the new view.
    check(
        "A7 click routed once, with the wizard already hidden at routing "
        "time (close-before-route ordering, real Adw close() semantics)",
        mw.nav_calls == [False],
        str(mw.nav_calls),
    )
    check(
        "A9 wizard window stays hidden after Go",
        wiz.get_visible() is False,
        f"visible={wiz.get_visible()}",
    )
    wiz.close()


# ---------------------------------------------------------------------------
# B) FYP first-boot auto-fetch
# ---------------------------------------------------------------------------


class StubDb:
    def __init__(self, follows):
        self._follows = list(follows)

    def get_following_list(self, _pk):
        return list(self._follows)


class StubClient:
    def __init__(self, follows=(), applied=None):
        self.db = StubDb(follows)
        self.my_pubkey = "ab" * 32
        self.applied = dict(applied or {})
        self.fetch_calls = 0

    def connect(self, _signal, _cb):
        return 1

    def disconnect(self, _handler):
        pass

    def get_applied_packs(self):
        return dict(self.applied)

    def fetch_interest_packs(self, limit=50):
        self.fetch_calls += 1

    def share_card_relays(self):
        return []


class StubMain:
    def __init__(self, client):
        self.client = client

    def add_toast(self, _toast):
        pass


def _build_view(client):
    return find_people.FindPeopleView(StubMain(client))


def scenario_autoload():
    # Brand-new account: zero follows, zero applied packs.
    c1 = StubClient(follows=(), applied={})
    view1 = _build_view(c1)
    check(
        "B1 zero follows + zero applied packs auto-fetches exactly once",
        c1.fetch_calls == 1,
        f"fetch_calls={c1.fetch_calls}",
    )
    check(
        "B2 packs region already shows the loading label (guided, not asked)",
        view1.packs_status.get_text() == vocab.text("fyp_packs_loading"),
        repr(view1.packs_status.get_text()),
    )
    check(
        "B3 manual Load button remains as the retry affordance",
        any(isinstance(w, Gtk.Button) for w in _walk(view1)),
    )
    view1.run_dispose()  # GTK4: Widget.destroy() no longer exists

    # Account with follows: unchanged behavior, no auto-fetch.
    c2 = StubClient(follows=["cd" * 32], applied={})
    view2 = _build_view(c2)
    check(
        "B4 account with follows is NOT auto-fetched",
        c2.fetch_calls == 0,
        f"fetch_calls={c2.fetch_calls}",
    )
    view2.run_dispose()

    # Account with applied packs (even zero follows): no auto-fetch.
    c3 = StubClient(
        follows=(), applied={"39089:author:gnostr-pack/x": {"event": {}, "relay": None}}
    )
    view3 = _build_view(c3)
    check(
        "B5 account with applied packs is NOT auto-fetched",
        c3.fetch_calls == 0,
        f"fetch_calls={c3.fetch_calls}",
    )
    view3.run_dispose()


def main():
    scenario_wizard()
    scenario_autoload()
    check(
        "C1 zero Gtk criticals/errors during the run",
        CRITICALS == [],
        str(CRITICALS[:3]),
    )
    if FAILS:
        print(f"RESULT: {len(FAILS)} FAIL(S)")
        return 1
    print("RESULT: all checks PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
