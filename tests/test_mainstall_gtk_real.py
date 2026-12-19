#!/usr/bin/env python3
"""Real-GLib guard (GNOSTR-MAINSTALL): the mute-sets recompute must never
touch the Database on the main thread.

The mock-gi tier-1 harness (tests/test_mainstall.py) stubs GLib and asserts
the hand-offs exist; it cannot prove the REAL main-loop integration. This
harness runs the same extracted MainWindow methods against the real
GLib.MainLoop: the 250 ms debounce timer, the worker thread doing every DB
read, and the memo install + rebind decision landing back on the MAIN
thread via GLib.idle_add. That is the exact path the FLX1 stall watchdog
caught blocking the loop for seconds (5 STALL dumps, lag up to 6888 ms).

Self-skips (exit 77) when gi/GTK is missing; run under xvfb via meson.
"""

import ast
import os
import sys
import threading

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Gio, GLib  # noqa: F401

    HAVE_GTK = True
except Exception:
    HAVE_GTK = False

if HAVE_GTK:
    # Gtk.Template(resource_path=...) validation needs the app's compiled
    # GResource registered (the packaged app does this at startup); compile
    # it on the fly so the harness is self-contained outside a meson build.
    import subprocess
    import tempfile

    _SRC = os.path.join(os.path.dirname(__file__), "..", "src", "gnostr")
    with tempfile.TemporaryDirectory() as _td:
        _out = os.path.join(_td, "gnostr.gresource")
        subprocess.run(
            [
                "glib-compile-resources",
                "--target=" + _out,
                "--sourcedir=" + _SRC,
                os.path.join(_SRC, "gnostr.gresource.xml"),
            ],
            check=True,
        )
        Gio.resources_register(Gio.Resource.load(_out))

    import gnostr
    import gnostr.shield_settings as shield_settings

SRC = os.path.join(os.path.dirname(__file__), "..", "src", "gnostr")
MAIN_PATH = os.path.abspath(os.path.join(SRC, "main.py"))

COORD = "30000:" + "c" * 64 + ":shield"
SET_RECORD = {
    "coord": COORD,
    "created_at": 1734600000,
    "id": "d" * 64,
    "state": {"p": ["e" * 64], "word": [], "t": [], "e": []},
}

_failures = []


def check(cond, msg):
    if cond:
        print(f"  ok: {msg}")
    else:
        print(f"  FAIL: {msg}")
        _failures.append(msg)


def _extract(name):
    """ast-extract one MainWindow method (house pattern) bound to the REAL
    GLib + threading — the mock harness stubs both; this proves the seam."""
    src = open(MAIN_PATH, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MainWindow"
    )
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name)
    ns = {"gnostr": gnostr, "GLib": GLib, "threading": threading}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), MAIN_PATH, "exec"), ns)
    return ns[name]


class _Window:
    """self for the extracted methods: every DB read records its thread."""

    def __init__(self):
        self.reads = []  # (name, on_main_thread)
        self.rebind_threads = []
        self._shield_state = None
        self._shield_signature = None
        self._shield_recompute_pending = False
        self._shield_recompute_inflight = False
        self.db = type(
            "Db",
            (),
            {
                "get_subscribed_mute_sets": lambda s: self._r("sub", [COORD]),
                "get_mute_sets": lambda s: self._r("rec", {COORD: SET_RECORD}),
                "get_disabled_mute_sets": lambda s: self._r("dis", []),
                "get_friend_mute_lists": lambda s: self._r("fri", {}),
                "get_mute_state": lambda s: self._r(
                    "own", {"p": set(), "word": set(), "t": set(), "e": set()}
                ),
            },
        )()
        for name in (
            "_shield_read_state",
            "_shield_signature_of",
            "_shield_overlay_of",
            "_shield_compute_state",
            "_shield_recompute_async",
            "_on_mute_sets_signal",
        ):
            setattr(self, name, _extract(name).__get__(self))

    def _r(self, name, value):
        self.reads.append((name, threading.current_thread() is threading.main_thread()))
        return value

    def _schedule_shield_rebind(self):
        self.rebind_threads.append(
            threading.current_thread() is threading.main_thread()
        )


def _run_loop_until(pred, timeout_ms=5000):
    loop = GLib.MainLoop()
    state = {"done": False}

    def watch():
        if pred():
            state["done"] = True
            loop.quit()
        return True

    def deadline():
        loop.quit()
        return False

    GLib.timeout_add(20, watch)
    GLib.timeout_add(timeout_ms, deadline)
    loop.run()
    return state["done"]


def main():
    # The flags gate the signal; force them on (real Gio.Settings may be
    # absent/fallback in the CI sandbox — the wiring is what's under test).
    shield_settings.shield_get = lambda key, fallback=None: True

    # ---- scenario 1: one signal -> off-thread recompute -> main-thread install
    w = _Window()
    w._on_mute_sets_signal(coord=COORD)
    check(w.reads == [], "signal itself performs no DB read on the caller")
    done = _run_loop_until(lambda: len(w.rebind_threads) >= 1)
    check(done, "rebind decision delivered within the loop window")
    check(
        w.reads and not any(on_main for _n, on_main in w.reads),
        "every DB read ran off the main thread",
    )
    check(
        w.rebind_threads and all(t for t in w.rebind_threads),
        "rebind decision (memo install) ran on the MAIN thread",
    )
    check(w._shield_state is not None, "memo installed with the overlay state")
    check(w._shield_recompute_inflight is False, "single-flight flag released")

    # ---- scenario 2: burst coalesces into ONE recompute
    w2 = _Window()
    w2._on_mute_sets_signal(coord=COORD)
    w2._on_mute_sets_signal(coord=COORD)
    w2._on_mute_sets_signal(coord=COORD)
    done = _run_loop_until(lambda: len(w2.rebind_threads) >= 1)
    check(done, "burst: rebind delivered")
    check(len(w2.rebind_threads) == 1, "burst: exactly one recompute/rebind")
    # let any straggler worker surface, then assert nothing extra fired
    GLib.usleep(400_000)
    check(len(w2.rebind_threads) == 1, "burst: no duplicate recompute after settle")

    if _failures:
        print(f"FAILURES ({len(_failures)}):")
        for f in _failures:
            print(f"  - {f}")
        return 1
    print("PASS: mute-sets recompute is off-thread end-to-end under real GLib")
    return 0


if __name__ == "__main__":
    if not HAVE_GTK:
        print("SKIP: gi/GTK unavailable (need gjs-era python-gi + xvfb)")
        sys.exit(77)
    sys.exit(main())
