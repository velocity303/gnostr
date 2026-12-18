"""GNOSTR-REP tier-2 real-GTK harness (Miku proposal P3, reader card).

Renders the REAL production path against real GTK widgets: real signed
feedback events (nostr_utils.sign_event) -> real verifier + parser
(reputation.parse_feedback_event) -> real Database rows -> the real
ProfileView._render_reputation / _open_reputation_dialog methods bound to a
lightweight self with real Gtk widgets. The tier-1 ast tests
(tests/test_reputation.py) pin the same logic against fakes; this file is
the only place the chip + attribution dialog are exercised against real
GTK, and it captures the PR screenshots when GNOSTR_REP_SHOTS=<dir> is set
(uses ImageMagick `import`; silently skipped when absent).

Runs standalone (NOT under the pytest suite: conftest mocks gi).
Skips cleanly with exit code 77 (meson "skip") when real GTK4/Adw or a
display is unavailable.

Usage:  GNOSTR_REP_SHOTS=/tmp/shots xvfb-run -a /usr/bin/python3 \
            tests/test_reputation_gtk_real.py
"""

import os
import subprocess
import sys
import tempfile
import time

# Isolated user-data dir BEFORE any GLib use (house pitfall: GLib caches
# XDG dirs on first call — GLib.get_user_data_dir is patched directly
# below and the db path is hard-asserted under the tmpdir).
_TMPDIR = tempfile.mkdtemp(prefix="gnostr-rep-test-")
os.environ["XDG_DATA_HOME"] = os.path.join(_TMPDIR, "data")

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, GLib, Gtk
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
# imports inside the views resolve (test_mute_ux_gtk_real.py pattern).
import types  # noqa: E402

_gnostr_pkg = types.ModuleType("gnostr")
_gnostr_pkg.__path__ = [SRC]
sys.modules["gnostr"] = _gnostr_pkg
_ui_pkg = types.ModuleType("gnostr.ui")
_ui_pkg.__path__ = [os.path.join(SRC, "ui")]
sys.modules["gnostr.ui"] = _ui_pkg

from gnostr import reputation  # noqa: E402
from gnostr.database import Database  # noqa: E402
from gnostr.nostr_utils import hex_to_npub, sign_event  # noqa: E402
from gnostr.ui.profile_view import ProfileView  # noqa: E402

try:
    import ecdsa as _ecdsa  # noqa: E402
except Exception as e:
    print("SKIP: ecdsa unavailable for real vectors (%s)" % e)
    sys.exit(77)

SUBJECT = "12" * 32
SERVICE_SK = "ab" * 32
RATER_SK = "cd" * 32


def _pk(sk):
    return (
        _ecdsa.SigningKey.from_string(bytes.fromhex(sk), curve=_ecdsa.SECP256k1)
        .get_verifying_key()
        .pubkey.point.x()
        .__format__("064x")
    )


SERVICE_PK = _pk(SERVICE_SK)
RATER_PK = _pk(RATER_SK)


def _signed(sk, kind, tags, content="", created_at=1763000000):
    ev = {
        "pubkey": _pk(sk),
        "kind": kind,
        "created_at": created_at,
        "tags": tags,
        "content": content,
    }
    return sign_event(ev, sk)


def _pump(iterations=200):
    ctx = GLib.MainContext.default()
    for _ in range(iterations):
        if not ctx.pending():
            break
        while ctx.pending():
            ctx.iteration(False)


def _shot(name):
    """Optional PR-screenshot capture (ImageMagick `import` under xvfb).

    Let the frame clock actually paint before capturing: under xvfb without
    DRI3 the first frame (and a freshly-presented Adw.AlertDialog) can lag
    the widget-tree state by hundreds of ms — an immediate capture showed
    the pre-chip window and missed the open dialog.
    """
    out = os.environ.get("GNOSTR_REP_SHOTS")
    if not out:
        return
    ctx = GLib.MainContext.default()
    deadline = time.monotonic() + 0.8
    while time.monotonic() < deadline:
        while ctx.pending():
            ctx.iteration(False)
        time.sleep(0.05)
    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, name)
    try:
        subprocess.run(["import", "-window", "root", path], check=True, timeout=30)
        print("SHOT: %s" % path)
    except Exception as e:
        print("SHOT-SKIP: %s (%s)" % (name, e))


class StubClient:
    """Reputation seam only; trust_shield_decide is programmable so the
    harness can prove the ladder composition on real widgets."""

    def __init__(self, db, collapse=()):
        self.db = db
        self.collapse = set(collapse)
        self._sigs = 0

    def connect(self, name, handler):
        self._sigs += 1
        return self._sigs

    def disconnect(self, handler_id):
        pass

    def trust_shield_decide(self, author_pk, event=None):
        return "collapse" if author_pk in self.collapse else "normal"

    def __getattr__(self, name):
        return lambda *a, **k: None


