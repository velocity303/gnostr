"""Real-GTK mute-ux-v1 smoke (spec §7 tier 2).

Drives the REAL widget path: ProfileView's Mute/Unmute pill (label swap,
Undo toast restore, DM-thread pop), and ui.muted_list_view.MutedListView
(rows with npub fallback + date/source subtitle, per-row Unmute, empty
state, Unmute-all behind an Adw.AlertDialog). The headless ast tests
(tests/test_mute_ux.py) pin the client/db semantics; this file is the only
place the pill/toast/manager widgets are exercised against real GTK.

Runs standalone (NOT under the pytest suite: conftest mocks gi).
Skips cleanly with exit code 77 (meson "skip") when real GTK4/Adw or a
display is unavailable.

Usage:  xvfb-run -a /usr/bin/python3 tests/test_mute_ux_gtk_real.py
"""

import os
import sys
import tempfile

# Isolated user-data dir BEFORE any GLib use. NOTE (house pitfall): GLib
# caches XDG dirs on first call, so the env var alone does nothing once
# GTK is up — GLib.get_user_data_dir is patched directly below, and the
# db path is hard-asserted to live under the tmpdir (never touch the
# developer's real ~/.local/share/gnostr.db).
_TMPDIR = tempfile.mkdtemp(prefix="gnostr-muteux-test-")
os.environ["XDG_DATA_HOME"] = os.path.join(_TMPDIR, "data")

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Gtk, Adw, GLib
except Exception as e:  # no PyGObject / GTK4 / Adw on this interpreter
    print("SKIP: real GTK4/Adw unavailable (%s)" % e)
    sys.exit(77)

if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    print("SKIP: no display (run under xvfb-run)")
    sys.exit(77)

GLib.get_user_data_dir = lambda: os.path.join(_TMPDIR, "data")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src", "gnostr")
if os.path.join(ROOT, "src") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "src"))

# Avoid running gnostr/__init__ (needs a compiled GResource absent outside
# an installed build); register bare namespace packages so the relative
# imports inside the views resolve (test_dm_composer_gtk_real.py pattern).
import types  # noqa: E402

_gnostr_pkg = types.ModuleType("gnostr")
_gnostr_pkg.__path__ = [SRC]
sys.modules["gnostr"] = _gnostr_pkg
_ui_pkg = types.ModuleType("gnostr.ui")
_ui_pkg.__path__ = [os.path.join(SRC, "ui")]
sys.modules["gnostr.ui"] = _ui_pkg

from gnostr.database import Database  # noqa: E402
from gnostr.nostr_utils import hex_to_npub  # noqa: E402
from gnostr.ui.muted_list_view import MutedListView  # noqa: E402
from gnostr.ui.profile_view import ProfileView  # noqa: E402

MINE = "aa" * 32
PEER_A = "bb" * 32
PEER_B = "cc" * 32


def _pump(iterations=200):
    ctx = GLib.MainContext.default()
    for _ in range(iterations):
        if not ctx.pending():
            break
        while ctx.pending():
            ctx.iteration(False)


class StubClient:
    """Faithful mute seam against the real Database (publish is a counter —
    the wire path is pinned by tests/test_mute_ux.py tier-1)."""

    def __init__(self, db):
        self.db = db
        self.my_pubkey = MINE
        self.publishes = 0
        self.signals = []

    def connect(self, name, handler):
        self.signals.append(name)

    def fetch_profile(self, pk):
        pass

    def publish_mute_list(self):
        self.publishes += 1
        return True

    def mute_publish_truncated(self):
        return False

    def mute_user(self, pubkey, source="profile"):
        if not pubkey or pubkey == self.my_pubkey:
            return False
        state = self.db.get_mute_state()
        if pubkey in state["p"]:
            return False
        state["p"].add(pubkey)
        self.db.set_mute_state(state)
        self.db.set_mute_meta_entry(pubkey, source=source)
        return self.publish_mute_list()

    def unmute_user(self, pubkey):
        state = self.db.get_mute_state()
        if pubkey not in state["p"]:
            return False
        state["p"].discard(pubkey)
        self.db.set_mute_state(state)
        return self.publish_mute_list()

    def unmute_all(self):
        state = self.db.get_mute_state()
        if not state["p"]:
            return False
        self.db.set_mute_state({"p": set(), "word": set(), "t": set(), "e": set()})
        return self.publish_mute_list()

    def __getattr__(self, name):
        return lambda *a, **k: None


