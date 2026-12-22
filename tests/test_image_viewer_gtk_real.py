#!/usr/bin/env python3
"""IMGZOOM Tier-2: real-GTK ImageViewStage harness + viewer-state frames.

Run: xvfb-run -a -s "-screen 0 540x1170x24" /usr/bin/python3 tests/test_image_viewer_gtk_real.py
Self-skips (exit 77) without real gi. Writes viewer-state PNGs to
$IMGZOOM_SHOTS (default: <repo>/imgzoom-frames/) for the PR evidence.
The explicit screen size matters: xvfb's default 640x480 clamps the phone-
sized window and clips the frames.

The stage lazy-imports gnostr.renderer for ImageLoader; the host python has
no ecdsa, so a stub gnostr.renderer module (same stub-package trick as the
other gtk_real harnesses — __path__ must point at the PACKAGE dir) serves
synthetic solid-colour textures instead.

Gestures are driven the house-real way (PR #124 pattern): spy-subclass the
gesture classes BEFORE constructing the stage, then emit the real signals
(scale-changed / drag-update / drag-end / pressed / released) so the real
connected handlers run.
"""

import importlib.util
import os
import shutil
import subprocess
import sys
import types

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    gi.require_version("GdkPixbuf", "2.0")
    gi.require_version("GdkX11", "4.0")
    from gi.repository import Gdk, GdkPixbuf, GdkX11, GLib, Gtk
except Exception:
    sys.exit(77)

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.normpath(os.path.join(HERE, "..", "src"))
SHOTS = os.environ.get(
    "IMGZOOM_SHOTS", os.path.normpath(os.path.join(HERE, "..", "imgzoom-frames"))
)
os.makedirs(SHOTS, exist_ok=True)

FAILS = []


def check(name, cond):
    print(("PASS" if cond else "FAIL") + " " + name)
    if not cond:
        FAILS.append(name)


# --- stub gnostr package + renderer (ImageLoader stand-in) -----------------

_pkg = types.ModuleType("gnostr")
_pkg.__path__ = [os.path.join(SRC, "gnostr")]
sys.modules["gnostr"] = _pkg
_ui = types.ModuleType("gnostr.ui")
_ui.__path__ = [os.path.join(SRC, "gnostr", "ui")]
sys.modules["gnostr.ui"] = _ui


def _make_texture(color):
    pix = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 400, 300)
    pix.fill(color)
    return Gdk.Texture.new_for_pixbuf(pix)


TEXTURES = {
    # GdkPixbuf.Pixbuf.fill() takes a uint32 in RGBA layout (0xRRGGBBAA).
    "a.jpg": _make_texture(0x3366CCFF),  # blue
    "b.jpg": _make_texture(0x33CC66FF),  # green
}


class StubImageLoader:
    @staticmethod
    def load_full_image(url, callback, author_pk=None):
        tex = TEXTURES.get(url)
        GLib.idle_add(lambda: (callback(tex), False)[1])


_renderer = types.ModuleType("gnostr.renderer")
_renderer.ImageLoader = StubImageLoader
sys.modules["gnostr.renderer"] = _renderer

_spec = importlib.util.spec_from_file_location(
    "gnostr.ui.image_stage", os.path.join(SRC, "gnostr", "ui", "image_stage.py")
)
image_stage = importlib.util.module_from_spec(_spec)
sys.modules["gnostr.ui.image_stage"] = image_stage
_spec.loader.exec_module(image_stage)


# --- gesture spies (attach proof + signal driving) -------------------------


class SpyZoom(Gtk.GestureZoom):
    instances = []

    def __init__(self):
        super().__init__()
        SpyZoom.instances.append(self)


class SpyDrag(Gtk.GestureDrag):
    instances = []

    def __init__(self):
        super().__init__()
        SpyDrag.instances.append(self)


class SpyClick(Gtk.GestureClick):
    instances = []

    def __init__(self):
        super().__init__()
        SpyClick.instances.append(self)


class SpyKey(Gtk.EventControllerKey):
    instances = []

    def __init__(self):
        super().__init__()
        SpyKey.instances.append(self)


Gtk.GestureZoom = SpyZoom
Gtk.GestureDrag = SpyDrag
Gtk.GestureClick = SpyClick
Gtk.EventControllerKey = SpyKey


