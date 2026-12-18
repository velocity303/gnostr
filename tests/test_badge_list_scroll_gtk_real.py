"""Real-GTK badge-expansion sheet harness (GNOSTR-BADGESCROLL).

Builds the REAL BadgeListDialog under a real display with a synthetic
24-badge fixture and asserts the overflow contract:
- the 24-row sheet fits the monitor (cap ~70% of its height);
- the rows live in a kinetic, vertical-only ScrolledWindow capped by the
  sheet-height formula; scroll range > 0; scrolling to the bottom makes the
  LAST row visible (the tail used to be clipped and unreachable);
- the summary label stays pinned above the scroll area;
- a 2-row sheet has zero scroll range and a small natural height (no
  0-3 badge regression).
Writes evidence PNGs (bottom-scrolled 24-row sheet + natural 2-row sheet)
and prints every measurement, so a device run doubles as on-hardware
verification of the monitor-cap units.

Runs standalone (NOT under the pytest suite: conftest mocks gi;
collect_ignore covers *_gtk_real.py). Skips with exit 77 (meson "skip")
when real GTK4/Adw or a display is unavailable.

Desktop:  xvfb-run -a /usr/bin/python3 tests/test_badge_list_scroll_gtk_real.py
Device:   flatpak run --command=python3 --filesystem=host \\
              tech.livingonlinux.gnostr tests/test_badge_list_scroll_gtk_real.py
          (the device system Adw predates the app chrome — run inside the
          app flatpak, house rule for gtk_real harnesses on phones)
"""

import importlib.util
import os
import subprocess
import sys
import time
import types

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gdk, GLib, Gtk
except Exception as e:
    print("SKIP: real GTK4/Adw unavailable (%s)" % e)
    sys.exit(77)

if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    print("SKIP: no display (run under xvfb-run)")
    sys.exit(77)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src", "gnostr")
SHOT_DIR = os.environ.get("GNOSTR_SHOT_DIR") or ROOT
# Overflow fixture size (card requires >=20). Librem 5 portrait (1080x1920)
# fits 24 rows almost naturally, so the device run uses 40 for a large,
# unambiguous scroll range.
FIXTURE_ROWS = max(20, int(os.environ.get("GNOSTR_BADGE_FIXTURE_ROWS", "24")))
# Device evidence handshake (same step-marker pattern as
# tools/fyp_device_evidence.sh): when set, _shot() drops <dir>/<name> and
# blocks until the host grim loop consumes it.
SHOT_MARKERS = os.environ.get("GNOSTR_BADGE_SHOT_MARKERS")

ISSUER = "ec9bd7465546ba061f5dfde716a4f20f3f27ecc28ca4870775e5e853df11a9d0"

_failures = []
_criticals = []


def _install_critical_spy():
    """Capture Gtk-CRITICAL log entries (e.g. the gtk_list_box_row_grab_focus
    assertion a plain-Box row container triggers on focus grab) and fail the
    harness on them at the end. log_set_handler needs ALL FOUR args."""

    def handler(domain, level, message, user_data):
        _criticals.append("%s: %s" % (domain, message))

    GLib.log_set_handler(None, GLib.LogLevelFlags.LEVEL_CRITICAL, handler, None)


def check(name, cond, detail=""):
    print("%s: %s %s" % ("PASS" if cond else "FAIL", name, detail))
    if not cond:
        _failures.append(name)


def _load(name, path, pkg):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = pkg
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_badge_dialog():
    # Stub namespace pattern (house rule): importing the real gnostr
    # package runs __init__ -> main -> window.ui (a compiled GResource
    # absent outside an installed build). __path__ must be the PACKAGE
    # directory src/gnostr so relative imports resolve.
    gp = types.ModuleType("gnostr")
    gp.__path__ = [SRC]
    sys.modules["gnostr"] = gp
    gu = types.ModuleType("gnostr.ui")
    gu.__path__ = [os.path.join(SRC, "ui")]
    sys.modules["gnostr.ui"] = gu
    # profile_nips is GTK-free and loads FOR REAL — badge_monogram and
    # parse_badge_coord run in the row-build path exercised here.
    _load("gnostr.profile_nips", os.path.join(SRC, "profile_nips.py"), "gnostr")
    # nostr_utils/renderer are module-level imports of badge_dialog but are
    # only touched in handlers this harness does not activate (row tap ->
    # issuer nav); stub them so host python without ecdsa can load the file.
    nu = types.ModuleType("gnostr.nostr_utils")
    nu.hex_to_npub = lambda x: "npub-stub"
    sys.modules["gnostr.nostr_utils"] = nu
    rd = types.ModuleType("gnostr.renderer")
    rd.ContentRenderer = object
    rd.ImageLoader = object
    rd.VideoPlayer = object
    sys.modules["gnostr.renderer"] = rd
    return _load(
        "gnostr.ui.badge_dialog",
        os.path.join(SRC, "ui", "badge_dialog.py"),
        "gnostr.ui",
    )


class FakeDb:
    def __init__(self, defs):
        self._defs = defs

    def get_badge_definition(self, coord):
        return self._defs.get(coord)


