#!/usr/bin/env python3
"""VID-S2 Tier-2: real GTK + real GStreamer reparent-safety harness.

Runs INSIDE the org.gnome.Platform//51 flatpak (the app's shipping runtime:
GTK 4.24 / libadwaita 1.10) against a real videotestsrc -> gtk4paintablesink
pipeline. This is the strategy's core safety assertion set (§6 Tier-2):

  1. Pipeline stays PLAYING and query_position advances across the stage
     reparent (remove + append) — reparent must never touch the pipeline.
  2. Enter stage -> viewport sweep -> staged video still PLAYING (pin).
  3. Cache overflow with one staged -> staged survives eviction while the
     real LRU victim is torn down (pipeline NULLed, widget marked dead).
  4. Position timer keeps updating the seek scale with video_box parented
     to the stage (index-walk contract survives the reparent).
  5. Escape / Alt+Left close the staged card (back-nav interlock) with the
     real VideoStage widget.
  6. Fullscreen toggle issues real window.fullscreen()/unfullscreen() calls
     and exit() un-fullscreens. (WM behaviour is on-device per §6; here we
     assert the calls and icon swap.)

Self-skips with exit 77 when gi/GTK4/Gst, videotestsrc, gtk4paintablesink,
or a display is unavailable — so it is safe in the plain pytest step and
only truly executes in the //51 flatpak CI step (ci.yaml runs it with
`flatpak build` on the finished build dir — `flatpak-builder --run` needs
/dev/fuse for its rofiles mount, absent in the act container):

  Xvfb :99 -screen 0 1280x720x24 &
  export DISPLAY=:99
  flatpak build --socket=x11 --share=ipc --device=all \
    --env=DISPLAY="$DISPLAY" \
    --env=GST_PLUGIN_PATH=/app/lib/gstreamer-1.0 \
    --env=GIO_EXTRA_MODULES=/app/lib/gio/modules \
    --filesystem="$PWD" \
    build_dir python3 tests/test_video_fullscreen_gtk_real.py
"""

import os
import sys
import time
from types import SimpleNamespace


def _skip(reason):
    print(f"SKIP: {reason}")
    sys.exit(77)


try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    gi.require_version("Gst", "1.0")
    from gi.repository import GLib, Gdk, Gtk, Gst
except Exception as exc:  # pragma: no cover - environment gate
    _skip(f"gi/GTK4/Gst unavailable: {exc}")

if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
    _skip("no display (run under xvfb)")

Gst.init(None)
if Gst.ElementFactory.make("videotestsrc", "probe") is None:
    _skip("videotestsrc unavailable in this GStreamer")
if Gst.ElementFactory.make("gtk4paintablesink", "probe") is None:
    _skip("gtk4paintablesink unavailable in this GStreamer")

# Load the real modules without executing gnostr/__init__ (its Gtk.Template
# needs the compiled GResource, which only exists in the built app — same
# file-location strategy as test_blossom_wiring_gtk_real.py).
import types  # noqa: E402

_PKG = types.ModuleType("gnostr")
_PKG.__path__ = [
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "gnostr")
]
sys.modules["gnostr"] = _PKG

from gnostr.renderer import VideoPlayer  # noqa: E402
from gnostr.ui.video_stage import VideoStage  # noqa: E402