class StubMainWindow(Adw.ApplicationWindow):
    """A real Gtk.Window: MutedListView presents its Adw.AlertDialog with
    main_window as the parent, so the stub must BE a window."""

    pub_key = MINE

    def __init__(self, db):
        super().__init__()
        self.db = db
        self.client = StubClient(db)
        self.content_nav = Adw.NavigationView()
        self.toast_overlay = Adw.ToastOverlay(child=self.content_nav)
        # Adw.ApplicationWindow rejects set_child directly (house trap):
        # content goes through an AdwToolbarView.
        toolbar = Adw.ToolbarView()
        toolbar.set_content(self.toast_overlay)
        self.set_content(toolbar)
        self.toasts = []
        self.popped = []
        self.profiles = []

    def add_toast(self, toast):
        self.toasts.append(toast)

    def pop_past_dm_thread(self, pk):
        self.popped.append(pk)

    def show_profile(self, pk):
        self.profiles.append(pk)

    def refresh_profile(self, pk):
        pass


def _fail(msg):
    print("FAIL: " + msg)
    return 0


# Adw.AlertDialog.present() under a bare (application-less) window does not
# register in Gtk.Window.list_toplevels() in the xvfb harness — capture the
# dialog instance at construction instead (muted_list_view looks the class
# up on the Adw module at call time, so this patch is seen by the view).
_dialogs = []
_RealAlertDialog = Adw.AlertDialog


class _SpyDialog(Adw.AlertDialog):
    def __init__(self, **kw):
        super().__init__(**kw)
        _dialogs.append(self)


Adw.AlertDialog = _SpyDialog


def _click(button):
    # House-real: activate() on an unrealized button is a silent no-op;
    # emit() drives the connected handler and proves the wiring.
    button.emit("clicked")


def test_pill(win):
    view = ProfileView(win, PEER_A)
    if view.btn_mute.get_label() != "Mute":
        return _fail(
            "fresh profile pill label %r, expected 'Mute'" % view.btn_mute.get_label()
        )

    _click(view.btn_mute)
    if PEER_A not in win.db.get_mute_state()["p"]:
        return _fail("pill click did not write the mute list")
    if view.btn_mute.get_label() != "Unmute":
        return _fail(
            "pill label after mute %r, expected 'Unmute'"
            % view.btn_mute.get_label()
        )
    if len(win.toasts) != 1:
        return _fail("expected exactly one toast per mute, got %d" % len(win.toasts))
    toast = win.toasts[0]
    if not toast.get_title().startswith("Muted"):
        return _fail("toast title %r, expected 'Muted …'" % toast.get_title())
    if toast.get_button_label() != "Undo":
        return _fail("toast button %r, expected 'Undo'" % toast.get_button_label())
    if win.popped != [PEER_A]:
        return _fail("open DM thread pop %r, expected [PEER_A]" % win.popped)

    # Undo restores the exact pre-mute snapshot (§9 vector 4, widget path).
    toast.emit("button-clicked")
    if PEER_A in win.db.get_mute_state()["p"]:
        return _fail("Undo did not restore the pre-mute snapshot")
    if view.btn_mute.get_label() != "Mute":
        return _fail(
            "pill label after Undo %r, expected 'Mute'" % view.btn_mute.get_label()
        )

    # Re-mute, then the pill doubles as Unmute (no confirm dialog anywhere).
    _click(view.btn_mute)
    _click(view.btn_mute)
    if PEER_A in win.db.get_mute_state()["p"]:
        return _fail("second pill click (Unmute) did not unmute")
    if win.toasts[-1].get_title() != "Unmuted " + (hex_to_npub(PEER_A) or ""):
        return _fail(
            "unmute toast %r, expected 'Unmuted <npub>' (no profile seeded)"
            % win.toasts[-1].get_title()
        )
    return 3


