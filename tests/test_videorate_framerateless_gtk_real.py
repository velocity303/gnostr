"""VID-VIDEORATE-ABORT tier-2 harness: the real videorate abort, in a
subprocess, defeated by the real guard.

The bug is a g_abort() (not a catchable GStreamer error), so every aborting
pipeline runs in a CHILD process:
  - control child (no guard): framerate-less caps + zero-duration buffers
    into videorate -> SIGABRT (rc -6). Advisory: a future GStreamer that
    also fixes the zero-duration variant will not abort; that is a NOTE,
    not a failure.
  - guarded child: same source, same chain, with the shipped
    _install_fps_cap_guard -> videorate is dropped at caps-negotiation
    time and every frame drains (rc 0, RESULT ok).
  - gifdec child (only when the runtime has gifdec, e.g. the Flatpak
    build): the committed zero-delay GIF fixture through the real gifdec —
    the exact source shape that crashed blade17 on tier=cpu.

The child builds the same capped CPU sink bin as renderer._build_pipeline
(videorate max-rate=30 drop-only skip-to-first -> videoconvert -> videoscale
-> capsfilter -> fakesink behind a ghost pad).

Runs standalone (NOT under the pytest suite: conftest mocks gi; and the
abort would kill the pytest process). Skips cleanly with exit code 77
(meson "skip") when PyGObject/GStreamer is unavailable.

Usage:  /usr/bin/python3 tests/test_videorate_framerateless_gtk_real.py
"""

import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURE = os.path.join(HERE, "fixtures", "zero_delay.gif")
CHILD_SRC = os.environ.get("GNOSTR_VR_SRC", "appsrc")
CHILD_GUARD = os.environ.get("GNOSTR_VR_GUARD", "1") == "1"


def _gst_or_skip():
    try:
        import gi

        gi.require_version("Gst", "1.0")
        from gi.repository import Gst  # noqa: F401

        return True
    except Exception as e:
        print("SKIP: PyGObject/Gst unavailable (%s)" % e)
        return False


def _import_guard():
    ROOT = os.path.dirname(HERE)
    if os.path.join(ROOT, "src") not in sys.path:
        sys.path.insert(0, os.path.join(ROOT, "src"))
    # bare namespace package (skip gnostr/__init__ -> GResource, same
    # pattern as the other gtk_real harnesses)
    import types

    _pkg = types.ModuleType("gnostr")
    _pkg.__path__ = [os.path.join(ROOT, "src", "gnostr")]
    sys.modules["gnostr"] = _pkg
    from gnostr.renderer import _install_fps_cap_guard

    return _install_fps_cap_guard