FAILURES = []
PIPELINES = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}: {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        FAILURES.append(name)


def pump(seconds):
    """Pump the default GLib main context for a wall-clock duration
    (GTK4 dropped Gtk.events_pending/main_iteration)."""
    ctx = GLib.MainContext.default()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        while ctx.pending():
            ctx.iteration(False)
        time.sleep(0.01)


def state_of(pipeline):
    # gst-python get_state() -> (StateChangeReturn, state, pending)
    return pipeline.get_state(Gst.CLOCK_TIME_NONE)[1]


def position_of(pipeline):
    ok, pos = pipeline.query_position(Gst.Format.TIME)
    return pos if ok else -1


def make_pipeline(name, buffers=1500, paintable=False):
    """videotestsrc (60 s @ 25 fps) -> [videoconvert -> gtk4paintablesink]
    or -> fakesink. Same sink tier the app delivers (gtk4paintablesink)."""
    tail = "videoconvert ! gtk4paintablesink name=" + name if paintable else "fakesink"
    p = Gst.parse_launch(f"videotestsrc num-buffers={buffers} ! {tail}")
    PIPELINES.append(p)
    return p


def make_card(height=200):
    """Mirror _add_video's structure exactly (contract the position timer
    index-walk depends on): video_box -> [video_area, pos_row, controls]."""
    video_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    video_area = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    video_area.set_size_request(-1, height)
    picture = Gtk.Picture()
    picture.set_can_shrink(True)
    picture._gnostr_video_widget = True
    video_area.append(picture)
    pos_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
    scale.set_hexpand(True)
    scale.set_draw_value(False)
    scale.set_sensitive(False)
    label = Gtk.Label(label="0:00 / 0:00")
    pos_row.append(scale)
    pos_row.append(label)
    controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    video_box.append(video_area)
    video_box.append(pos_row)
    video_box.append(controls)
    return video_box, video_area, picture, scale, label


def make_window():
    win = Gtk.Window()
    overlay = Gtk.Overlay()
    base = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    overlay.set_child(base)
    holder = {}  # win_ref is bound after construction (closure resolves at call time)
    stage = VideoStage(on_exit=lambda: VideoPlayer.stage_exit(holder["ref"]))
    overlay.add_overlay(stage)
    win.set_child(overlay)
    win.set_default_size(800, 600)
    win.present()
    pump(0.3)
    return win, base, stage, holder


def make_win_ref(stage, holder):
    """Fake window exposing the same contract MainWindow does: the stage
    plus the idle-inhibit sync (recording closure — MainWindow's real
    inhibit logic is Tier-1 covered in test_video_fullscreen.py)."""
    events = []

    def sync():
        video = stage.staged_video()
        playing = (
            stage.is_staged()
            and video is not None
            and getattr(video, "_pipeline", None) is not None
            and getattr(video, "_is_playing", False)
        )
        events.append("hold" if playing else "release")

    ref = SimpleNamespace(video_stage=stage, _sync_video_idle_inhibit=sync)
    ref.events = events
    holder["ref"] = ref
    return ref


def deliver(picture, pipeline):
    """Wire a delivered pipeline onto the widget exactly like the delivery
    path leaves it (PLAYING, cached)."""
    sink = pipeline.get_by_name("sink")
    if sink is not None:
        picture.set_paintable(sink.get_property("paintable"))
    picture._pipeline = pipeline
    picture._is_playing = True
    picture._duration_ns = 0
    pipeline.set_state(Gst.State.PLAYING)
    pump(0.4)


def test_reparent_survival():
    """§6.1: PLAYING across reparent + query_position advances."""
    win, base, stage, holder = make_window()
    win_ref = make_win_ref(stage, holder)
    video_box, video_area, picture, scale, label = make_card()
    wrapper = Gtk.Box()
    wrapper.append(video_box)
    base.append(wrapper)
    pump(0.2)

    p = make_pipeline("sink", paintable=True)
    deliver(picture, p)
    VideoPlayer._cache["t1"] = picture
    pos_before = position_of(p)
    check("baseline pipeline PLAYING", state_of(p) == Gst.State.PLAYING)

    assert VideoPlayer.stage_enter(win_ref, video_area) is True
    pump(0.5)
    check(
        "staged: video_box reparented into stage",
        video_box.get_parent() is stage.content_slot,
    )
    check("staged: pipeline still PLAYING", state_of(p) == Gst.State.PLAYING)
    pos_after = position_of(p)
    check(
        "staged: query_position advanced across reparent",
        pos_after > pos_before,
        f"{pos_before} -> {pos_after}",
    )
    check("staged: inhibit sync held", "hold" in win_ref.events)

    assert VideoPlayer.stage_exit(win_ref) is True
    pump(0.3)
    check("exit: video_box returned to its card", video_box.get_parent() is wrapper)
    check("exit: pipeline still PLAYING", state_of(p) == Gst.State.PLAYING)
    check("exit: inhibit sync released", win_ref.events[-1] == "release")
    check(
        "exit: state callback cleared",
        getattr(picture, "_video_state_cb", None) is None,
    )

    win.destroy()
    pump(0.1)


def test_sweep_keeps_staged_playing():
    """§6.2: enter stage -> viewport sweep -> staged still PLAYING, and the
    sweep still pauses a genuinely offscreen sibling (no blanket skip)."""
    win, base, stage, holder = make_window()
    win_ref = make_win_ref(stage, holder)
    scrolled = Gtk.ScrolledWindow()
    scrolled.set_size_request(400, 300)
    feed = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    scrolled.set_child(feed)
    base.append(scrolled)

    staged_box, staged_area, staged_pic, _, _ = make_card()
    staged_wrapper = Gtk.Box()
    staged_wrapper.append(staged_box)
    feed.append(staged_wrapper)

    spacer = Gtk.Box()
    spacer.set_size_request(-1, 1200)
    feed.append(spacer)

    off_box, off_area, off_pic, _, _ = make_card()
    off_wrapper = Gtk.Box()
    off_wrapper.append(off_box)
    feed.append(off_wrapper)
    pump(0.3)

    p_staged = make_pipeline("sink", paintable=True)
    deliver(staged_pic, p_staged)
    VideoPlayer._cache["staged"] = staged_pic

    p_off = make_pipeline("off", buffers=1500)
    deliver(off_pic, p_off)
    VideoPlayer._cache["off"] = off_pic

    assert VideoPlayer.stage_enter(win_ref, staged_area) is True
    pump(0.2)
    VideoPlayer.scan_viewport(scrolled)
    pump(0.2)
    check(
        "sweep: staged pipeline still PLAYING", state_of(p_staged) == Gst.State.PLAYING
    )
    check(
        "sweep: offscreen sibling paused (sweep still works)",
        off_pic._is_playing is False,
    )
    VideoPlayer.pause_all_playing()
    pump(0.2)
    check("pause_all: staged still PLAYING", state_of(p_staged) == Gst.State.PLAYING)
    check("pause_all: sibling paused", off_pic._is_playing is False)

    VideoPlayer.stage_exit(win_ref)
    win.destroy()
    pump(0.1)


def test_eviction_spares_staged():
    """§6.3: cache overflow through the REAL eviction loop
    (_evict_overflow_locked) — staged LRU entry survives, the real victim
    gets NULLed and marked dead."""
    VideoPlayer._cache.clear()
    max_saved = VideoPlayer._CACHE_MAX
    VideoPlayer._CACHE_MAX = 3
    widgets = {}
    try:
        for i in range(4):
            p = make_pipeline(f"e{i}", buffers=25)
            w = Gtk.Picture()
            w._gnostr_video_widget = True
            w._pipeline = p
            w._is_playing = True
            p.set_state(Gst.State.PLAYING)
            widgets[f"u{i}"] = (w, p)
            VideoPlayer._cache[f"u{i}"] = w
        pump(0.3)
        widgets["u0"][0]._staged = True  # LRU end, but expanded

        with VideoPlayer._lock:
            VideoPlayer._evict_overflow_locked()

        check("evict: staged LRU entry survived", "u0" in VideoPlayer._cache)
        check("evict: LRU victim u1 evicted", "u1" not in VideoPlayer._cache)
        check("evict: victim widget marked dead", widgets["u1"][0]._pipeline is None)
        check(
            "evict: staged pipeline still PLAYING",
            state_of(widgets["u0"][1]) == Gst.State.PLAYING,
        )
        check("evict: cache trimmed to max", len(VideoPlayer._cache) == 3)
    finally:
        VideoPlayer._CACHE_MAX = max_saved
        VideoPlayer._cache.clear()


def test_position_timer_on_stage():
    """§6.4: position timer updates the seek scale while video_box is
    parented to the stage (index-walk contract)."""
    win, base, stage, holder = make_window()
    win_ref = make_win_ref(stage, holder)
    video_box, video_area, picture, scale, label = make_card()
    wrapper = Gtk.Box()
    wrapper.append(video_box)
    base.append(wrapper)
    pump(0.2)

    p = make_pipeline("sink", paintable=True)
    deliver(picture, p)
    VideoPlayer._cache["t4"] = picture
    VideoPlayer.stage_enter(win_ref, video_area)
    VideoPlayer._start_position_timer(video_area, picture)
    pump(2.0)

    val = scale.get_value()
    check("timer on stage: seek scale advanced", val > 0.0, f"value={val:.2f}")
    check(
        "timer on stage: label updated",
        label.get_text() != "0:00 / 0:00",
        label.get_text(),
    )
    check("timer on stage: still PLAYING", state_of(p) == Gst.State.PLAYING)

    VideoPlayer.stage_exit(win_ref)
    win.destroy()
    pump(0.1)


def test_escape_and_back_interlock():
    """Phase-2 scope 3+4 with the real widget: Escape closes the stage;
    Alt+Left (desktop back) closes the stage instead of popping the page
    underneath; plain Left passes through."""
    win, base, stage, holder = make_window()
    win_ref = make_win_ref(stage, holder)
    video_box, video_area, picture, _, _ = make_card()
    wrapper = Gtk.Box()
    wrapper.append(video_box)
    base.append(wrapper)
    p = make_pipeline("sink", paintable=True)
    deliver(picture, p)
    VideoPlayer._cache["t5"] = picture

    VideoPlayer.stage_enter(win_ref, video_area)
    consumed = stage._on_key_pressed(None, Gdk.KEY_Escape, 0, 0)
    pump(0.2)
    check("Escape consumed by stage", consumed is True)
    check("Escape closed the stage", not stage.is_staged())
    check("card returned to feed", video_box.get_parent() is wrapper)

    VideoPlayer.stage_enter(win_ref, video_area)
    consumed = stage._on_key_pressed(None, Gdk.KEY_Left, 0, Gdk.ModifierType.ALT_MASK)
    pump(0.2)
    check("Alt+Left consumed (back interlock)", consumed is True)
    check("Alt+Left closed the stage", not stage.is_staged())

    VideoPlayer.stage_enter(win_ref, video_area)
    consumed = stage._on_key_pressed(None, Gdk.KEY_Left, 0, 0)
    check("plain Left passes through to page", consumed is False)
    check("plain Left left stage open", stage.is_staged())

    VideoPlayer.stage_exit(win_ref)
    win.destroy()
    pump(0.1)


def test_fullscreen_toggle_calls():
    """Phase-2 scope 1: the toggle issues real window.fullscreen()/
    unfullscreen() calls and swaps the icon; exit un-fullscreens. (WM
    behaviour is on-device per §6; Xvfb has no WM so we assert the calls.)"""
    win, base, stage, holder = make_window()
    win_ref = make_win_ref(stage, holder)
    video_box, video_area, picture, _, _ = make_card()
    wrapper = Gtk.Box()
    wrapper.append(video_box)
    base.append(wrapper)
    p = make_pipeline("sink", paintable=True)
    deliver(picture, p)
    VideoPlayer._cache["t6"] = picture
    VideoPlayer.stage_enter(win_ref, video_area)

    calls = []
    real_fs, real_unfs = win.fullscreen, win.unfullscreen
    win.fullscreen = lambda: calls.append("fullscreen") or real_fs()
    win.unfullscreen = lambda: calls.append("unfullscreen") or real_unfs()

    stage._on_fullscreen_clicked(None)
    check("fullscreen: window.fullscreen() called", "fullscreen" in calls)
    check("fullscreen: flag set", stage._fullscreen is True)
    check(
        "fullscreen: icon swapped to restore",
        (
            stage.fullscreen_button.get_icon_name() == "view-restore-symbolic"
            if hasattr(stage.fullscreen_button, "get_icon_name")
            else stage.fullscreen_button._icon == "view-restore-symbolic"
        ),
    )

    assert stage.exit() is True
    check("exit: window.unfullscreen() called", "unfullscreen" in calls)
    check("exit: fullscreen flag cleared", stage._fullscreen is False)

    win.fullscreen, win.unfullscreen = real_fs, real_unfs
    win.destroy()
    pump(0.1)


def main():
    tests = [
        test_reparent_survival,
        test_sweep_keeps_staged_playing,
        test_eviction_spares_staged,
        test_position_timer_on_stage,
        test_escape_and_back_interlock,
        test_fullscreen_toggle_calls,
    ]
    for t in tests:
        VideoPlayer._cache.clear()
        print(f"\n--- {t.__name__} ---")
        try:
            t()
        except Exception as exc:
            import traceback

            traceback.print_exc()
            FAILURES.append(f"{t.__name__} raised {exc!r}")
    for p in PIPELINES:
        try:
            p.set_state(Gst.State.NULL)
        except Exception:
            pass
    print()
    if FAILURES:
        print(f"VID-S2 TIER-2: {len(FAILURES)} FAILURE(S): {FAILURES}")
        return 1
    print("VID-S2 TIER-2: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
