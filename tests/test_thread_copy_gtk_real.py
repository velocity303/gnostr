"""Real-GTK thread long-press copy harness (fix/thread-copy-longpress).

Builds a REAL ThreadView with one hero post whose content is longer than
the hero cap (so the rendered hero text is truncated), under xvfb. The
views look up Gtk.GestureLongPress on the Gtk module at call time, so the
harness installs a subclass spy on the module and captures every gesture
the PostWidgets create — then asserts the HERO widget carries exactly one
long-press gesture (pre-fix it carried NONE: the gesture lived inside the
`if not is_hero` guard and the thread hero silently had no copy path).

The gesture is then driven the house-real way: emit the real `pressed`
signal on the real gesture (same signal a completed touch sequence
emits), which runs the real connected handler -> _copy_post -> real
Gdk.Clipboard.set_content. The harness reads the REAL clipboard back and
asserts it holds the FULL post text — not the truncated hero display —
and that a "Copied post" toast was raised on the window.

Runs standalone (NOT under the pytest suite: conftest mocks gi). Skips
cleanly with exit code 77 (meson "skip") when real GTK4/Adw or a display
is unavailable.

Usage:  xvfb-run -a /usr/bin/python3 tests/test_thread_copy_gtk_real.py
"""

import os
import sys
import types

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(REPO_ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

try:
    import gi
except ImportError:
    print("SKIP: no gi bindings")
    sys.exit(77)
try:
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, GLib, Gtk
except (ValueError, ImportError):
    print("SKIP: no real GTK4/Adw")
    sys.exit(77)
from gi.repository import Gdk

if Gdk.Display.get_default() is None:
    print("SKIP: no display (run under xvfb-run)")
    sys.exit(77)
if not Adw._version:
    print("SKIP: libadwaita did not initialize")
    sys.exit(77)

# --- stub the gnostr package so the real view modules load ----------------
# Same pattern as test_mute_ux_gtk_real.py: bare namespace modules with
# __path__ so `gnostr.ui.thread_view` imports without running the heavy
# gnostr/__init__.
_pkg = types.ModuleType("gnostr")
_pkg.__path__ = [os.path.join(SRC, "gnostr")]
sys.modules["gnostr"] = _pkg
_ui = types.ModuleType("gnostr.ui")
_ui.__path__ = [os.path.join(SRC, "gnostr", "ui")]
sys.modules["gnostr.ui"] = _ui
_util = types.ModuleType("gnostr.util")
_util.__path__ = [os.path.join(SRC, "gnostr", "util")]
sys.modules["gnostr.util"] = _util

from gnostr.ui.thread_view import ThreadView, _HERO_CAP  # noqa: E402

checks = []
failures = []


def check(name, cond):
    checks.append(name)
    if not cond:
        failures.append(name)
        print(f"FAIL: {name}")


# --- gesture spy -----------------------------------------------------------
# post_widget constructs `Gtk.GestureLongPress()` — a module-level attribute
# lookup at call time — so swapping the class on the Gtk module captures
# every instance (same trick as the mute-ux AlertDialog spy).
class SpyLongPress(Gtk.GestureLongPress):
    instances = []

    def __init__(self, **kw):
        super().__init__(**kw)
        SpyLongPress.instances.append(self)


Gtk.GestureLongPress = SpyLongPress

# --- stub main window ------------------------------------------------------


class StubDb:
    def get_profile(self, pk):
        return None

    def get_event_by_id(self, event_id):
        return None

    def get_replies(self, event_id):
        return []

    def zap_totals_for_events(self, ids):
        return {}

    def user_reaction(self, event_id, pk):
        return None


class StubClient:
    metrics = {}

    def connect(self, name, handler):
        return 0

    def fetch_profile(self, pk):
        pass

    def trust_shield_decide(self, pk, event=None):
        return "show"

    def request_once(self, *args, **kwargs):
        pass


class StubMainWindow:
    def __init__(self):
        self.db = StubDb()
        self.client = StubClient()
        self.pub_key = None
        self.event_widgets = {}
        self.toasts = []

    def add_toast(self, toast):
        self.toasts.append(toast.get_title())

    def show_profile(self, pk):
        pass


def _pump(iterations=25):
    ctx = GLib.MainContext.default()
    for _ in range(iterations):
        while ctx.pending():
            ctx.iteration(False)


def _read_clipboard_sync(clipboard, timeout_ms=3000):
    """Real read-back of the clipboard (pattern: test_clipboard_gtk_real.py)."""
    out = []
    loop = GLib.MainLoop()

    def done(source_object, result, user_data):
        try:
            out.append(clipboard.read_text_finish(result))
        except Exception:
            out.append(None)
        loop.quit()

    clipboard.read_text_async(None, done, None)
    GLib.timeout_add(timeout_ms, loop.quit)
    loop.run()
    return out[0] if out else None


# --- build a real ThreadView with one long hero post -----------------------

# Longer than _HERO_CAP so the hero renders a truncated cut; the copy must
# still yield the FULL text (feed contract).
FULL_CONTENT = "thread-copy-proof " + " ".join(f"w{i}" for i in range(300))
assert len(FULL_CONTENT) > _HERO_CAP, "fixture must exceed the hero truncation cap"

win = StubMainWindow()
view = ThreadView(
    win,
    event_id="ab" * 32,
    pubkey="cd" * 32,
    content=FULL_CONTENT,
    tags=[],
)

window = Gtk.Window()
window.set_child(view)
window.present()
_pump()

hero = view.hero_widget
check("thread view built a hero PostWidget", hero is not None)

# The hero must be rendering the TRUNCATED display text (proves the copy
# path is exercised against a truncated widget, i.e. the real bug shape).
check(
    "hero display text is truncated",
    hero.content != FULL_CONTENT and len(hero.content) < len(FULL_CONTENT),
)

hero_gestures = [g for g in SpyLongPress.instances if g.get_widget() is hero]
check(
    "hero carries exactly one long-press gesture "
    f"(found {len(hero_gestures)}; pre-fix the hero had NONE)",
    len(hero_gestures) == 1,
)

if len(hero_gestures) == 1:
    # Drive the real gesture the way a completed touch sequence does: emit
    # its own `pressed` signal (gesture, x, y). The connected handler is the
    # real lambda -> _copy_post -> real clipboard.
    hero_gestures[0].emit("pressed", 10.0, 10.0)
    _pump()

    display = Gdk.Display.get_default()
    clipboard = display.get_clipboard()
    text = _read_clipboard_sync(clipboard)
    check(
        "clipboard holds the FULL post text after long-press "
        f"(got {len(text) if text else 0} chars, want {len(FULL_CONTENT)})",
        text == FULL_CONTENT,
    )
    check(
        "a 'Copied post' toast was raised on the window",
        "Copied post" in win.toasts,
    )

window.destroy()

print(f"\n{len(checks) - len(failures)}/{len(checks)} checks passed")
if failures:
    print("FAILURES: " + "; ".join(failures))
    sys.exit(1)
print("OK: thread hero long-press copies the full post to the real clipboard")
sys.exit(0)
