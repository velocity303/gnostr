#!/usr/bin/env python3
"""GNOSTR-EVI device evidence driver (runs INSIDE the gnostr flatpak on the
Librem 5 rig — real gi/GTK4/Adw on the real 720px panel).

Builds the real PostWidget feed card, drives the production card action menu
(long-press entry point = _on_card_long_press, same method the GestureLongPress
handler calls), activates the production "card.explain" menu action, and
opens the real EventExplainDialog for a known-good signed event and a
tampered one. Writes marker files the host grim loop photographs.

Not a test — evidence capture. Assertions print to stdout; frames are named
by the host loop. Exit 0 = every assertion passed.

Usage (inside flatpak):  python3 tools/evi_device_evidence.py <outdir>
Env: GNOSTR_TREE = checkout root of the feature branch on the device.
"""

import ast
import json
import os
import sys
import time
import types

ROOT = os.environ.get("GNOSTR_TREE", "/home/purism/lab/evi-tree")
SRC = os.path.join(ROOT, "src", "gnostr")
sys.path.insert(0, os.path.join(ROOT, "src"))

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")  # unversioned Gdk import loads the wrong typelib
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

# Stub the gnostr package tree (never run its __init__ — outside an installed
# build the window.ui GResource is absent; same trick as test_compose_gtk_real).
for _name, _path in (
    ("gnostr", SRC),
    ("gnostr.ui", os.path.join(SRC, "ui")),
    ("gnostr.zaps", os.path.join(SRC, "zaps")),
):
    _m = types.ModuleType(_name)
    _m.__path__ = [_path]
    sys.modules[_name] = _m

import ecdsa  # noqa: F401,E402  (needed by sign_event; proves the runtime dep)

from gnostr import vocab  # noqa: E402
from gnostr.nostr_utils import sign_event  # noqa: E402
from gnostr.ui import event_explain_dialog as eed_mod  # noqa: E402
from gnostr.ui.post_widget import PostWidget  # noqa: E402

OUT = sys.argv[1]
RESULTS = []
T0 = time.monotonic()


def P(tag, msg):
    line = "%-7s %6.2fs  %s" % (tag, time.monotonic() - T0, msg)
    print(line, flush=True)
    RESULTS.append(line)


def marker(name):
    open(os.path.join(OUT, name), "w").write("ok")
    P("MARK", name)


def fail(msg):
    P("FAIL", msg)
    with open(os.path.join(OUT, "evidence.log"), "w") as f:
        f.write("\n".join(RESULTS) + "\n")
    sys.exit(1)


# --- fixture events (same known-good keys as the tier-1/tier-2 vectors) ----
with open(os.path.join(ROOT, "tests", "fixtures", "zap_test_vectors.json")) as f:
    KEYS = json.load(f)["keys"]
PUB, SEC = KEYS["sender_pub"], KEYS["sender_sec"]


def make_event(content):
    ev = {
        "pubkey": PUB,
        "created_at": 1700000000,
        "kind": 1,
        "tags": [["e", "a" * 64], ["p", "b" * 64]],
        "content": content,
    }
    return sign_event(ev, SEC)


GOOD = make_event("GNOSTR-EVI phone evidence: this post verifies locally.")
TAMPERED = make_event("signed content")
TAMPERED["content"] = "content rewritten after signing"

# --- fake main_window (dialog/toast surface the card needs) -----------------


class FakeDb:
    def get_event_by_id(self, _event_id):
        return GOOD

    def get_profile(self, _pubkey):
        return {"name": "Vector Person", "display_name": "Vector Person"}


class FakeClient:
    """Minimal client surface PostWidget touches (profile fetch on unknown
    authors, footer actions when logged in). No network here — the fixture
    author resolves from FakeDb so fetch_profile is never needed."""

    def fetch_profile(self, _pubkey):
        P("INFO", "client.fetch_profile called (stubbed)")

    def publish_reaction(self, *a, **k):
        P("INFO", "client.publish_reaction called (stubbed)")


