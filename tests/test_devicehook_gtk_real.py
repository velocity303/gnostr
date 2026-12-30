#!/usr/bin/env python3
"""GNOSTR-DEVICEHOOK tier-2: launch the REAL app with --open-page feed and
assert the feed page is the visible child (xvfb, meson-only).

This harness IS the remote harness the hook exists for: the Librem 5 rig
cannot inject touch, so a gate drives gnostr with the hidden flag and reads
the GNOSTR_TEST_PAGE line back. Here we run the real GnostrApp through the
real main() (real GResource shim, tmp XDG dirs so the developer's db is
never touched), with the keyring lookup stubbed to deliver a test key via
idle_add — the same timing the production async keyring completion has on
the (logged-in) device.

Self-skips (exit 77) when gi/GTK4/Adw or a display is missing.
Run standalone:  xvfb-run -a /usr/bin/python3 tests/test_devicehook_gtk_real.py
"""

import os
import sys
import tempfile

# Isolated user dirs BEFORE any GLib use (GLib caches XDG at first lookup).
_TMPDIR = tempfile.mkdtemp(prefix="gnostr-devicehook-")
os.environ["XDG_DATA_HOME"] = os.path.join(_TMPDIR, "data")
os.environ["XDG_CACHE_HOME"] = os.path.join(_TMPDIR, "cache")
os.environ["XDG_CONFIG_HOME"] = os.path.join(_TMPDIR, "config")

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Gio, GLib
except Exception as e:  # no PyGObject / GTK4 / Adw on this interpreter
    print("SKIP: real GTK4/Adw unavailable (%s)" % e)
    sys.exit(77)

if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    print("SKIP: no display (run under xvfb-run)")
    sys.exit(77)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.join(ROOT, "src") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "src"))

# The app's compiled GResource must be registered before gnostr.window is
# imported (the packaged app does this at startup; @Gtk.Template validates
# its resource_path at class-creation time). House pattern from
# tests/test_mainstall_gtk_real.py.
import subprocess

_SRC = os.path.join(ROOT, "src", "gnostr")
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

import gnostr.main as gmain

# No keyring in the harness: deliver a test key the way the async keyring
# completion does (idle hand-back, i.e. after __init__ completes) so
# auto-login lands the app view exactly like on the logged-in device.
FAKE_PRIV = "0" * 63 + "1"
gmain.MainWindow._startup_keyring_lookup = lambda self: GLib.idle_add(
    self._on_startup_key, FAKE_PRIV
)

_failures = []


def check(cond, msg):
    if cond:
        print(f"  ok: {msg}")
    else:
        print(f"  FAIL: {msg}")
        _failures.append(msg)


class _Tee:
    """Record the app's stdout (the GNOSTR_TEST_PAGE line) while echoing it."""

    def __init__(self, real):
        self.real = real
        self.buf = ""

    def write(self, s):
        self.buf += s
        self.real.write(s)

    def flush(self):
        self.real.flush()


_tee = _Tee(sys.stdout)


def _poll():
    app = Gio.Application.get_default()
    win = app.props.active_window if app else None
    if win is None or "GNOSTR_TEST_PAGE" not in _tee.buf:
        return True
    line = next(ln for ln in _tee.buf.splitlines() if ln.startswith("GNOSTR_TEST_PAGE"))
    # startswith (not substring count): the check messages below are also
    # tee'd into the buffer and quote the line.
    dump_lines = [
        ln for ln in _tee.buf.splitlines() if ln.startswith("GNOSTR_TEST_PAGE")
    ]
    check(line == "GNOSTR_TEST_PAGE following", f"dump line: {line!r}")
    check(len(dump_lines) == 1, "dump printed exactly once")
    check(
        win.main_stack.get_visible_child_name() == "app",
        "main_stack shows the app view",
    )
    check(
        win.content_nav.get_visible_page() is win.feed_view,
        "feed page is the visible child of content_nav",
    )
    check(win.active_feed_type == "following", "active feed is 'following'")
    check(bool(win.split_view.get_show_content()), "content pane is showing")
    app.quit()
    return False


def _watchdog():
    check(False, "watchdog: hook did not complete within 30 s")
    app = Gio.Application.get_default()
    if app:
        app.quit()
    return False


def main():
    sys.stdout = _tee
    # Arm BEFORE run: an exception inside do_activate would otherwise hang
    # the loop with no verdict (house watchdog rule).
    GLib.timeout_add(200, _poll)
    GLib.timeout_add_seconds(30, _watchdog)
    sys.argv = ["gnostr", "--open-page", "feed", "--dump-page"]
    try:
        gmain.main(None)
    finally:
        sys.stdout = _tee.real
    if _failures:
        print(f"FAILURES ({len(_failures)}):")
        for f in _failures:
            print(f"  - {f}")
        return 1
    print("PASS: --open-page feed drove the real app to the visible feed page")
    return 0


if __name__ == "__main__":
    sys.exit(main())
