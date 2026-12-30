#!/usr/bin/env python3
"""Real-GTK harness for ArticleComposeWindow (spec lfcompose-v1 S3).

The mocked suite cannot prove the close guard actually fires: conftest
turns Adw.Window into a Mock, so the class body never runs. This harness
constructs the REAL window under a real GTK 4.20+/Adw (xvfb) and asserts:
the empty window opens with its fields, the slug auto-fills from the real
EntryRow signal, empty body disables Save + Publish, a dirty close-request
presents the real Adw.AlertDialog guard (Keep keeps the window alive,
Discard destroys it), and DraftsPage carries the New Draft entry point
with the §2.2 local-key gate.

Same importlib stub-package trick as test_compose_gtk_real.py: importing
the real `gnostr` package runs __init__ -> main -> window.ui (a compiled
GResource absent outside an installed build).

Run standalone: xvfb-run -a /usr/bin/python3 tests/test_article_compose_gtk_real.py
On the Librem 5 run it inside the app flatpak (device system Adw predates
NavigationView): flatpak run --command=python3 --filesystem=host \
    tech.livingonlinux.gnostr ~/lab/gnostr/tests/test_article_compose_gtk_real.py
Set GNOTR_S3_HOLD=6 to keep a pristine empty window on screen for grim.
"""

import ctypes.util
import importlib
import os
import sys
import time
import traceback
from pathlib import Path
from types import ModuleType, SimpleNamespace

SRC = Path(__file__).resolve().parent.parent / "src" / "gnostr"

try:
    import gi
except ImportError:
    sys.exit(77)
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
try:
    from gi.repository import Adw, GLib, Gtk
except ImportError:
    sys.exit(77)
if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    sys.exit(77)
if not hasattr(Adw, "EntryRow"):
    sys.exit(77)

# ctypes.util.find_library misses libcrypto.so.3 on Fedora (ldconfig -p
# prints "(libc6-dev-i386)") — nip44 needs the real handle (same shim as
# test_longform_gtk_real.py).
if ctypes.util.find_library("crypto") is None:
    for _c in (
        "/usr/lib64/libcrypto.so.3",
        "/usr/lib64/libcrypto.so",
        "/usr/lib/x86_64-linux-gnu/libcrypto.so.3",
    ):
        if os.path.exists(_c):
            ctypes.util.find_library = lambda n, _c=_c: _c if n == "crypto" else None
            break

_pkg = ModuleType("gnostr")
_pkg.__path__ = [str(SRC)]
_pkg.__package__ = "gnostr"
sys.modules["gnostr"] = _pkg
_ui = ModuleType("gnostr.ui")
_ui.__path__ = [str(SRC / "ui")]
_ui.__package__ = "gnostr.ui"
sys.modules["gnostr.ui"] = _ui
_util = ModuleType("gnostr.util")
_util.__path__ = [str(SRC / "util")]
_util.__package__ = "gnostr.util"
sys.modules["gnostr.util"] = _util


def _load(mod_name, rel_path=None):
    """Normal import through the stub parent package (handles both plain
    modules and packages like zaps/ without running gnostr/__init__)."""
    return importlib.import_module(mod_name)


# article_compose's transitive surface (longform needs nip44 + nostr_utils;
# articles_page additionally needs goals/zaps/vocab/markup + util trio).
_load("gnostr.nostr_utils")
_load("gnostr.nip44")
_load("gnostr.markup")
_load("gnostr.uploader")
_load("gnostr.vocab")
_load("gnostr.zaps")
_load("gnostr.goals")
_load("gnostr.longform")
_load("gnostr.util.bididir")
_load("gnostr.util.blocks")
_load("gnostr.util.collapse")
_load("gnostr.ui.icons")
_load("gnostr.ui.compose_box")
article_compose = _load("gnostr.ui.article_compose")
articles_page = _load("gnostr.ui.articles_page")

FAILS = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILS.append(name)


def pump(ms=150):
    ctx = GLib.MainContext.default()
    deadline = time.time() + ms / 1000.0
    while time.time() < deadline:
        while ctx.pending():
            ctx.iteration(False)
        time.sleep(0.01)