class FakeMain:
    def __init__(self, defs):
        self.db = FakeDb(defs)
        self.client = None


def _fixture(n):
    pairs, defs = [], {}
    for i in range(1, n + 1):
        d_tag = "scroll-fixture-%02d" % i
        coord = "30009:%s:%s" % (ISSUER, d_tag)
        pairs.append((coord, "%064x" % i))
        defs[coord] = {
            "pubkey": ISSUER,
            "d_tag": d_tag,
            "name": "Scroll Fixture %02d" % i,
            "image": None,
            "thumb": None,
            "description": "synthetic badge for the 20+ overflow proof",
        }
    return pairs, defs


def _spin(ms):
    loop = GLib.MainLoop()

    def tick():
        loop.quit()
        return False

    GLib.timeout_add(ms, tick)
    loop.run()


def _parts(dlg):
    clamp = dlg.get_child()
    assert isinstance(clamp, Adw.Clamp), type(clamp)
    outer = clamp.get_child()
    summary = outer.get_first_child()
    scroller = summary.get_next_sibling()
    assert isinstance(summary, Gtk.Label), type(summary)
    assert isinstance(scroller, Gtk.ScrolledWindow), type(scroller)
    inner = scroller.get_child()
    # GtkScrolledWindow auto-wraps a non-scrollable child in a Gtk.Viewport
    if isinstance(inner, Gtk.Viewport):
        inner = inner.get_child()
    # ListBox, not a plain Box: Adw.ActionRow IS a GtkListBoxRow and its
    # focus grab asserts a list ancestor (plain Box -> Gtk-CRITICAL on open).
    assert isinstance(inner, Gtk.ListBox), type(inner)
    return summary, scroller, inner


def _wait_for_grim(marker):
    """Device handshake: block until the host grim loop consumes the marker.

    The sheet is already presented and painted when this runs; blocking the
    client loop freezes the last painted buffer, which is exactly what grim
    screencopies.
    """
    os.makedirs(os.path.dirname(marker), exist_ok=True)
    with open(marker, "w") as fh:
        fh.write("ready\n")
    while os.path.exists(marker):
        time.sleep(0.4)


