"""Real-GTK EMPTYFEED harness (t_7d656db9, tier 2).

Two layers on REAL widgets:
  A) Swap-slot mechanics — the actual ui.feed_view.FeedView: show_discovery
     hides the real scrolled feed and parents the view into the real box;
     end_feed detaches and restores; a detached view re-attaches (MainWindow
     caches the instance across flips).
  B) The manual matrix through the real MainWindow load path (methods are
     ast-extracted — importing main.py would drag the GResource chain):
       1. new account (0 follows)  -> switch_feed('following') shows the
          real FindPeopleView in the feed area (scrolled hidden)
       2. follow one person + contacts-updated hook -> normal feed view
       3. unfollow-all + hook      -> discovery again
       4. switch to 'global'       -> discovery detaches (feed state, not
          a modal); re-enter 'following' -> discovery again

Screenshots of every matrix state are captured with ImageMagick `import
-window root` into $EMPTYFEED_SHOTS (default: a fresh tmp dir) — these are
the PR evidence images. Two environment facts make this the right tool:
the harness forces GSK_RENDERER=cairo (software rendering straight to the
X window — with the default GL renderer under xvfb the X server never
sees the pixels and every grab is a stale frame), and PyGObject does not
expose gtk_widget_snapshot()/take_texture()/push_bounds() on this GTK, so
the widget-snapshot recipe is not available. `import` missing -> skip 77.

Runs standalone (NOT under the pytest suite: conftest mocks gi).
Skips cleanly with exit code 77 (meson "skip") when real GTK4/Adw, a
display, or the screenshot tool is unavailable.

Usage:  xvfb-run -a python3 tests/test_emptyfeed_gtk_real.py
"""

import ast
import functools
import os
import shutil
import subprocess
import sys
import tempfile
import types

_TMPDIR = tempfile.mkdtemp(prefix="gnostr-gtk-test-")
os.environ["XDG_DATA_HOME"] = os.path.join(_TMPDIR, "data")
# MUST be set before GTK initializes its renderer (see module docstring).
os.environ.setdefault("GSK_RENDERER", "cairo")
_SHOTS = os.environ.get("EMPTYFEED_SHOTS") or os.path.join(_TMPDIR, "shots")
os.makedirs(_SHOTS, exist_ok=True)

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Gdk, Adw, GLib, Gtk
except Exception as e:  # no PyGObject / GTK4 / Adw on this interpreter
    print("SKIP: real GTK4/Adw unavailable (%s)" % e)
    sys.exit(77)

if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    print("SKIP: no display (run under xvfb-run)")
    sys.exit(77)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src", "gnostr")
if os.path.join(ROOT, "src") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "src"))
MAIN_PATH = os.path.join(ROOT, "src", "gnostr", "main.py")

OWNER = "c" * 64
FOLLOWEE = "d" * 64


def _stub_pkg(name, path):
    mod = types.ModuleType(name)
    mod.__path__ = [path]
    sys.modules[name] = mod


def _load_root_modules():
    """Load the real package tree the matrix touches (find_people drags the
    renderer chain; host python carries gi + Gst + ecdsa for it)."""
    _stub_pkg("gnostr", SRC)
    _stub_pkg("gnostr.ui", os.path.join(SRC, "ui"))
    _stub_pkg("gnostr.service", os.path.join(SRC, "service"))
    import gnostr.database as database_mod
    import gnostr.ui.find_people as find_people_mod
    import gnostr.ui.feed_view as feed_view_mod
    from gnostr.service.feed_model import follow_set_is_empty

    return database_mod, find_people_mod, feed_view_mod, follow_set_is_empty


def _class_method(path, class_name, method_name, extra_ns=None):
    """ast-extract the real <class>.<method> from source (importing main.py
    would run the app). ns[__package__] lets the method's relative imports
    resolve at call time against the loaded real modules."""
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    ns = {"__package__": "gnostr"}
    if extra_ns:
        ns.update(extra_ns)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), path, "exec"), ns)
    return ns[method_name]


class StubClient:
    """Enough client for the load path + FindPeopleView construction.
    __getattr__ answers unknown method calls with no-ops (house stub rule);
    list-returning reads are pinned explicitly so iterables stay real."""

    def __init__(self, db):
        self.db = db
        self.handlers = {}
        self.subs = []
        self.zaps = []
        self._hid = 0

    def connect(self, signal, cb):
        self._hid += 1
        self.handlers[self._hid] = cb
        return self._hid

    def disconnect(self, hid):
        self.handlers.pop(hid, None)

    def subscribe(self, *args, **kwargs):
        self.subs.append(args)

    def subscribe_zaps(self, lst):
        self.zaps.append(list(lst))

    def get_applied_packs(self):
        return []

    def share_card_relays(self):
        return []

    def fetch_interest_packs(self):
        return None

    def __getattr__(self, name):
        return lambda *a, **k: None


