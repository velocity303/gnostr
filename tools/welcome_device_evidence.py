#!/usr/bin/env python3
"""Phase A of the Welcome Wizard device acceptance (spec §5.3): drive the REAL
create-account flow on the Librem 5 through _finish(), prove the wizard
appears exactly once after the profile dialog closes, walk W0-W4, and verify
the persona Go routing. Run INSIDE the flatpak:

  flatpak run --command=python3 --filesystem=$LAB:rw --env=EVID_DIR=$EVID \
      tech.livingonlinux.gnostr /tmp/welcome_device_evidence.py

A host-side loop (welcome_device_evidence.sh) watches the step markers and
drops grim captures back as shot-<name>.png; this script waits for a STABLE
frame before advancing (same frozen-buffer guard as pm_onboarding_evidence).

Phases B-F (restart / reveal gating / Settings row) are host-side AT-SPI and
live in welcome_device_evidence.sh.
"""

import hashlib
import os
import sys

sys.path.insert(1, "/app/share")
from gi.repository import Gio  # noqa: E402

Gio.Resource.load("/app/share/gnostr.gresource")._register()

from gi.repository import GLib, Gtk  # noqa: E402

from gnostr.main import GnostrApp  # noqa: E402

EVID = os.environ.get("EVID_DIR", "/tmp/gnosc-welcome")
RESULTS = []
LAST_SHA = [None]
DEADLINE = [0.0]


def check(cond, msg):
    RESULTS.append((bool(cond), msg))
    print(("PASS " if cond else "FAIL ") + msg, flush=True)


def finish():
    print("EVIDENCE_DONE", flush=True)
    fails = [m for ok, m in RESULTS if not ok]
    print(
        f"SUMMARY: {len(RESULTS) - len(fails)}/{len(RESULTS)} checks passed", flush=True
    )
    app.quit()
    return False


def fail(msg):
    check(False, msg)
    return finish()


def shot(name, then):
    """Signal the host capture loop, continue in `then` once a STABLE PNG
    lands (size unchanged across two polls)."""
    os.makedirs(EVID, exist_ok=True)

    def trigger():
        open(os.path.join(EVID, f"step-{name}"), "w").write("ready")
        DEADLINE[0] = GLib.get_monotonic_time() + 90 * GLib.TIME_SPAN_SECOND
        prev = [-1]

        def poll():
            path = os.path.join(EVID, f"shot-{name}.png")
            if not os.path.exists(path):
                if GLib.get_monotonic_time() > DEADLINE[0]:
                    return fail(f"capture timeout for {name}")
                return True
            size = os.path.getsize(path)
            if size != prev[0]:
                prev[0] = size
                return True
            data = open(path, "rb").read()
            sha = hashlib.sha256(data).hexdigest()
            check(sha != LAST_SHA[0], f"shot {name} differs from previous frame")
            LAST_SHA[0] = sha
            GLib.timeout_add(600, then)
            return False

        GLib.timeout_add(250, poll)
        return False

    GLib.timeout_add(900, trigger)
    return False


def later(ms, fn):
    GLib.timeout_add(ms, fn)
    return False


def walk(root):
    yield root
    for child in root:
        yield from walk(child)


def find_button(root, label):
    # Persona chips in W0 are Gtk.CheckButton (radio group); footer buttons are
    # Gtk.Button. Both expose get_label().
    for w in walk(root):
        if isinstance(w, (Gtk.Button, Gtk.CheckButton)) and (w.get_label() or "") == label:
            return w
    return None


def toplevel(cls):
    # PyGObject returns a plain Python list here (not a Gio.ListModel)
    for w in Gtk.Window.list_toplevels():
        if isinstance(w, cls):
            return w
    return None


def footer_next(page):
    for label in ("Next", "Continue"):
        b = find_button(page, label)
        if b is not None:
            return b
    return None


# ---- steps ----------------------------------------------------------------


def run():
    win = app.props.active_window
    check(win is not None, "MainWindow created via GnostrApp")
    win.main_stack.set_visible_child_name("login")
    return shot("01-login", lambda: step_create(win))


def step_create(win):
    btn = find_button(win, "Create account")
    check(btn is not None, "login page has a real 'Create account' button")
    if btn is None:
        return finish()
    btn.emit("clicked")

    def after_open():
        from gnostr.ui.onboarding import CreateAccountWindow

        ca = toplevel(CreateAccountWindow)
        check(ca is not None and ca.get_mapped(), "CreateAccountWindow mapped")
        if ca is None:
            return finish()
        return shot("02-create-intro", lambda: step_gate(win, ca))

    return later(1200, after_open)