def test_manager(win):
    view = MutedListView(win)
    if "mute-list-updated" not in win.client.signals:
        return _fail("manager did not subscribe to mute-list-updated")
    view.reload()
    if not view.empty_label.get_visible():
        return _fail("empty state not shown for an empty mute list")
    if view.btn_unmute_all.get_visible():
        return _fail("Unmute-all visible on an empty list")

    # Mute two: one with meta (date + source), one without (date unknown).
    win.client.mute_user(PEER_A)
    win.client.db.set_mute_state(
        {"p": {PEER_A, PEER_B}, "word": set(), "t": set(), "e": set()}
    )
    view.reload()
    if view.empty_label.get_visible():
        return _fail("empty state still visible with two mutes")
    if not view.btn_unmute_all.get_visible():
        return _fail("Unmute-all hidden with a non-empty list")
    rows = []
    row = view.list_box.get_first_child()
    while row is not None:
        if isinstance(row, Adw.ActionRow) and hasattr(row, "pubkey"):
            rows.append(row)
        row = row.get_next_sibling()
    if len(rows) != 2:
        return _fail("manager rows %d, expected 2" % len(rows))
    titles = {r.get_title() for r in rows}
    if titles != {hex_to_npub(PEER_A), hex_to_npub(PEER_B)}:
        return _fail("row titles %r, expected npub fallbacks" % titles)
    subs = {r.get_title(): r.get_subtitle() for r in rows}
    if "date unknown" not in subs[hex_to_npub(PEER_B)]:
        return _fail(
            "meta-less row subtitle %r, expected 'date unknown'"
            % subs[hex_to_npub(PEER_B)]
        )
    if "Muted" not in subs[hex_to_npub(PEER_A)]:
        return _fail(
            "meta row subtitle %r, expected a 'Muted <date>' stamp"
            % subs[hex_to_npub(PEER_A)]
        )

    # Row tap opens the profile (§2.3).
    view._on_row_activated(view.list_box, rows[0])
    if win.profiles != [rows[0].pubkey]:
        return _fail("row activation did not open that profile")

    # Per-row Unmute removes the entry (reload is idle-scheduled -> pump).
    # AdwActionRow nests suffixes in private boxes — walk descendants.
    btn = None

    def _find_button(w):
        nonlocal btn
        child = w.get_first_child()
        while child is not None and btn is None:
            if isinstance(child, Gtk.Button):
                btn = child
                return
            _find_button(child)
            child = child.get_next_sibling()

    _find_button(rows[0])
    if btn is None:
        return _fail("row carries no Unmute button")
    _click(btn)
    _pump()
    if PEER_A in win.db.get_mute_state()["p"]:
        return _fail("row Unmute did not remove the mute")

    # Unmute-all sits behind an Adw.AlertDialog; the destructive response
    # empties the list, the cancel response does not.
    _click(view.btn_unmute_all)
    if not _dialogs:
        return _fail("Unmute-all fired without the confirm dialog")
    _dialogs[-1].emit("response", "cancel")
    if PEER_B not in win.db.get_mute_state()["p"]:
        return _fail("cancel response emptied the mute list")
    _click(view.btn_unmute_all)
    if len(_dialogs) < 2:
        return _fail("second Unmute-all fired without the confirm dialog")
    _dialogs[-1].emit("response", "unmute_all")
    _pump()
    if win.db.get_mute_state()["p"]:
        return _fail("unmute_all response did not clear the list")
    return 5


def main():
    db = Database()
    if not db.db_path.startswith(_TMPDIR):
        print("FATAL: db escaped the tmpdir: %s" % db.db_path)
        return 1
    win = StubMainWindow(db)
    win.present()  # map the window: Adw.AlertDialog.present(parent) needs a
    _pump()  # realized parent to register the dialog as a toplevel

    checks = 0
    n = test_pill(win)
    checks += n
    m = test_manager(win)
    checks += m
    if not n or not m:
        return 1

    print(
        "PASS: mute-ux-v1 real-GTK smoke — pill states + Undo toast + manager "
        "rows + empty state + confirm dialog all behaved (%d checks)" % checks
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