class StubMainWindow:
    def __init__(self, db, client):
        self.pub_key = OWNER
        self.db = db
        self.client = client
        self.event_widgets = {}
        self.active_feed_type = "following"
        self.feed_view = None


FAILURES = []
_CHECKS = {"n": 0}


def check(cond, msg):
    _CHECKS["n"] += 1
    if cond:
        print("  ok  -", msg)
    else:
        print("  FAIL-", msg)
        FAILURES.append(msg)


def shot(tag):
    """Capture the screen (the harness window is the only thing on the
    xvfb display). GSK_RENDERER=cairo (set at import time) makes GTK4
    render through cairo straight into the X window, so `import` sees
    live pixels — with the GL renderer every grab was a stale frame."""
    path = os.path.join(_SHOTS, "%s.png" % tag)
    subprocess.run(["import", "-window", "root", path], check=True)
    ok = os.path.exists(path) and os.path.getsize(path) > 1000
    check(ok, "screenshot %s" % path)
    return path


_FEED_FOR_SHOT = {}


def _make_plain_discovery():
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    box.append(Gtk.Label(label="Find your people"))
    return box


def main():
    database_mod, find_people_mod, feed_view_mod, follow_set_is_empty = (
        _load_root_modules()
    )
    if not os.environ.get("DISPLAY"):
        print("SKIP: no display")
        sys.exit(77)
    if shutil.which("import") is None:
        print("SKIP: ImageMagick `import` (screenshot tool) unavailable")
        sys.exit(77)

    # Real Database on a tmp dir — GLib caches XDG dirs on first call, so
    # patch the function BEFORE constructing (skill contract: never write a
    # fixture row into the developer's real db).
    GLib.get_user_data_dir = lambda: os.path.join(_TMPDIR, "data")
    db = database_mod.Database()
    if not str(db.db_path).startswith(_TMPDIR):
        print("ABORT: Database is NOT on the tmp dir (%s)" % db.db_path)
        sys.exit(1)

    feed = feed_view_mod.FeedView(StubMainWindow(db, StubClient(db)))

    app = Adw.Application(application_id="test.emptyfeed.gtkreal")
    state = {}

    def on_activate(a):
        win = Gtk.ApplicationWindow(application=a)
        # Librem 5 logical size (720 px panel at scale 2): the evidence
        # shots are phone-shaped and show the whole FindPeopleView stack
        # (share card + add-a-friend + packs), not just the QR section.
        # Needs a >=768-tall xvfb screen (run: xvfb-run -s "-screen 0
        # 1024x768x24") or the window clamps to the display.
        win.set_default_size(360, 720)
        nav = Adw.NavigationView()
        nav.add(feed)
        win.set_child(nav)
        win.present()
        state["win"] = win
        _FEED_FOR_SHOT["feed"] = feed

    app.connect("activate", on_activate)

    def swap_slot_checks():
        # ---- A) swap-slot mechanics (plain stand-in view) ----
        scrolled = feed._scrolled
        check(feed.discovery_active() is False, "A1 starts with no discovery swap")
        check(scrolled.get_visible() is True, "A2 scrolled feed visible at rest")

        view = _make_plain_discovery()
        feed.show_discovery(view)
        check(feed.discovery_active() is True, "A3 discovery_active after swap")
        check(scrolled.get_visible() is False, "A4 scrolled feed hidden in swap")
        check(view.get_parent() is feed.box, "A5 discovery view parented into box")
        check(view.get_vexpand() is True, "A6 discovery view expands")

        feed.show_discovery(view)
        n = 0
        child = feed.box.get_first_child()
        while child is not None:
            if child is view:
                n += 1
            child = child.get_next_sibling()
        check(n == 1, "A7 re-show does not duplicate the view in the box")

        feed.end_feed()
        check(feed.discovery_active() is False, "A8 end_feed detaches discovery")
        check(view.get_parent() is None, "A9 detached view unparented")
        check(scrolled.get_visible() is True, "A10 end_feed restores scrolled feed")

        feed.show_discovery(view)
        check(view.get_parent() is feed.box, "A11 cached view re-attaches")
        feed.end_feed()

    def build_mw():
        mw = StubMainWindow(db, StubClient(db))
        ns = {"follow_set_is_empty": follow_set_is_empty}
        mw.switch_feed = functools.partial(
            _class_method(MAIN_PATH, "MainWindow", "switch_feed", ns), mw
        )
        mw._show_following_discovery = functools.partial(
            _class_method(MAIN_PATH, "MainWindow", "_show_following_discovery", ns),
            mw,
        )
        mw._reconcile_emptyfeed_state = functools.partial(
            _class_method(MAIN_PATH, "MainWindow", "_reconcile_emptyfeed_state", ns),
            mw,
        )
        mw.feed_view = feed
        return mw

    mw = None

    # Each step runs its action + checks, then the SHOT fires 600 ms later so
    # GTK has painted the new state (widget-tree layout completes over the
    # frame clock; capturing inline snapshots a pre-allocation frame).
    STEPS = []
    _idx = {"i": 0}

    def _s1_new_account():
        mw.switch_feed("following")
        check(feed.discovery_active() is True, "B1 zero follows shows discovery")
        check(
            isinstance(feed._discovery_view, find_people_mod.FindPeopleView),
            "B2 swapped view IS the real FindPeopleView instance",
        )
        check(feed._scrolled.get_visible() is False, "B3 scrolled feed hidden")
        if os.environ.get("GNOSTR_EF_DUMP"):

            def _dump(w, d=0):
                alloc = w.get_allocated_width(), w.get_allocated_height()
                print(
                    "  TREE %s%s vis=%s mapped=%s alloc=%s"
                    % (
                        "  " * d,
                        type(w).__name__,
                        w.get_visible(),
                        w.get_mapped(),
                        alloc,
                    )
                )
                child = w.get_first_child()
                while child is not None:
                    _dump(child, d + 1)
                    child = child.get_next_sibling()

            _dump(feed)

    def _s2_one_follow():
        db.save_contacts(OWNER, [FOLLOWEE])
        mw._reconcile_emptyfeed_state()
        check(feed.discovery_active() is False, "B4 one follow restores normal feed")
        check(feed._scrolled.get_visible() is True, "B5 scrolled feed visible again")
        check(feed._scrolled.get_parent() is feed.box, "B6 scrolled area intact")
        # second churn while non-empty: inert (no re-subscribe, no loop)
        n_subs = len(mw.client.subs)
        mw._reconcile_emptyfeed_state()
        check(len(mw.client.subs) == n_subs, "B7 matching state = inert churn")

    def _s3_unfollow_all():
        db.save_contacts(OWNER, [])
        mw._reconcile_emptyfeed_state()
        check(feed.discovery_active() is True, "B8 unfollow-all shows discovery")
        check(
            feed._discovery_view is mw._emptyfeed_discovery,
            "B9 the cached FindPeopleView instance is reused (no re-REQ churn)",
        )

    def _s4_navigate_away():
        mw.switch_feed("global")
        check(feed.discovery_active() is False, "B10 global switch detaches swap")
        check(feed._scrolled.get_visible() is True, "B11 global feed area restored")

    def _s5_reentry():
        mw.switch_feed("following")
        check(feed.discovery_active() is True, "B12 re-entry shows discovery")
        # a further identical churn must not switch again (no loop)
        before = len(mw.client.subs)
        mw._reconcile_emptyfeed_state()
        check(len(mw.client.subs) == before, "B13 matching empty state = no re-switch")

    STEPS = [
        ("01_new_account_discovery", _s1_new_account),
        ("02_one_follow_normal_feed", _s2_one_follow),
        ("03_unfollow_all_discovery", _s3_unfollow_all),
        ("04_navigated_away_global", _s4_navigate_away),
        ("05_reentry_discovery", _s5_reentry),
    ]

    def step_action(*_):
        nonlocal mw
        if mw is None:
            mw = build_mw()
        if _idx["i"] >= len(STEPS):
            app.quit()
            return False
        tag, body = STEPS[_idx["i"]]
        try:
            body()
        except Exception as e:  # a broken step must FAIL, never hang app.run
            check(False, "step %s raised %r" % (tag, e))

        def _capture():
            try:
                shot(tag)
            except Exception as e:
                check(False, "shot %s raised %r" % (tag, e))
            _idx["i"] += 1
            GLib.timeout_add(200, step_action)
            return False

        # 600 ms so GTK paints the new state before the snapshot
        GLib.timeout_add(600, _capture)
        return False

    def poll(*_):
        if "win" in state:
            swap_slot_checks()
            GLib.timeout_add(400, step_action)
            return False
        return True

    # Hard watchdog: the matrix needs seconds; if anything wedges, exit 1
    # loudly instead of hanging the meson/CI target forever.
    def _watchdog(*_):
        check(False, "WATCHDOG: matrix did not finish in 90 s")
        app.quit()
        return False

    GLib.timeout_add_seconds(90, _watchdog)
    GLib.timeout_add(100, poll)
    app.run(None)

    print("shots dir: %s" % _SHOTS)
    print("\n%d checks, %d failures" % (_CHECKS["n"], len(FAILURES)))
    sys.exit(1 if FAILURES else 0)


if __name__ == "__main__":
    main()
