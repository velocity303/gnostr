"""Real-GTK EMPTYFEED-PULL harness (t_cc5753e9, tier 2).

End-to-end timing proof on REAL widgets + a REAL (empty) Database that a
feed page which opens rendering zero posts fires the manual-refresh pull
path EXACTLY ONCE per open:

  open A (empty DB):
    A1 open arms the one-shot timer (posts_box holds only the sentinel)
    A2 after EMPTY_PULL_DELAY_MS the pull fired once (check_connections
       ticked), the arm is consumed, and the sentinel shows "Loading…"
    A3 another full delay later the still-empty result has NOT re-fired
       (no relay hammering)
    A4 the blank-after-pull watchdog restores the sentinel (no fake
       "Loading…" left on screen forever)
  open B (badge > 0, viewport empty — the exact reported bug):
    B1 open empty, then a live event buffers: pill shows "1 new post"
       while the viewport stays blank
    B2 the auto-pull fires anyway (badge does not suppress it) and the
       pull's switch_feed re-reads the DB — the event RENDERS and the
       pill clears

MainWindow.switch_feed / on_empty_feed_autopull are ast-extracted from
main.py (importing it would run the app); FeedView + Database are real.
No screenshots needed (timing assertions, not visual evidence), so no
ImageMagick dependency. Skips cleanly with exit 77 without GTK/display.

Usage:  xvfb-run -s "-screen 0 1024x768x24" -a python3 tests/test_emptyfeed_autopull_gtk_real.py
"""

import ast
import functools
import os
import sys
import tempfile
import time
import types

_TMPDIR = tempfile.mkdtemp(prefix="gnostr-gtk-test-")
os.environ["XDG_DATA_HOME"] = os.path.join(_TMPDIR, "data")
os.environ.setdefault("GSK_RENDERER", "cairo")

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, GLib, Gtk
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
EV_ID = "e" * 64


def _stub_pkg(name, path):
    mod = types.ModuleType(name)
    mod.__path__ = [path]
    sys.modules[name] = mod


def _load_root_modules():
    _stub_pkg("gnostr", SRC)
    _stub_pkg("gnostr.ui", os.path.join(SRC, "ui"))
    _stub_pkg("gnostr.service", os.path.join(SRC, "service"))
    import gnostr.database as database_mod
    import gnostr.ui.feed_view as feed_view_mod
    from gnostr.service.feed_model import follow_set_is_empty

    return database_mod, feed_view_mod, follow_set_is_empty


def _class_method(path, class_name, method_name, extra_ns=None):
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
    """Records the pull path's relay-facing calls; unknown methods no-op."""

    def __init__(self, db):
        self.db = db
        self.checks = 0
        self.subs = []

    def check_connections(self):
        self.checks += 1

    def subscribe(self, *args, **kwargs):
        self.subs.append(args)

    def subscribe_zaps(self, lst):
        self.subs.append(("zaps",))

    def __getattr__(self, name):
        return lambda *a, **k: None


class StubMainWindow:
    def __init__(self, db, client):
        self.pub_key = OWNER
        self.db = db
        self.client = client
        self.event_widgets = {}
        self.active_feed_type = "global"
        self.feed_view = None

    def make_post_widget(self, eid, event=None, profiles=None):
        # Harness stand-in for the real PostWidget factory: a plain label
        # registered in event_widgets is enough for _sync_window's box
        # rebuild — this harness tests the autopull wiring, not card
        # rendering internals.
        w = Gtk.Label(label="post %s" % eid[:8])
        w.event_id = eid
        self.event_widgets[eid] = w
        return w


FAILURES = []
_CHECKS = {"n": 0}


def check(cond, msg):
    _CHECKS["n"] += 1
    if cond:
        print("  ok  -", msg)
    else:
        print("  FAIL-", msg)
        FAILURES.append(msg)


def _rendered_count(feed):
    n = 0
    child = feed.posts_box.get_first_child()
    while child is not None:
        if child is not feed._sentinel:
            n += 1
        child = child.get_next_sibling()
    return n


