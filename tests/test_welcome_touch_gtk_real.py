"""Real-GTK welcome-wizard persona harness (FLX1 report: persona options
'appear to be nonselectable' on the phone).

Verifies the W0 radio group actually selects: activating a radio must set
wizard.persona, exclusivity must hold, and each radio must be a full-width
touch target (the bare radio+label cluster was a tiny target on mobile).

Runs standalone (NOT under the pytest suite: conftest mocks gi).
Skips cleanly with exit code 77 when real GTK4/Adw or a display is
unavailable.

Usage:  xvfb-run -a python3 tests/test_welcome_touch_gtk_real.py
"""
import os
import sys
import tempfile

_TMPDIR = tempfile.mkdtemp(prefix="gnostr-welcome-touch-")
os.environ["XDG_DATA_HOME"] = os.path.join(_TMPDIR, "data")

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Gtk, Adw
except Exception as e:
    print("SKIP: real GTK4/Adw unavailable (%s)" % e)
    sys.exit(77)

if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    print("SKIP: no display (run under xvfb-run)")
    sys.exit(77)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.join(ROOT, "src") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "src"))

from gnostr.ui.welcome import WelcomeWizard, PERSONA_OPTIONS  # noqa: E402

app = Adw.Application(application_id="test.welcome.touch")


def fail(msg):
    print("FAIL: " + msg)
    app.quit()
    sys.exit(1)


def on_activate(application):
    wizard = WelcomeWizard(None)
    wizard.set_default_size(360, 640)
    wizard.present()

    pages = list(wizard.carousel)
    if len(pages) != 5:
        fail(f"expected 5 wizard pages, got {len(pages)}")
    # Swipe must be off: the carousel's capture-phase swipe gesture cancels
    # any touch that drifts (real fingers always drift) — FLX1 report.
    if wizard.carousel.get_interactive():
        fail("carousel must not be interactive (swipe steals taps from "
             "page controls)")
    # Every step after the first needs a Back button (swipe is gone).
    for idx, page in enumerate(pages[1:], start=1):
        labels = []
        stack = [page]
        while stack:
            w = stack.pop()
            if isinstance(w, Gtk.Button):
                labels.append(w.get_label())
            elif isinstance(w, Gtk.Box):
                stack.extend(w)
        if "Back" not in labels:
            fail(f"step {idx} has no Back button")

    # collect every CheckButton on the first (persona) page
    radios = []
    stack = [pages[0]]
    while stack:
        w = stack.pop()
        if isinstance(w, Gtk.CheckButton):
            radios.append(w)
        elif isinstance(w, Gtk.Box):
            stack.extend(w)
    if len(radios) != len(PERSONA_OPTIONS):
        fail(f"expected {len(PERSONA_OPTIONS)} persona radios, got {len(radios)}")
    for rb in radios:
        if rb.get_halign() != Gtk.Align.FILL:
            fail("persona radio is not a full-width touch target")
    if wizard.persona is not None:
        fail("persona should start unset")
    radios[1].activate()
    if wizard.persona != PERSONA_OPTIONS[1][0]:
        fail(f"activating radio 1 set persona to {wizard.persona!r}, "
             f"expected {PERSONA_OPTIONS[1][0]!r}")
    radios[0].activate()
    if wizard.persona != PERSONA_OPTIONS[0][0]:
        fail("radio group did not move the selection")
    if radios[1].get_active():
        fail("previous radio stayed active after selecting another")

    print("OK: persona radios are full-width, select on activate, and "
          "enforce exclusivity")
    app.quit()


app.connect("activate", on_activate)
sys.exit(app.run(None))