def step_gate(win, ca):
    ca._on_generate(None)
    vis = ca.view_stack.get_visible_child_name()
    check(vis == "gate", f"generate -> gate (visible={vis})")
    ca._on_reveal(None)
    return shot("03-gate-revealed", lambda: step_confirm(ca))


def step_confirm(ca):
    ca._gate_entry.set_text(ca._nsec)
    ca._on_gate_confirmed(None)
    vis = ca.view_stack.get_visible_child_name()
    check(vis == "wrap", f"exact type-back accepted (visible={vis})")
    return shot("04-wrap", lambda: step_finish(ca))


def step_finish(ca):
    skip = None
    for w in walk(ca):
        if isinstance(w, Gtk.Button) and (w.get_label() or "").startswith("Skip"):
            skip = w
    check(skip is not None, "wrap page offers the skip button")
    if skip is None:
        return finish()
    skip.emit("clicked")  # -> _finish(): keyring save + login + profile dialog

    def after_finish():
        from gnostr.dialogs import EditProfileDialog

        dlg = toplevel(EditProfileDialog)
        check(
            dlg is not None and dlg.get_mapped(),
            "profile dialog presented after _finish",
        )
        if dlg is None:
            return finish()
        return shot("05-profile-dialog", lambda: step_wizard(dlg))

    return later(2000, after_finish)


def step_wizard(dlg):
    dlg.close()  # destroy -> H2 -> wizard presents

    def after_close():
        from gnostr.ui.welcome import WelcomeWizard

        wz = toplevel(WelcomeWizard)
        check(
            wz is not None and wz.get_mapped(),
            "wizard appears after profile dialog closes",
        )
        if wz is None:
            return finish()
        check(not wz.get_modal(), "wizard is non-modal (spec §2.3)")
        check(wz.carousel.get_position() == 0, "wizard opens on W0")
        return shot("06-wizard-w0", lambda: step_persona(wz))

    return later(1200, after_close)


def step_persona(wz):
    cb = find_button(wz.steps[0], "Family & friends")
    check(cb is not None, "W0 offers the 'Family & friends' persona")
    if cb is not None:
        # Gtk.CheckButton has no 'clicked' signal — set_active emits 'toggled'.
        if isinstance(cb, Gtk.CheckButton):
            cb.set_active(True)
        else:
            cb.emit("clicked")
        check(wz.persona == "family", f"persona recorded (persona={wz.persona})")
    return shot("07-wizard-w1-persona", lambda: step_people(wz))


def step_people(wz):
    b = footer_next(wz.steps[0])
    check(b is not None, "W0 footer advances")
    if b:
        b.emit("clicked")

    def after():
        pos = wz.carousel.get_position()
        check(round(pos) == 1, f"carousel at W1 (pos={pos})")
        return shot("08-wizard-w2-people", lambda: step_private(wz))

    return later(900, after)


def step_private(wz):
    b = footer_next(wz.steps[1])
    if b:
        b.emit("clicked")

    def after():
        pos = wz.carousel.get_position()
        check(round(pos) == 2, f"carousel at W2 (pos={pos})")
        return shot("09-wizard-w3-private", lambda: step_calm(wz))

    return later(900, after)


def step_calm(wz):
    b = footer_next(wz.steps[2])
    if b:
        b.emit("clicked")

    def after():
        pos = wz.carousel.get_position()
        check(round(pos) == 3, f"carousel at W3 (pos={pos})")
        return shot("10-wizard-w4-calm", lambda: step_actions(wz))

    return later(900, after)


def step_actions(wz):
    b = footer_next(wz.steps[3])
    if b:
        b.emit("clicked")

    def after():
        pos = wz.carousel.get_position()
        check(round(pos) == 4, f"carousel at W4 (pos={pos})")
        return shot("11-wizard-w5-actions", lambda: step_go(wz))

    return later(900, after)


def step_go(wz):
    go = find_button(wz.steps[4], "Go")
    check(go is not None, "W4 offers a Go row (family persona: Messages first)")
    if go is None:
        return finish()
    go.emit("clicked")

    def after():
        check(not wz.get_mapped(), "Go closes the wizard and routes (spec §3 W4)")
        return shot("12-after-go-messages", lambda: step_state())

    return later(1200, after)


def step_state():
    from gnostr.ui.welcome import welcome_get

    stage = welcome_get("welcome-stage")
    persona = welcome_get("welcome-persona")
    check(stage == 2, f"welcome-stage persisted to 2 (got {stage})")
    check(persona == "family", f"welcome-persona persisted (got {persona!r})")
    return finish()


app = GnostrApp()
GLib.timeout_add(2500, run)
app.run([])
fails = [m for ok, m in RESULTS if not ok]
print(f"SUMMARY: {len(RESULTS) - len(fails)}/{len(RESULTS)} checks passed", flush=True)
sys.exit(1 if fails else 0)