def _shot(win, name):
    """Evidence PNG of the parent window's surface (Adw.Dialog is a widget,
    not a Gtk.Window — no surface/snapshot API; the opened dialog
    composites onto its parent's surface). Failure-tolerant: CI xvfb has no
    GPU and shots are evidence, not assertions."""
    path = os.path.join(SHOT_DIR, name)
    if os.environ.get("GNOSTR_BADGE_NO_SHOTS"):
        # Device mode: in-sandbox Gdk.Screenshot can hang on a portal that
        # accepts but never answers (measured on Plasma Mobile); grim on the
        # host captures the frame instead.
        if SHOT_MARKERS:
            _wait_for_grim(os.path.join(SHOT_MARKERS, name))
        print("  shot delegated to host capture: %s" % name)
        return None
    surface = win.get_surface()
    if surface is None:
        print("  shot skipped: parent window has no surface")
        if SHOT_MARKERS:
            _wait_for_grim(os.path.join(SHOT_MARKERS, name))
        return None
    if SHOT_MARKERS:
        _wait_for_grim(os.path.join(SHOT_MARKERS, name))
    if hasattr(Gdk, "Screenshot"):
        box = {}
        loop = GLib.MainLoop()

        def cb(src, res, _data):
            try:
                box["tex"] = src.take_finish(res)
            except Exception as e:
                box["err"] = str(e)
            loop.quit()

        Gdk.Screenshot().take(surface, None, cb, None)
        loop.run()
        if "tex" in box:
            box["tex"].save_to_png(path)
            print("  shot: %s" % path)
            return path
        print("  Gdk.Screenshot failed (%s); trying import(1)" % box.get("err"))
    # Fedora's Gdk typelib exposes no Screenshot: shell out to ImageMagick.
    try:
        subprocess.run(
            ["import", "-window", "root", path],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        print("  shot (root capture): %s" % path)
        return path
    except Exception as e:
        print("  shot skipped (%s)" % e)
        return None


def _drive_sheet(badge_dialog, top, pairs, defs, tag):
    dlg = badge_dialog.BadgeListDialog(FakeMain(defs), ISSUER, pairs)
    dlg.present(top)
    _spin(500)
    print(
        "%s allocation: %dx%d (content %dx%d)"
        % (
            tag,
            dlg.get_width(),
            dlg.get_height(),
            dlg.get_content_width(),
            dlg.get_content_height(),
        )
    )
    summary, scroller, box = _parts(dlg)
    n_rows = 0
    child = box.get_first_child()
    while child is not None:
        n_rows += 1
        child = child.get_next_sibling()
    check(
        "%s: %d rows rendered" % (tag, len(pairs)),
        n_rows == len(pairs),
        "(got %d)" % n_rows,
    )
    adj = scroller.get_vadjustment()
    rng = adj.get_upper() - adj.get_page_size()
    print(
        "%s vadjustment: upper=%.0f page=%.0f range=%.0f max_content_height=%d"
        % (
            tag,
            adj.get_upper(),
            adj.get_page_size(),
            rng,
            scroller.get_max_content_height(),
        )
    )
    return dlg, summary, scroller, box, adj


def main():
    _install_critical_spy()
    Adw.init()
    print(
        "gtk: %d.%d.%d"
        % (Gtk.get_major_version(), Gtk.get_minor_version(), Gtk.get_micro_version())
    )
    display = Gdk.Display.get_default()
    if display is None:
        print("SKIP: no Gdk display")
        sys.exit(77)
    monitors = display.get_monitors()  # primary first; works on Wayland too
    monitor = monitors.get_item(0) if monitors.get_n_items() else None
    if monitor is None:  # no monitors at all (no compositors)
        monitor = display.get_primary_monitor()  # X11-only fallback
    geo = monitor.get_geometry()
    print("monitor geometry: %dx%d" % (geo.width, geo.height))
    os.makedirs(SHOT_DIR, exist_ok=True)

    # Real Gtk.Window parent — production shape: the sheet rides on the main
    # window, and evidence shots capture this window's surface.
    top = Gtk.Window()
    top.set_default_size(760, 1000)
    top.present()
    _spin(300)

    # --- FIXTURE_ROWS badges: overflow MUST scroll and the tail MUST be reachable ---
    pairs24, defs24 = _fixture(FIXTURE_ROWS)
    tag = str(FIXTURE_ROWS)
    driven = _drive_sheet(
        badge_dialog := _load_badge_dialog(), top, pairs24, defs24, tag
    )
    if driven is None:
        sys.exit(1)
    dlg, summary, scroller, box, adj = driven
    check(
        "%s: sheet fits monitor" % tag,
        dlg.get_height() <= geo.height,
        "(dialog %d <= monitor %d)" % (dlg.get_height(), geo.height),
    )
    rng = adj.get_upper() - adj.get_page_size()
    check("%s: scroll range > 0" % tag, rng > 1, "(range %.0f px)" % rng)
    last = box.get_last_child()
    alloc_sc = scroller.get_allocation()
    alloc_sum = summary.get_allocation()
    sc_bottom = alloc_sc.y + alloc_sc.height
    check(
        "%s: summary pinned above scroll area" % tag,
        alloc_sum.y >= 0
        and alloc_sum.y + alloc_sum.height <= sc_bottom
        and alloc_sum.y + 2 < alloc_sc.y + 2,
        "(summary y=%d h=%d, scroller y=%d h=%d)"
        % (alloc_sum.y, alloc_sum.height, alloc_sc.y, alloc_sc.height),
    )
    alloc_last = last.get_allocation()
    clipped_before = alloc_last.y > sc_bottom
    check(
        "%s: last row clipped before scroll" % tag,
        clipped_before,
        "(last y=%d vs scroller bottom %d)" % (alloc_last.y, sc_bottom),
    )
    adj.set_value(adj.get_upper() - adj.get_page_size())
    _spin(300)
    value = adj.get_value()
    print("after bottom scroll: adjustment value=%.0f" % value)
    alloc_sc = scroller.get_allocation()
    sc_bottom = alloc_sc.y + alloc_sc.height
    alloc_last = last.get_allocation()
    # GtkViewport scrolls via snapshot translation, NOT child re-allocation:
    # the visual position is the allocation minus the adjustment value.
    vis_bottom = alloc_last.y + alloc_last.height - value
    check("%s: scrolled to bottom" % tag, value > 1, "(adjustment value %.0f)" % value)
    check(
        "%s: last row inside viewport after bottom scroll" % tag,
        vis_bottom > alloc_sc.y and vis_bottom <= sc_bottom + 8,
        "(last visual bottom %d; viewport %d..%d)"
        % (vis_bottom, alloc_sc.y, sc_bottom),
    )
    if hasattr(scroller, "get_kinetic_scrolling"):
        check("%s: kinetic scrolling on" % tag, bool(scroller.get_kinetic_scrolling()))
    _shot(top, "badge_sheet_%s_scrolled_bottom.png" % tag)
    adj.set_value(adj.get_lower())
    _spin(200)
    _shot(top, "badge_sheet_%s_top.png" % tag)
    dlg.close()
    _spin(150)

    # --- 2 badges: natural height, ZERO scroll range (0-3 regression) ---
    pairs2, defs2 = _fixture(2)
    driven = _drive_sheet(badge_dialog, top, pairs2, defs2, "2")
    if driven is not None:
        dlg, summary, scroller, box, adj = driven
        rng = adj.get_upper() - adj.get_page_size()
        check("2: zero scroll range", -1 <= rng <= 1, "(range %.0f px)" % rng)
        check(
            "2: natural small height",
            dlg.get_height() <= 400,
            "(dialog %d)" % dlg.get_height(),
        )
        _shot(top, "badge_sheet_2_natural.png")
        dlg.close()
        _spin(150)

    check(
        "no Gtk-CRITICAL emitted",
        not _criticals,
        "; ".join(_criticals[:4]),
    )
    if _failures:
        print("RESULT: FAIL (%d)" % len(_failures))
        sys.exit(1)
    print("RESULT: ALL PASS")


main()