class FakeMain:
    """The attributes MainWindow exposes to PostWidget: db, client, pub_key,
    event_widgets, add_toast, show_profile/show_thread/trust_reveal. pub_key
    stays None so the footer buttons stay unwired, as in a logged-out window."""

    db = FakeDb()
    client = FakeClient()
    pub_key = None
    event_widgets = {}

    def add_toast(self, toast):
        P("TOAST", toast.get_title())

    def show_profile(self, _pk):
        pass

    def show_thread(self, *a, **k):
        pass

    def trust_reveal(self, _pk):
        pass


# --- app CSS via AST extraction (feed card look without running main.py) ---


def load_app_css():
    src_text = open(os.path.join(SRC, "main.py")).read()
    tree = ast.parse(src_text)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "load_from_string"
            and node.args
        ):
            try:
                css = ast.literal_eval(node.args[0])
            except ValueError:
                continue
            if isinstance(css, str) and len(css) > 100:
                provider = Gtk.CssProvider()
                provider.load_from_string(css)
                Gtk.StyleContext.add_provider_for_display(
                    Gdk_Display(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
                )
                P("INFO", "loaded main.py CSS via AST (%d chars)" % len(css))
                return
    P("INFO", "main.py CSS not extractable; stock Adw theme")


def Gdk_Display():
    from gi.repository import Gdk

    return Gdk.Display.get_default()


def walk(widget, cls):
    out = []
    if isinstance(widget, cls):
        out.append(widget)
    child = widget.get_first_child()
    while child is not None:
        out.extend(walk(child, cls))
        child = child.get_next_sibling()
    return out


def pump(n):
    """Drain the default context with a small real-time gap per iteration —
    GTK4 maps popovers on the next compositor frame, so a tight non-blocking
    loop finishes before the frame callback ever lands."""
    ctx = GLib.MainContext.default()
    for _ in range(n):
        ctx.iteration(False)
        time.sleep(0.01)


def main():
    os.environ["GNOSTR_VOCAB"] = "friendly"
    app = Adw.Application(application_id="tech.livingonlinux.gnostr.evi.device")
    app.register()
    load_app_css()

    win = Adw.ApplicationWindow(application=app)
    toolbar = Adw.ToolbarView()
    toolbar.add_top_bar(Adw.HeaderBar())
    post = PostWidget(
        FakeMain(),
        PUB,
        GOOD["content"],
        GOOD["id"],
        tags=GOOD["tags"],
        created_at=GOOD["created_at"],
    )
    scrolled = Gtk.ScrolledWindow()
    scrolled.set_child(post)
    toolbar.set_content(scrolled)
    win.set_content(toolbar)
    win.set_default_size(680, 900)
    win.present()
    for _ in range(400):
        if win.get_mapped():
            break
        pump(1)
    if not win.get_mapped():
        fail("window never mapped on the device display")
    P("PASS", "feed card window mapped (PostWidget real, phone panel)")

    # Spy on the dialog class BEFORE the card's explain action runs;
    # post._open_event_explainer imports the name from the module at call
    # time, so rebinding the module attribute captures the real instance.
    dialogs = []
    real_cls = eed_mod.EventExplainDialog

    class Spy(real_cls):
        def __init__(self, parent, event):
            super().__init__(parent, event)
            dialogs.append(self)

    eed_mod.EventExplainDialog = Spy

    # --- step 1: production long-press entry point -> action menu ----------
    # Runs under app.run(): a popover maps on the next compositor frame, which
    # only arrives once the real main loop is driving the frame clock.
    def step1():
        post._on_card_long_press(220, 240)
        GLib.timeout_add(1200, step1b)
        return False

    def step1b():
        if not post._card_menu.get_mapped():
            fail("card menu did not map on the device display")
        model = post._card_menu.get_menu_model()
        items = []
        for i in range(model.get_n_items()):
            v = model.get_item_attribute_value(i, "label", None)
            items.append(v.get_string() if v is not None else "?")
        if len(items) != 2 or "Explain this event" not in items:
            fail("card menu items unexpected: %r" % (items,))
        P("PASS", "card menu items: %r (copy stays one tap deep)" % (items,))
        marker("m1_menu")
        GLib.timeout_add(1000, step2)
        return False

    def step2():
        # --- step 2: tap the real menu action, exactly as the popover would
        if not post.activate_action("card.explain", None):
            fail("card.explain action not activatable")
        for _ in range(400):
            if dialogs:
                break
            pump(1)
        dlg = dialogs[0] if dialogs else None
        if dlg is None:
            fail("no EventExplainDialog created")
        for _ in range(400):
            if dlg.get_mapped():
                break
            pump(1)
        if not dlg.get_mapped():
            fail("inspector dialog never mapped on the device display")
        P("PASS", "inspector dialog mapped via real menu action (friendly mode)")
        marker("m2_dialog")

        def step3():
            expanders = walk(dlg, Gtk.Expander)
            if not expanders:
                fail("no Details expander in the real dialog tree")
            expanders[0].set_expanded(True)
            pump(40)
            buttons = walk(dlg, Gtk.Button)
            heights = [b.get_size_request()[1] for b in buttons]
            # Match the button by the mode-appropriate vocab label (friendly
            # mode calls it "Copy post data", technical "Copy event JSON").
            copy_label = vocab.text("copy_event_json_item")
            copy_btns = [b for b in buttons if (b.get_label() or "") == copy_label]
            if not copy_btns:
                fail(
                    "copy button %r missing from the drawer (labels: %r)"
                    % (copy_label, [b.get_label() for b in buttons])
                )
            h = copy_btns[0].get_size_request()[1]
            if h < 44:
                fail("copy-JSON touch floor below 44px: %d" % h)
            P(
                "PASS",
                "Details drawer open; copy-JSON button height_request=%d "
                "(44px touch floor honored); buttons in dialog: %d, "
                "size requests: %r" % (h, len(buttons), heights),
            )
            labels = "\n".join(l.get_text() or "" for l in walk(dlg, Gtk.Label))
            for needle in ("checks out", "Text post", "Vector Person", '"sig"'):
                if needle not in labels:
                    fail("dialog label tree missing %r" % needle)
            P("PASS", "friendly verdict/kind/signer/raw-JSON strings present")
            marker("m3_details")

            def step4():
                dlg.close()
                pump(50)
                # --- step 4: tampered verdict on the phone (technical mode)
                os.environ["GNOSTR_VOCAB"] = "technical"
                tampered_dlg = Spy(FakeMain(), TAMPERED)
                tampered_dlg.present()
                for _ in range(400):
                    if tampered_dlg.get_mapped():
                        break
                    pump(1)
                exp = walk(tampered_dlg, Gtk.Expander)
                if exp:
                    exp[0].set_expanded(True)
                pump(40)
                labels2 = "\n".join(
                    l.get_text() or "" for l in walk(tampered_dlg, Gtk.Label)
                )
                for needle in ("no longer matches", "differs", "invalid"):
                    if needle not in labels2:
                        fail("tampered dialog missing %r" % needle)
                P("PASS", "tampered event shows bad-id verdict on device (technical)")
                marker("m4_tampered")

                def step5():
                    tampered_dlg.close()
                    pump(30)
                    with open(os.path.join(OUT, "evidence.log"), "w") as f:
                        f.write("\n".join(RESULTS) + "\nDEVICE_PASS\n")
                    P("DONE", "all device assertions passed")
                    marker("m5_done")
                    app.quit()
                    return False

                GLib.timeout_add(2500, step5)
                return False

            GLib.timeout_add(2500, step4)
            return False

        GLib.timeout_add(2500, step3)
        return False

    GLib.timeout_add(1500, step1)
    app.run()
    return 0


sys.exit(main())
