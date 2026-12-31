"""Real-GTK sidebar scroll harness (GNOSTR-SIDEBAR-SCROLL, tier 2).

The nav row list (12 rows + signer row once Articles/Goals reveal) exceeds
the Librem 5's height (font scaling pushes it over the 720 px logical
panel), and without a scroll container the pinned bottom widgets — the
account button (add-account affordance) and the status footer — were
clipped off-screen and unreachable by touch.

This harness constructs the real Sidebar in real Gtk.ApplicationWindows
(Librem 5 logical width 360) with every row revealed and asserts on the
REAL widget tree:

- menu_list lives inside a Gtk.ScrolledWindow (GTK4 wraps the ListBox in a
  GtkViewport — GtkListBox lost GtkScrollable in GTK4; walked through)
- the header bar stays a direct child of the sidebar (pinned top)
- tall window: the list FITS — zero scroll range (no scrollbar chrome)
- short window (forces the overflow condition deterministically): the
  vadjustment is scrollable, the account button stays mapped with real
  height (pinned bottom, add-account reachable without scrolling), and
  EVERY visible row lands fully in view when scrolled to it

Runs standalone (NOT under the pytest suite: conftest mocks gi). Skips
cleanly with exit code 77 when real GTK4/Adw or a display is unavailable.

Usage:  xvfb-run -a -s "-screen 0 1024x768x24" python3 tests/test_sidebar_scroll_gtk_real.py
(the 720 px fit-case window needs a >=768-tall screen or it clamps to the display)
"""

import os
import sys
import types
import time
import importlib.util
import tempfile

_TMPDIR = tempfile.mkdtemp(prefix="gnostr-sidebar-scroll-test-")
os.environ["XDG_DATA_HOME"] = os.path.join(_TMPDIR, "data")

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Gtk, Adw, GLib  # noqa: F401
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


def _load(name, path, pkg):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = pkg
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_sidebar():
    gp = types.ModuleType("gnostr")
    gp.__path__ = [SRC]
    sys.modules["gnostr"] = gp
    up = types.ModuleType("gnostr.ui")
    up.__path__ = [os.path.join(SRC, "ui")]
    sys.modules["gnostr.ui"] = up
    _load("gnostr.vocab", os.path.join(SRC, "vocab.py"), "gnostr")
    return _load(
        "gnostr.ui.sidebar", os.path.join(SRC, "ui", "sidebar.py"), "gnostr.ui"
    )


def _bounds(widget, sw):
    """(y, height) of `widget` in `sw` coords (binding: (ok, Graphene.Rect))."""
    res = widget.compute_bounds(sw)
    rect = res[1] if isinstance(res, tuple) else res
    return rect.origin.y, rect.size.height


def _pump(ms=120):
    """Spin the default main context so layout passes run (house pattern:
    test_feed_gtk_real.py). Manual iteration, no nested Gtk.main()."""
    ctx = GLib.MainContext.default()
    deadline = time.monotonic() + ms / 1000.0
    while time.monotonic() < deadline:
        while ctx.pending():
            ctx.iteration(False)
        time.sleep(0.005)


def _scroll_of(sidebar):
    """The ScrolledWindow hosting menu_list (walking the GTK4 Viewport)."""
    parent = sidebar.menu_list.get_parent()
    return parent.get_parent() if isinstance(parent, Gtk.Viewport) else parent