# Inside the gnostr flatpak the D-Bus policy only allows owning the app's
# own bus name — pass GNOTR_S3_APPID=tech.livingonlinux.gnostr there.
app = Adw.Application(
    application_id=os.environ.get("GNOTR_S3_APPID", "ai.gnostr.ArticleComposeCheck")
)


class SpyDialog(Adw.AlertDialog):
    """Real dialog (present() works); captured so the harness can emit the
    response signal exactly as a button tap would."""

    made = []

    def __init__(self, **kw):
        super().__init__(**kw)
        SpyDialog.made.append(self)


class AdwProxy:
    """article_compose.Adw stand-in: real Adw for everything except the
    guard dialog, which is the spy subclass (construction-time widgets
    keep the real classes — the proxy only swaps AlertDialog)."""

    AlertDialog = SpyDialog

    def __getattr__(self, name):
        return getattr(Adw, name)


article_compose.Adw = AdwProxy()


def make_window(parent=None, **kw):
    if parent is None:
        parent = Gtk.Window()
        parent.client = None
    win = article_compose.ArticleComposeWindow(parent, **kw)
    win.present()
    pump()
    return win


def on_activate(application):
    try:
        run_checks()
    except Exception:
        traceback.print_exc()
        FAILS.append("harness exception")
    application.quit()


