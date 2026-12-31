"""Real-GTK status long-press summary popover (STATUS-LONGPRESS, tier 2).

Mobile has no hover, so the footer status row carries a Gtk.GestureLongPress
that opens a touch-reachable summary: network state, Tor, signer, relay
health. This harness constructs the real Sidebar against REAL Gtk4/Adw and
asserts the popover's actual child tree after each state change:

- the long-press gesture is attached to the status row
- healthy: Network row + "all connected" relay summary
- degraded: one row per failing relay (host + reason) + problem count
- recovery: rows are replaced, never appended

Runs standalone (NOT under the pytest suite: conftest mocks gi). Skips
cleanly with exit code 77 when real GTK4/Adw or a display is unavailable.

Usage:  xvfb-run -a python3 tests/test_status_longpress_gtk_real.py
"""

import os
import sys
import types
import importlib.util
import tempfile

_TMPDIR = tempfile.mkdtemp(prefix="gnostr-longpress-test-")
os.environ["XDG_DATA_HOME"] = os.path.join(_TMPDIR, "data")

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Gtk, Adw  # noqa: F401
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


def _labels(widget, out=None):
    out = [] if out is None else out
    if isinstance(widget, Gtk.Label):
        out.append(widget.get_text())
    child = widget.get_first_child()
    while child is not None:
        _labels(child, out)
        child = child.get_next_sibling()
    return out


def main():
    sbmod = _load_sidebar()

    class FakeWindow:
        pass

    sidebar = sbmod.Sidebar(FakeWindow())

    # 1. The long-press plumbing exists (GTK4 exposes no get_controllers();
    #    the gesture's ATTACHMENT to the row is pinned source-level in
    #    tests/test_relay_status_indicator.py).
    assert hasattr(sidebar, "_status_info_popover")
    assert hasattr(sidebar, "_on_status_long_press")

    pop = sidebar._status_info_popover

    # 2. Healthy: network row + all-connected relay summary.
    sidebar.update_status("CONNECTED")
    sidebar._rebuild_status_info_popover()
    texts = _labels(pop.get_child())
    assert "Network" in texts, texts
    assert "all connected" in texts, texts

    # 3. Degraded relays: count row + one row per failing relay.
    sidebar.set_relay_status(
        [
            {
                "relay": "wss://flaky.example",
                "error": "Connection refused",
                "last_publish": "Note REJECTED",
            }
        ]
    )
    sidebar._rebuild_status_info_popover()
    texts = _labels(pop.get_child())
    assert "wss://flaky.example" in texts, texts
    assert "Connection refused" in texts, texts
    assert "1 problem" in texts, texts
    assert "all connected" not in texts, texts

    # 4. Recovery: rows replaced, never appended.
    sidebar.set_relay_status([])
    sidebar._rebuild_status_info_popover()
    texts = _labels(pop.get_child())
    assert "all connected" in texts, texts
    assert "wss://flaky.example" not in texts, texts

    # 5. (No popup() call here: Gtk.Popover.popup() needs a realized toplevel
    #    native and segfaults on a bare widget — same reason the relay-popover
    #    harness never pops. The handler is rebuild + popup; rebuild is fully
    #    exercised above.)

    print("STATUS_LONGPRESS_GTK_REAL_PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