def main():
    sbmod = _load_sidebar()

    app = Gtk.Application(application_id="tech.livingonlinux.gnostr.sbtest")
    app.register()
    app.hold()  # stay alive across window swaps

    def make_window(height):
        win = Gtk.ApplicationWindow(application=app)
        win.set_default_size(360, height)
        sidebar = sbmod.Sidebar(types.SimpleNamespace())
        win.set_child(sidebar)
        win.present()
        _pump(300)
        # Reveal every gated row (logged-in account with Articles + Goals).
        sidebar.set_articles_visible(True)
        sidebar.set_goals_visible(True)
        _pump(150)
        return win, sidebar

    # ---- Case A: tall window (Librem 5 logical 720 px, no font scaling) ----
    win_a, sidebar = make_window(720)

    # 1. The rows live inside a scrollable container. GTK4 GtkListBox is NOT
    #    GtkScrollable (GTK3 was), so ScrolledWindow auto-wraps it in a
    #    GtkViewport — transparent for styling/scrolling; walk through it.
    sw = _scroll_of(sidebar)
    assert isinstance(sw, Gtk.ScrolledWindow), (
        "menu_list must live in a Gtk.ScrolledWindow (viewport-wrapped ok), "
        "got %s" % type(sidebar.menu_list.get_parent())
    )

    # 2. Header stays pinned (direct child of the sidebar box).
    header = sidebar.get_first_child()
    assert isinstance(
        header, Adw.HeaderBar
    ), "header must remain a direct child of the Sidebar box, got %s" % type(header)

    # 3. Tall window (desktop): the list fits — zero scroll range, so no
    #    scrollbar chrome is shown (acceptance: no desktop regression).
    adj = sw.get_vadjustment()
    _pump(150)
    assert adj.get_upper() <= adj.get_page_size() + 1, (
        "at 720 px the natural list must FIT (upper=%.0f page=%.0f) — the "
        "no-chrome desktop case" % (adj.get_upper(), adj.get_page_size())
    )
    win_a.destroy()
    _pump(100)

    # ---- Case B: short window forces the on-device overflow condition ----
    # (On the phone the larger font scale overflows the 720 px panel; a
    # 400 px window reproduces the exact same overflow condition.)
    win_b, sidebar = make_window(400)
    sw = _scroll_of(sidebar)
    adj = sw.get_vadjustment()
    assert adj.get_upper() > adj.get_page_size() + 1, (
        "with all rows revealed and a short window the nav list must be "
        "scrollable (upper=%.0f page=%.0f)" % (adj.get_upper(), adj.get_page_size())
    )

    # 4. The add-account affordance is pinned and mapped (never clipped).
    assert sidebar.account_button.get_mapped(), "account button not mapped"
    assert sidebar.account_button.get_height() > 0, "account button has no height"
    assert sidebar.status_row.get_mapped(), "status footer not mapped"

    # 5. Scroll to the bottom: the LAST visible row lands fully in view.
    last_row = sidebar.rows["wallet"]
    adj.set_value(adj.get_upper() - adj.get_page_size())
    _pump(150)
    y, h = _bounds(last_row, sw)
    assert y >= -1 and y + h <= sw.get_height() + 1, (
        "last row not fully visible after scrolling to bottom: y=%.0f h=%.0f "
        "viewport h=%.0f" % (y, h, sw.get_height())
    )

    # 6. Scroll back to the top: the first row lands fully in view.
    first_row = sidebar.rows["following"]
    adj.set_value(0.0)
    _pump(150)
    y, h = _bounds(first_row, sw)
    assert (
        y >= -1 and y + h <= sw.get_height() + 1
    ), "first row not fully visible after scrolling to top: y=%.0f h=%.0f" % (y, h)

    # 7. Every visible row is reachable: for each, scroll it into view and
    #    assert it lands fully inside the viewport.
    for key, row in sidebar.rows.items():
        if not row.get_visible():
            continue
        ry, rh = _bounds(row, sw)
        target = adj.get_value() + ry
        adj.set_value(max(0.0, min(target, adj.get_upper() - adj.get_page_size())))
        _pump(60)
        by, bh = _bounds(row, sw)
        assert (
            by >= -1 and by + bh <= sw.get_height() + 1
        ), "row %r not reachable by scroll: y=%.0f h=%.0f viewport h=%.0f" % (
            key,
            by,
            bh,
            sw.get_height(),
        )

    print("SIDEBAR_SCROLL_GTK_REAL_PASS")
    win_b.destroy()
    app.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