def child_main():
    """Build the capped CPU chain + a framerate-less source; exit 0 +
    'RESULT ok' on clean drain. Without the guard the process aborts."""
    import gi

    gi.require_version("Gst", "1.0")
    from gi.repository import Gst, GLib

    Gst.init(None)

    # --- the capped CPU sink bin, mirroring renderer._build_pipeline ---
    sink_bin = Gst.Bin.new()
    vr = Gst.ElementFactory.make("videorate", "fps_cap")
    vr.set_property("max-rate", 30)
    vr.set_property("drop-only", True)
    vr.set_property("skip-to-first", True)
    conv = Gst.ElementFactory.make("videoconvert", "fmtconv")
    scale = Gst.ElementFactory.make("videoscale", "scale")
    capf = Gst.ElementFactory.make("capsfilter", "cap")
    capf.set_property(
        "caps",
        Gst.Caps.from_string("video/x-raw,width=(int)[64,1280],height=(int)[48,720]"),
    )
    fsink = Gst.ElementFactory.make("fakesink", "sink")
    fsink.set_property("sync", False)
    chain = [vr, conv, scale, capf, fsink]
    for el in chain:
        sink_bin.add(el)
    for a, b in zip(chain, chain[1:]):
        a.link(b)
    ghost = Gst.GhostPad.new("sink", chain[0].get_static_pad("sink"))
    sink_bin.add_pad(ghost)
    if CHILD_GUARD:
        _import_guard()(sink_bin, vr, ghost, conv)

    p = Gst.Pipeline.new("t")
    for el in (sink_bin,):
        p.add(el)

    if CHILD_SRC == "gifdec":
        if Gst.ElementFactory.find("gifdec") is None:
            print("SKIP: gifdec plugin unavailable")
            sys.exit(77)
        src = Gst.ElementFactory.make("filesrc")
        src.set_property("location", FIXTURE)
        dec = Gst.ElementFactory.make("gifdec")
        dec.set_property("loop", False)  # finite: EOS proves full drain
        for el in (src, dec):
            p.add(el)
        src.link(dec)
        src_pad = dec.get_static_pad("src")
    else:
        # appsrc: framerate 0/1 caps + zero-duration buffers — the exact
        # videorate input shape of a delay-0 GIF (verified to reproduce the
        # gst_video_rate_push_buffer assert on GStreamer 1.26.11).
        src = Gst.ElementFactory.make("appsrc", "src")
        src.set_property("format", Gst.Format.TIME)  # TIME segment
        src.set_property(
            "caps",
            Gst.Caps.from_string(
                "video/x-raw,format=(string)RGBA,width=(int)64,"
                "height=(int)48,framerate=(fraction)0/1"
            ),
        )
        p.add(src)
        src_pad = src.get_static_pad("src")
    # Gst.Pad.link returns a Gst.PadLinkReturn enum where OK == 0 — do NOT
    # test it with plain truthiness.
    if src_pad.link(ghost) != Gst.PadLinkReturn.OK:
        print("RESULT FAIL: could not link source -> sink bin")
        sys.exit(1)

    frames = []
    fsink.get_static_pad("sink").add_probe(
        Gst.PadProbeType.BUFFER,
        lambda pad, info: (frames.append(1), Gst.PadProbeReturn.OK)[1],
    )

    errs = []
    bus = p.get_bus()
    bus.add_signal_watch()
    loop = GLib.MainLoop()

    def _on_msg(_bus, msg):
        if msg.type == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            errs.append("%s: %s" % (err.message, dbg))
            loop.quit()
        elif msg.type == Gst.MessageType.EOS:
            loop.quit()

    bus.connect("message", _on_msg)
    GLib.timeout_add_seconds(15, loop.quit)  # hard cap

    p.set_state(Gst.State.PLAYING)
    if CHILD_SRC != "gifdec":
        size = 64 * 48 * 4
        for i in range(10):
            buf = Gst.Buffer.new_allocate(None, size, None)
            buf.duration = 0  # delay-0 GIF frame
            buf.pts = i * 40000000  # 40 ms grid (videorate needs pts)
            src.emit("push-buffer", buf)
        src.emit("end-of-stream")
    loop.run()
    p.set_state(Gst.State.NULL)

    if errs:
        print("RESULT FAIL: pipeline error: %s" % errs[0])
        sys.exit(1)
    if not frames:
        print("RESULT FAIL: no frames reached the sink")
        sys.exit(1)
    print("RESULT ok frames=%d" % len(frames))
    sys.exit(0)


def _run_child(src, guard):
    env = dict(os.environ)
    env["GNOSTR_VR_SRC"] = src
    env["GNOSTR_VR_GUARD"] = "1" if guard else "0"
    try:
        proc = subprocess.run(
            [sys.executable, os.path.abspath(__file__)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        return None, "timed out"
    out = (proc.stdout or "").strip()
    return proc.returncode, out


def parent_main():
    if not _gst_or_skip():
        sys.exit(77)
    failures = []

    # 1. negative control (advisory): unguarded chain must abort on a
    #    runtime that still has the zero-duration assert.
    rc, out = _run_child("appsrc", guard=False)
    if rc == 0 and "RESULT ok" in out:
        print(
            "NOTE: unguarded control drained cleanly — this GStreamer "
            "already tolerates zero-duration frames; the guard test below "
            "is still valid but no longer load-bearing on this runtime."
        )
    elif rc in (-6, 134):
        print("control: unguarded child aborted with SIGABRT (bug reproduced)")
    else:
        failures.append("control child rc=%s out=%r" % (rc, out[-300:]))

    # 2. guarded appsrc chain must drain cleanly.
    rc, out = _run_child("appsrc", guard=True)
    if rc != 0 or "RESULT ok" not in out:
        failures.append("guarded appsrc child rc=%s out=%r" % (rc, out[-300:]))
    else:
        print("guarded appsrc: %s" % out)

    # 3. guarded gifdec chain against the committed fixture (skips when the
    #    runtime has no gifdec — e.g. a host python without ugly plugins).
    rc, out = _run_child("gifdec", guard=True)
    if rc == 77:
        print("gifdec path skipped (plugin unavailable on this interpreter)")
    elif rc != 0 or "RESULT ok" not in out:
        failures.append("guarded gifdec child rc=%s out=%r" % (rc, out[-300:]))
    else:
        print("guarded gifdec: %s" % out)

    if failures:
        for f in failures:
            print("FAIL: %s" % f)
        sys.exit(1)
    print("PASS: guard defeats the videorate framerate-less abort")
    sys.exit(0)


if __name__ == "__main__":
    if os.environ.get("GNOSTR_VR_SRC") or os.environ.get("GNOSTR_VR_GUARD"):
        child_main()
    else:
        parent_main()
