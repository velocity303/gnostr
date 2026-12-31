"""Real-GTK relay-status popover smoke (GNOSTR-RELAYSTATUS-FIX, tier 2).

The bug this pins was visual: the sidebar status icon's click popover opened
EMPTY while relays were failing. The mocked suite cannot see that — fake Gtk
records calls, it never builds a widget tree — so this harness constructs the
real ui.sidebar.Sidebar against REAL Gtk4/Adw and asserts the popover's actual
child tree:

- immediately after construction the popover already holds the healthy row
  (it can never open blank, even before the first status refresh lands)
- after set_relay_status([...]) it holds one row per failing relay with the
  plain-language reason and that relay's last publish state
- the warning badge shows and the hover tooltip carries the count
- a later healthy refresh replaces the rows (no stale failures linger)

Runs standalone (NOT under the pytest suite: conftest mocks gi). Skips cleanly
with exit code 77 (meson "skip") when real GTK4/Adw or a display is
unavailable, so it is safe to register in meson unconditionally.

This harness is what caught the actual root cause: the shipped rebuild built
`Gtk.Clamp`, which does not exist in GTK4 at all (the widget is Adw.Clamp), so
every rebuild raised AttributeError and the panel stayed empty. fake gi answers
any attribute, so the mocked suite passed while the real app could never render
a single row.

Usage:  xvfb-run -a python3 tests/test_relay_popover_gtk_real.py
"""

import os
import sys
import types
import importlib.util
import tempfile

# Isolated user-data dir BEFORE any GLib use.
_TMPDIR = tempfile.mkdtemp(prefix="gnostr-relaypopover-test-")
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
    """Load one gnostr module by file path WITHOUT executing gnostr/__init__.py
    (which drags in client -> ecdsa, a dep the system GTK interpreter may not
    have)."""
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
    """Every Gtk.Label text in the subtree (GTK4 sibling walk)."""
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
    pop = sidebar.relay_popover

    # 1. Never blank: the popover has content before any status refresh.
    child = pop.get_child()
    assert child is not None, "popover has no child at construction (blank panel)"
    texts = _labels(child)
    assert texts, "popover child tree holds no labels at construction"
    assert "All relays connected" in texts, texts
    assert not sidebar.relay_badge.get_visible(), "warning badge visible while healthy"

    # 2. Failing relays: one row each, plain reason + last publish state.
    issues = [
        {
            "relay": "wss://flaky.example",
            "error": "Connection refused",
            "last_publish": "Note REJECTED",
        },
        {
            "relay": "Publishing",
            "error": "No sync server answered",
            "last_publish": "Note REJECTED",
        },
    ]
    sidebar.set_relay_status(issues)
    texts = _labels(pop.get_child())
    for want in (
        "wss://flaky.example",
        "Connection refused",
        "Last publish: Note REJECTED",
        "Publishing",
        "No sync server answered",
    ):
        assert want in texts, "missing %r in popover labels %r" % (want, texts)
    assert "All relays connected" not in texts, texts
    assert sidebar.relay_badge.get_visible(), "warning badge hidden while failing"
    tip = sidebar.relay_button.get_tooltip_text() or ""
    assert tip.startswith("2 relay problems"), tip

    # 3. Recovery: the rows are replaced, not appended.
    sidebar.set_relay_status([])
    texts = _labels(pop.get_child())
    assert texts == ["All relays connected"], texts
    assert not sidebar.relay_badge.get_visible()

    print("RELAY_POPOVER_GTK_REAL_PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