def run_checks():
    # --- empty window opens with the spec §5.1 shell ----------------------
    win = make_window()
    check("window mapped", win.get_mapped())
    # Adw.Window has set_default_size but no get_default_width (it is not a
    # Gtk.Window).
    req = win.get_size_request()
    check("min size 360x480", req.width == 360 and req.height == 480)
    # NB: set_default_size(720,640) is the contract, but a WM-less X11
    # (xvfb) falls back to a 640x480 surface — mutter/phosh honor it (the
    # device screenshot proves the real size). Only the size REQUEST is
    # assertable headless.
    check("window has a surface", win.get_surface() is not None)
    check("title New Article", win.get_title() == "New Article")
    check("modal + transient", win.get_modal() and win.get_transient_for() is not None)
    check(
        "rows live in GtkListBox (entryrow guard)",
        isinstance(win.title_row.get_parent(), Gtk.ListBox)
        and isinstance(win.slug_row.get_parent(), Gtk.ListBox)
        and isinstance(win.tags_row.get_parent(), Gtk.ListBox)
        and isinstance(win.cover_row.get_parent(), Gtk.ListBox),
    )
    check(
        "fields empty",
        win.title_row.get_text() == ""
        and win.slug_row.get_text() == ""
        and win.compose.get_text() == "",
    )
    check(
        "publish pill suggested-action NOT flat",
        "pill" in win.publish_btn.get_css_classes()
        and "suggested-action" in win.publish_btn.get_css_classes()
        and "flat" not in win.publish_btn.get_css_classes(),
    )
    check(
        "save draft ghost (flat, not suggested)",
        "flat" in win.save_btn.get_css_classes()
        and "suggested-action" not in win.save_btn.get_css_classes(),
    )
    check("preview toggle present", isinstance(win.preview_btn, Gtk.ToggleButton))
    check(
        "empty body disables Save + Publish (§6)",
        not win.save_btn.get_sensitive() and not win.publish_btn.get_sensitive(),
    )
    check("fresh window clean", win.is_dirty() is False)
    # NB: call the handler directly — emitting close-request with a False
    # return would actually close (destroy) the window mid-harness.
    check("clean close-request passes through", win._on_close_request() is False)

    # --- slug auto-fill through the real EntryRow signal --------------------
    win.title_row.set_text("Hello, World! Part 2")
    check(
        "slug auto-filled from title", win.slug_row.get_text() == "hello-world-part-2"
    )
    win.slug_row.set_text("my-own-slug")
    win.title_row.set_text("Different Title")
    check("slug decoupled after user edit", win.slug_row.get_text() == "my-own-slug")
    win.slug_row.set_text("Bad Slug!")
    check("invalid slug flags error class", "error" in win.slug_row.get_css_classes())
    win.slug_row.set_text("fine-slug")
    check(
        "valid slug clears error class", "error" not in win.slug_row.get_css_classes()
    )
    check("typing marks dirty", win.is_dirty() is True)

    if os.environ.get("GNOTR_S3_HOLD"):
        # Device screenshot window: a pristine empty window held on screen
        # while grim captures (spec S3 done-when: opens empty on device).
        win_hold = make_window()
        end = time.time() + float(os.environ["GNOTR_S3_HOLD"])
        while time.time() < end:
            pump(100)
        win_hold.destroy()

    # --- dirty close guard on the REAL dialog --------------------------------
    SpyDialog.made.clear()
    win.compose.set_text("work in progress")
    check(
        "body typing enables Save + Publish",
        win.save_btn.get_sensitive() and win.publish_btn.get_sensitive(),
    )
    blocked = win.emit("close-request")
    pump()
    check("dirty close-request blocked (returns True)", blocked is True)
    check(
        "guard dialog presented",
        len(SpyDialog.made) == 1 and SpyDialog.made[0].get_mapped(),
    )
    dlg = SpyDialog.made[-1]
    check(
        "guard heading + default response",
        dlg.get_heading() == "Discard changes?"
        and dlg.get_default_response() == "discard",
    )
    dlg.emit("response", "keep")
    pump()
    check("Keep editing keeps the window alive", win.get_realized())
    check("content survived the guard", win.compose.get_text() == "work in progress")

    win.emit("close-request")
    pump()
    dlg2 = SpyDialog.made[-1]
    dlg2.emit("response", "discard")
    pump()
    # Adw.Window.destroy() defers the "destroy" signal (close animation);
    # unrealization is the observable proof the discard went through.
    check("Discard closes the window", not win.get_realized())

    # --- mark_saved resets the guard on a fresh window -----------------------
    win3 = make_window()
    win3.compose.set_text("saved content")
    win3.mark_saved("a" * 64)
    check(
        "mark_saved clears dirty + chains wrap id",
        win3.is_dirty() is False and win3.edited_wrap_id == "a" * 64,
    )
    check("clean after mark_saved closes freely", win3._on_close_request() is False)
    win3.destroy()

    # --- prefill (S5 Edit path) never reads as dirty --------------------------
    win4 = make_window(
        title="Prefilled",
        slug="prefilled",
        body="draft body",
        tags=["nostr", "linux"],
        edited_wrap_id="b" * 64,
    )
    check(
        "prefill clean + Edit Draft title",
        win4.is_dirty() is False and win4.get_title() == "Edit Draft",
    )
    check(
        "prefill fields land",
        win4.title_row.get_text() == "Prefilled"
        and win4.tags_row.get_text() == "nostr, linux"
        and win4.compose.get_text() == "draft body",
    )
    win4.destroy()

    # --- DraftsPage entry point + §2.2 local-key gate --------------------------
    def fake_main(privkey):
        mw = Gtk.Window()
        mw.client = SimpleNamespace(
            fetch_drafts=lambda cb: cb([], {}),
            has_local_key=lambda: bool(privkey),
        )
        mw.db = None
        mw.add_toast = lambda *a, **k: None
        return mw

    mw_local = fake_main("aa" * 32)
    page = articles_page.DraftsPage(mw_local)
    check(
        "New Draft button beside Refresh (local key)",
        page.btn_new_draft.get_label() == "New Draft"
        and page.btn_new_draft.get_visible(),
    )

    mw_bunker = fake_main(None)
    page_b = articles_page.DraftsPage(mw_bunker)
    check(
        "New Draft hidden under Bunker (§2.2 gate)",
        not page_b.btn_new_draft.get_visible(),
    )

    # clicking New Draft opens a real ArticleComposeWindow
    holder = []
    real_cls = article_compose.ArticleComposeWindow

    class WatchWindow(real_cls):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            holder.append(self)

    article_compose.ArticleComposeWindow = WatchWindow
    page._on_new_draft(None)
    pump()
    check(
        "New Draft click opens the compose window",
        len(holder) == 1 and holder[0].get_mapped(),
    )
    if holder:
        holder[0].destroy()
    article_compose.ArticleComposeWindow = real_cls


app.connect("activate", on_activate)
code = app.run([])
sys.exit(1 if FAILS or code else 0)