class StubMainWindow(Adw.ApplicationWindow):
    """A real Gtk.Window: _open_reputation_dialog presents its
    Adw.AlertDialog with main_window as parent."""

    def __init__(self, db, collapse=()):
        super().__init__(title="gnostr — profile (rep harness)")
        self.db = db
        self.client = StubClient(db, collapse)
        self.set_default_size(460, 300)


class RepView:
    """Lightweight self carrying real Gtk widgets; the three methods under
    test are the REAL ProfileView methods (plain functions under Py3)."""

    _render_reputation = ProfileView._render_reputation
    _open_reputation_dialog = ProfileView._open_reputation_dialog
    _reputation_source_name = ProfileView._reputation_source_name

    def __init__(self, main_window, rep_box):
        self.pubkey = SUBJECT
        self.rep_box = rep_box
        self.main_window = main_window


CHECKS = []


def check(name, cond):
    CHECKS.append((name, bool(cond)))
    print(("PASS: " if cond else "FAIL: ") + name)


def main():
    db = Database()
    assert db.db_path.startswith(_TMPDIR), "fixture rows must not touch real db"

    # Real signed fixtures through the real verifier + parser.
    snap = reputation.parse_feedback_event(
        _signed(
            SERVICE_SK,
            38384,
            [["d", SUBJECT], ["total_reviews", "9"], ["total_rating", "4.7"]],
        )
    )
    endorse = reputation.parse_feedback_event(
        _signed(
            RATER_SK,
            38386,
            [["d", SUBJECT], ["rating", "5"], ["t", "traded"]],
            "smooth trade, fast escrow",
            created_at=1763000100,
        )
    )
    check("fixtures parse + verify", snap and endorse)
    db.save_reputation_event(snap)
    db.save_reputation_event(endorse)
    check("db round-trip", len(db.get_reputation_events(SUBJECT)) == 2)

    # --- window: profile-header excerpt (name + badge row + rep row) ------
    win = StubMainWindow(db)
    toolbar = Adw.ToolbarView()
    header = Adw.HeaderBar(
        title_widget=Gtk.Label(label=hex_to_npub(SUBJECT)[:16] + "…")
    )
    toolbar.add_top_bar(header)
    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=18)
    name = Gtk.Label(label="Satoshi Nakamoto", css_classes=["title-2"])
    badge_row = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER)
    for txt in ("🦅 OG", "⚡ Zapper"):
        badge_row.append(Gtk.Button(label=txt, css_classes=["flat"]))
    rep_box = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER)
    outer.append(name)
    outer.append(badge_row)
    outer.append(rep_box)
    toolbar.set_content(outer)
    win.set_content(toolbar)
    win.present()
    _pump()

    view = RepView(win, rep_box)
    view._render_reputation()
    _pump()
    chip = rep_box.get_first_child()
    check(
        "chip renders weighted aggregate on real Gtk",
        chip is not None and chip.get_label() == "★ 4.7 · 10 ratings",
    )
    _shot("reputation-chip.png")

    # --- attribution dialog via a real clicked emission --------------------
    dialogs = []
    real_dialog = Adw.AlertDialog

    class SpyDialog(Adw.AlertDialog):
        def __init__(self, **kw):
            super().__init__(**kw)
            dialogs.append(self)

    Adw.AlertDialog = SpyDialog
    chip.emit("clicked")
    _pump()
    Adw.AlertDialog = real_dialog
    check("clicked emission opens attribution dialog", len(dialogs) == 1)
    if dialogs:
        body = dialogs[0].get_body()
        check(
            "dialog attributes both sources",
            "9 ratings" in body and "traded" in body and "★5" in body,
        )
        _shot("reputation-attribution.png")
        dialogs[0].close()
        _pump()

    # --- trust_shield composition on real widgets --------------------------
    # Source collapsed by the ladder contributes nothing.
    win2 = StubMainWindow(db, collapse={SERVICE_PK})
    rep_box2 = Gtk.Box(spacing=8)
    win2.set_content(rep_box2)
    win2.present()
    _pump()
    v2 = RepView(win2, rep_box2)
    v2._render_reputation()
    chip2 = rep_box2.get_first_child()
    check(
        "collapsed source drops from chip",
        chip2 is not None and chip2.get_label() == "★ 5.0 · 1 rating",
    )
    # Every source collapsed -> no chip at all.
    win3 = StubMainWindow(db, collapse={SERVICE_PK, RATER_PK})
    rep_box3 = Gtk.Box(spacing=8)
    win3.set_content(rep_box3)
    win3.present()
    _pump()
    RepView(win3, rep_box3)._render_reputation()
    check("all sources collapsed -> no chip", rep_box3.get_first_child() is None)

    win.destroy()
    win2.destroy()
    win3.destroy()

    failed = [n for n, ok in CHECKS if not ok]
    print("%d/%d checks passed" % (len(CHECKS) - len(failed), len(CHECKS)))
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        import traceback

        traceback.print_exc()
        sys.exit(1)