def main():
    database_mod, feed_view_mod, follow_set_is_empty = _load_root_modules()

    GLib.get_user_data_dir = lambda: os.path.join(_TMPDIR, "data")
    db = database_mod.Database()
    if not str(db.db_path).startswith(_TMPDIR):
        print("ABORT: Database is NOT on the tmp dir (%s)" % db.db_path)
        sys.exit(1)

    mw = StubMainWindow(db, StubClient(db))
    ns = {"follow_set_is_empty": follow_set_is_empty}
    mw.switch_feed = functools.partial(
        _class_method(MAIN_PATH, "MainWindow", "switch_feed", ns), mw
    )
    mw.on_empty_feed_autopull = functools.partial(
        _class_method(MAIN_PATH, "MainWindow", "on_empty_feed_autopull", ns), mw
    )
    feed = feed_view_mod.FeedView(mw)
    mw.feed_view = feed
    DELAY = feed.EMPTY_PULL_DELAY_MS
    RESTORE = feed.EMPTY_PULL_RESTORE_MS

    app = Adw.Application(application_id="test.emptyfeed.autopull.gtkreal")
    state = {}

    def on_activate(a):
        win = Gtk.ApplicationWindow(application=a)
        win.set_default_size(360, 720)
        nav = Adw.NavigationView()
        nav.add(feed)
        win.set_child(nav)
        win.present()
        state["win"] = win

    app.connect("activate", on_activate)

    def _ev():
        return {
            "id": EV_ID,
            "pubkey": FOLLOWEE,
            "created_at": int(time.time()),
            "kind": 1,
            "content": "autopull harness event",
            "tags": [],
            "sig": "00" * 64,  # DB does not verify; key presence required
        }

    def a1_open():
        mw.switch_feed("global")
        check(_rendered_count(feed) == 0, "A0 empty DB renders zero posts")
        check(
            feed._sentinel.get_visible() is True,
            "A0b empty landing shows the empty state (not a dead blank box)",
        )
        check(feed._autopull_armed is True, "A1 open arms the one-shot pull")
        check(feed._autopull_timer is not None, "A1b grace timer scheduled")

    def a2_pull_fired():
        check(mw.client.checks == 1, "A2 pull fired exactly once")
        check(feed._autopull_timer is None, "A2b arm consumed, no re-arm")
        check(
            feed._sentinel.get_label() == "Loading…",
            "A2c sentinel shows the loading state",
        )
        check(
            feed._sentinel.get_visible() is True,
            "A2d blank page reads as loading, not dead",
        )

    def a3_no_retrigger():
        check(mw.client.checks == 1, "A3 still-empty result did NOT re-fire")
        check(feed._autopull_timer is None, "A3b no new autopull timer")

    def a4_watchdog():
        check(
            feed._sentinel.get_label() == "You're all caught up",
            "A4 watchdog restored the sentinel label",
        )
        check(
            feed._sentinel.get_visible() is True,
            "A4b empty feed lands on the empty state after the watchdog "
            "(GNOSTR-FEEDFIX: never a dead blank viewport)",
        )

    def b1_badge_empty_viewport():
        mw.switch_feed("global")  # DB still empty -> blank landing
        check(_rendered_count(feed) == 0, "B1 blank landing re-armed")
        db.save_events([_ev()])
        feed.feed_model.new_ids.append(EV_ID)
        feed.buffered_new([EV_ID])
        check(
            feed._pill.get_visible() is True
            and "1 new post" in feed._pill.get_label(),
            "B1c badge shows '1 new post' while viewport is empty",
        )
        check(_rendered_count(feed) == 0, "B1d viewport still blank")

    def b2_badge_pull_populates():
        check(
            mw.client.checks == 2,
            "B2 badge>0 did NOT suppress the auto-pull",
        )
        check(_rendered_count(feed) > 0, "B2b the buffered event RENDERED from DB")
        check(feed._pill.get_visible() is False, "B2c pill cleared after render")
        app.quit()
        return False

    # Hard watchdog: the matrix needs ~DELAY*2 + RESTORE seconds; if
    # anything wedges, exit 1 loudly instead of hanging CI forever.
    def _watchdog(*_):
        check(False, "WATCHDOG: matrix did not finish in 90 s")
        app.quit()
        return False

    GLib.timeout_add_seconds(90, _watchdog)

    def poll(*_):
        if "win" not in state:
            return True
        GLib.timeout_add(300, lambda: (a1_open(), False)[1])
        GLib.timeout_add(300 + DELAY + 600, lambda: (a2_pull_fired(), False)[1])
        GLib.timeout_add(300 + 2 * (DELAY + 600), lambda: (a3_no_retrigger(), False)[1])
        GLib.timeout_add(300 + DELAY + 600 + RESTORE + 600, lambda: (a4_watchdog(), False)[1])
        GLib.timeout_add(
            300 + DELAY + 600 + RESTORE + 800, lambda: (b1_badge_empty_viewport(), False)[1]
        )
        GLib.timeout_add(
            300 + DELAY + 600 + RESTORE + 800 + DELAY + 600,
            lambda: (b2_badge_pull_populates(), False)[1],
        )
        return False

    GLib.timeout_add(100, poll)
    app.run(None)
    print("\n%d checks, %d failures" % (_CHECKS["n"], len(FAILURES)))
    sys.exit(1 if FAILURES else 0)


if __name__ == "__main__":
    main()