_HAS_IMPORT = shutil.which("import") is not None


def shot(widget, name):
    """Capture the window's real X pixels to a PNG (ImageMagick `import`).

    GskRenderNode->texture is not introspectable on the host python, so the
    frame evidence is captured from the X server instead — the most faithful
    path (actual rendered pixels). Skips the frame checks where `import` is
    absent (e.g. inside the flatpak); logic checks still run there.
    """
    if not _HAS_IMPORT:
        print(f"SKIP frame {name} (no ImageMagick import)")
        return
    path = os.path.join(SHOTS, name)
    ok = False
    try:
        xid = widget.get_root().get_surface().get_xid()
        r = subprocess.run(
            ["import", "-window", "0x%x" % xid, path],
            capture_output=True,
            timeout=10,
        )
        ok = r.returncode == 0
    except Exception as e:
        print(f"shot failed: {e}")
    check(
        f"frame {name}",
        bool(ok) and os.path.exists(path) and os.path.getsize(path) > 300,
    )


def px(path, x, y):
    """Pixel color at (x,y) of a captured frame, e.g. 'srgb(51,102,204)'."""
    r = subprocess.run(
        ["magick", path, "-format", "%%[pixel:p{%d,%d}]" % (x, y), "info:"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    return r.stdout.strip()


def frame_px(name, x, y):
    path = os.path.join(SHOTS, name)
    if not os.path.exists(path):
        return None  # frame capture skipped (no ImageMagick import)
    return px(path, x, y)


# Same backdrop rule the real app installs (main.py CSS block), so the
# frames show the dark overlay instead of the bare window background.
_css = Gtk.CssProvider()
_css.load_from_string(
    ".image-stage-backdrop { background-color: rgba(0, 0, 0, 0.96); }"
)
Gtk.StyleContext.add_provider_for_display(
    Gdk.Display.get_default(),
    _css,
    Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
)

stage = image_stage.ImageViewStage()
win = Gtk.Window()
# GTK4 PyGObject has NO Gtk.main()/Gtk.main_quit() (removed with the GTK3
# main loop) — the harness pumps a GLib.MainLoop, same as the other
# *_gtk_real harnesses.
LOOP = GLib.MainLoop()
overlay = Gtk.Overlay()
base = Gtk.Box()
base.set_size_request(540, 1170)
overlay.set_child(base)
overlay.add_overlay(stage)
win.set_child(overlay)
win.set_default_size(540, 1170)
win.present()


def s_open():
    ok = stage.enter(["a.jpg", "b.jpg"], 0)
    check("enter opens stage", ok and stage.is_open())
    check("multi-image indicator visible", stage.pos_label.get_visible())
    check("indicator starts 1/2", stage.pos_label.get_text() == "1/2")
    check("gesture attached to image area", SpyZoom.instances[-1].get_widget() is stage.area)
    check("drag on image area", SpyDrag.instances[-1].get_widget() is stage.area)
    check("click on image area", SpyClick.instances[-1].get_widget() is stage.area)


def s_fit_shot():
    check("texture loaded", stage._texture is not None)
    check("fit scale", stage._scale == 1.0)
    shot(stage, "01_fit.png")
    check(
        "01 center pixel is image blue",
        frame_px("01_fit.png", 270, 585) == "srgb(51,102,204)",
    )


def s_zoom():
    # GTK >= 4.20 removed the origin params from scale-changed (single param).
    SpyZoom.instances[-1].emit("scale-changed", 2.0)
    check("pinch zooms to 2x", abs(stage._scale - 2.0) < 1e-6)
    # The zoomed texture must NOT inflate the phone window (_ZoomArea
    # measures zero; a Fixed+Picture pair grew the area to 1620x1568).
    check(
        "window not inflated by zoom",
        win.get_width() <= 540 and win.get_height() <= 1170,
    )


def s_pan():
    SpyDrag.instances[-1].emit("drag-begin", 270, 585)
    SpyDrag.instances[-1].emit("drag-update", -60, -40)
    check("pan applied while zoomed", stage._pan_x != 0.0 or stage._pan_y != 0.0)
    shot(stage, "02_zoom_pan.png")
    check(
        "02 center pixel is image blue (zoomed crop)",
        frame_px("02_zoom_pan.png", 270, 585) == "srgb(51,102,204)",
    )


def s_zoomed_tap_no_close():
    c = SpyClick.instances[-1]
    c.emit("pressed", 1, 270, 585)
    c.emit("released", 1, 270, 585)
    check("tap while zoomed does NOT close", stage.is_open())


def s_reenter_resets():
    stage.enter(["a.jpg", "b.jpg"], 0)
    check("re-enter resets zoom", stage._scale == 1.0 and stage._pan_x == 0.0)


def s_swipe_next():
    d = SpyDrag.instances[-1]
    d.emit("drag-begin", 400, 500)
    d.emit("drag-end", -120, 0)
    check("swipe pages to image 2", stage._index == 1)
    check("indicator shows 2/2", stage.pos_label.get_text() == "2/2")
    # The stub loader delivers via idle_add — shoot AFTER the texture swap
    # lands, or the frame still shows the previous image.
    def _dump_and_shot():
        print(
            "geom03: scale", stage._scale,
            "pan", round(stage._pan_x, 1), round(stage._pan_y, 1),
            "area", stage.area.get_width(), stage.area.get_height(),
            "win", win.get_width(), "x", win.get_height(),
            "tex",
            stage._texture.get_intrinsic_width() if stage._texture else None,
        )
        # Settled-state size assertions: the synchronous check in s_zoom
        # runs before GTK processes the queued resize — this one runs
        # after the frame clock laid out. A size-propagating viewport
        # shows up here (a Fixed+Picture grew the area to 1620x1568).
        check(
            "window stays phone-size (settled)",
            win.get_width() <= 540 and win.get_height() <= 1170,
        )
        check(
            "zoom area not overflowed (settled)",
            stage.area.get_width() <= 540 and stage.area.get_height() <= 1170,
        )
        shot(stage, "03_multi_2of2.png")
        check(
            "03 center pixel is image 2 green",
            frame_px("03_multi_2of2.png", 270, 585) == "srgb(51,204,102)",
        )
        return False

    GLib.timeout_add(350, _dump_and_shot)
    return 400  # extra step-gap so the next step cannot race the shot


def s_swipe_prev():
    d = SpyDrag.instances[-1]
    d.emit("drag-begin", 100, 500)
    d.emit("drag-end", 120, 0)
    check("swipe back to image 1", stage._index == 0)


def s_tap_closes():
    c = SpyClick.instances[-1]
    c.emit("pressed", 1, 270, 100)
    c.emit("released", 1, 270, 100)
    check("tap while fit closes", not stage.is_open())


def s_single_image_no_indicator():
    stage.enter(["a.jpg"], 0)
    check("single image: indicator hidden", not stage.pos_label.get_visible())


def s_esc_closes():
    SpyKey.instances[-1].emit("key-pressed", Gdk.KEY_Escape, 0, 0)
    check("Esc closes", not stage.is_open())


def s_close_button():
    stage.enter(["a.jpg", "b.jpg"], 0)
    stage.exit_button.emit("clicked")
    check("close button closes", not stage.is_open())
    win.destroy()
    LOOP.quit()
    return False


STEPS = [
    s_open,
    s_fit_shot,
    s_zoom,
    s_pan,
    s_zoomed_tap_no_close,
    s_reenter_resets,
    s_swipe_next,
    s_swipe_prev,
    s_tap_closes,
    s_single_image_no_indicator,
    s_esc_closes,
    s_close_button,
]


def _run_steps():
    def step(i):
        if i >= len(STEPS):
            return False
        extra = STEPS[i]() or 0
        GLib.timeout_add(250 + extra, lambda: step(i + 1))
        return False

    GLib.timeout_add(400, lambda: step(0))
    return False


GLib.timeout_add(50, _run_steps)
GLib.timeout_add(15000, lambda: (LOOP.quit(), True)[1])  # watchdog
LOOP.run()

print("FRAMES:", sorted(os.listdir(SHOTS)))
if FAILS:
    print("HARNESS FAIL:", FAILS)
    sys.exit(1)
print("HARNESS PASS")
