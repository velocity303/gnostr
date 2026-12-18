"""Real-GTK harness for the GNOSTR-EVI "Explain this event" inspector.

Constructs the real EventExplainDialog under a real Gtk.Application on a
real display (xvfb), with a known-good signed event and a tampered one, and
walks the real widget tree: the verdict sentence, vocab-decoded kind, signer
row, posted-at row, the Details expander (per-check lines + decoded tags +
raw JSON) must all be present. Also renders the dialog to PNG so the PR can
show the real desktop appearance.

Runs standalone (NOT under the pytest suite: conftest mocks gi).
Skips cleanly with exit code 77 (meson "skip") when real GTK4/Adw, ecdsa or
a display is unavailable.

Usage:  xvfb-run -a python3 tests/test_event_explain_gtk_real.py [outdir]
"""

import os
import sys
import tempfile

_TMPDIR = tempfile.mkdtemp(prefix="gnostr-evi-test-")
os.environ["XDG_DATA_HOME"] = os.path.join(_TMPDIR, "data")

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, GLib, Gtk
except Exception as e:
    print("SKIP: real GTK4/Adw unavailable (%s)" % e)
    sys.exit(77)

if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    print("SKIP: no display (run under xvfb-run)")
    sys.exit(77)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src", "gnostr")
sys.path.insert(0, os.path.join(ROOT, "src"))
OUTDIR = sys.argv[1] if len(sys.argv) > 1 else ""

try:
    import json
    import types

    # Stub the gnostr package tree (never run its __init__ — outside an
    # installed build the window.ui GResource is absent and importing the
    # real package explodes; same trick as test_compose_gtk_real).
    for _name, _path in (
        ("gnostr", SRC),
        ("gnostr.ui", os.path.join(SRC, "ui")),
        ("gnostr.zaps", os.path.join(SRC, "zaps")),
    ):
        _m = types.ModuleType(_name)
        _m.__path__ = [_path]
        sys.modules[_name] = _m

    import ecdsa  # noqa: F401  (needed by sign_event; absent in some SDK pythons)

    from gnostr.event_explain import explain_event
    from gnostr.nostr_utils import sign_event
    from gnostr.ui.event_explain_dialog import EventExplainDialog
except Exception as e:
    print("SKIP: gnostr modules/ecdsa unavailable (%s)" % e)
    sys.exit(77)

FIXTURES = os.path.join(ROOT, "tests", "fixtures")
with open(os.path.join(FIXTURES, "zap_test_vectors.json")) as f:
    KEYS = json.load(f)["keys"]
PUB, SEC = KEYS["sender_pub"], KEYS["sender_sec"]


def make_event(content="Explain this event test vector"):
    ev = {
        "pubkey": PUB,
        "created_at": 1700000000,
        "kind": 1,
        "tags": [["e", "a" * 64], ["p", "b" * 64]],
        "content": content,
    }
    return sign_event(ev, SEC)


class FakeDb:
    def get_profile(self, pubkey):
        return {"name": "Vector Person", "display_name": "Vector Person"}


class FakeParent:
    db = FakeDb()

    def add_toast(self, toast):
        pass


def collect_labels(widget, out):
    if isinstance(widget, Gtk.Label):
        out.append(widget.get_text() or "")
    if isinstance(widget, Gtk.Expander):
        out.append("[EXPANDER:%s]" % widget.get_label())
    child = widget.get_first_child() if hasattr(widget, "get_first_child") else None
    while child is not None:
        collect_labels(child, out)
        child = child.get_next_sibling()


def find_expander(widget):
    if isinstance(widget, Gtk.Expander):
        return widget
    child = widget.get_first_child() if hasattr(widget, "get_first_child") else None
    while child is not None:
        found = find_expander(child)
        if found is not None:
            return found
        child = child.get_next_sibling()
    return None


def run_dialog(app, event, tag):
    dialog = EventExplainDialog(FakeParent(), event)
    dialog.present()
    # Pump the default context non-blocking until the dialog maps (a blocking
    # iteration here would hang when nothing else is queued). Bounded so a
    # broken present() surfaces as a FAIL, never a hang.
    for _ in range(400):
        if dialog.get_mapped():
            break
        GLib.MainContext.default().iteration(False)
    if not dialog.get_mapped():
        print("FAIL: dialog never mapped on the display")
        sys.exit(1)
    # A collapsed Gtk.Expander never realizes its child — open the drawer so
    # the harness (and the screenshot) sees the detail lines + raw JSON.
    exp = find_expander(dialog)
    if exp is None:
        print("FAIL: no Details expander in the dialog tree")
        sys.exit(1)
    exp.set_expanded(True)
    for _ in range(50):
        GLib.MainContext.default().iteration(False)
    labels = []
    collect_labels(dialog, labels)
    text = "\n".join(labels)
    return dialog, text


def grab(png):
    # This gi build doesn't expose Gtk.Widget.snapshot; xvfb + ImageMagick's
    # import is the house fallback for harness screenshots.
    import subprocess

    r = subprocess.run(["import", "-window", "root", png], capture_output=True)
    if r.returncode == 0 and os.path.exists(png):
        print("SHOT: %s" % png)


def main():
    app = Adw.Application(application_id="tech.livingonlinux.gnostr.evi.test")
    app.register()

    good = make_event()
    tampered = make_event()
    tampered["content"] = "content rewritten after signing"
    assert explain_event(good)["id_ok"], "fixture event must self-verify"

    # friendly mode run
    os.environ["GNOSTR_VOCAB"] = "friendly"
    dlg, text = run_dialog(app, good, "friendly")
    assert "checks out" in text, text
    assert "Text post" in text, text
    assert "Vector Person" in text, text
    assert "Posted " in text, text
    assert "[EXPANDER:Details]" in text, text
    assert "Related post" in text and "Author mention" in text, text
    assert '"sig"' in text, text  # raw JSON visible in the drawer tree
    assert "npub1" in text, text  # parenthetical in friendly signer row
    print(
        "PASS: good event dialog (friendly) renders verdict/kind/signer/"
        "details/raw JSON"
    )

    if OUTDIR:
        grab(os.path.join(OUTDIR, "explain_friendly.png"))

    dlg.close()
    for _ in range(400):
        if not dlg.get_mapped():
            break
        GLib.MainContext.default().iteration(False)

    # technical mode + tampered event
    os.environ["GNOSTR_VOCAB"] = "technical"
    dlg2, text2 = run_dialog(app, tampered, "technical")
    assert "no longer matches" in text2, text2
    assert "kind 1 (short text note)" in text2, text2
    assert "differs" in text2, text2
    assert "invalid" in text2, text2
    assert "Vector Person" in text2, text2
    print(
        "PASS: tampered event dialog (technical) renders bad-id verdict "
        "with differs/invalid detail lines"
    )
    if OUTDIR:
        grab(os.path.join(OUTDIR, "explain_tampered.png"))
    dlg2.close()

    app.quit()
    print("PASS: all assertions (GNOSTR-EVI dialog harness)")
    return 0


rc = main()
sys.exit(rc)
