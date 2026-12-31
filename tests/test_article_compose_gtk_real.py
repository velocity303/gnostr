#!/usr/bin/env python3
"""Real-GTK harness for ArticleComposeWindow (spec lfcompose-v1 S3 + S4).

The mocked suite cannot prove the close guard actually fires: conftest
turns Adw.Window into a Mock, so the class body never runs. This harness
constructs the REAL window under a real GTK 4.20+/Adw (xvfb) and asserts:
the empty window opens with its fields, the slug auto-fills from the real
EntryRow signal, empty body disables Save + Publish, a dirty close-request
presents the real Adw.AlertDialog guard (Keep keeps the window alive,
Discard destroys it), and DraftsPage carries the New Draft entry point
with the §2.2 local-key gate. S4 adds the REAL click paths: Save Draft
click -> UNSIGNED NIP-44 wrap handed to the client -> the wrap decrypts
through real parse_draft_event -> a real DraftsPage row; Publish click ->
chained wrap id + window close + main-window toast; failure keeps the
window open with content intact (spec §5.5 / §2.5).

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


# AdwToastOverlay is a FINAL GObject type (no Python subclass allowed), so
# the S4 toast spy patches the class method instead: real toasts still
# render; titles are recorded per overlay instance.
_REAL_TOAST_ADD = Adw.ToastOverlay.add_toast
TOAST_LOG = {}


def _spy_add_toast(self, toast):
    TOAST_LOG.setdefault(id(self), []).append(toast.get_title())
    return _REAL_TOAST_ADD(self, toast)


Adw.ToastOverlay.add_toast = _spy_add_toast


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
    check(
        "New Draft gating tooltip (§2.2)",
        page_b.btn_new_draft.get_tooltip_text()
        == "Drafts need a local key — publishing still works",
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

    # --- S4: Save Draft click on the REAL widgets -> real Drafts row --------
    # (spec §5.5 + done-when "save -> row appears in Drafts list"). The fake
    # client stands for the signing funnel only: it records the hand-off
    # (unsigned? V7), then signs IN PLACE exactly like client._sign does —
    # everything downstream is the real code path (wrap builders, NIP-44,
    # parse_draft_event, DraftsPage row rendering).
    nostr_utils = _load("gnostr.nostr_utils")
    longform = _load("gnostr.longform")
    priv = "11" * 32
    pub = nostr_utils.get_public_key(priv)

    class FakeClient:
        def __init__(self, save_ok=True, publish_ok=True):
            self.my_privkey = priv
            self.my_pubkey = pub
            self.save_ok = save_ok
            self.publish_ok = publish_ok
            self.saved = []  # (event, old_wrap_id, unsigned_at_handoff)
            self.published = []  # (event, wrap_id, unsigned_at_handoff)

        def has_local_key(self):
            return bool(self.my_privkey)

        def save_draft(self, event, old_wrap_id=""):
            self.saved.append((event, old_wrap_id, "sig" not in event))
            if self.save_ok:
                nostr_utils.sign_event(event, self.my_privkey)
            return self.save_ok

        def publish_draft_article(self, event, wrap_id=""):
            self.published.append((event, wrap_id, "sig" not in event))
            if self.publish_ok:
                nostr_utils.sign_event(event, self.my_privkey)
            return self.publish_ok

    def compose_main(client):
        mw = Gtk.Window()
        mw.client = client
        mw.uploader = None
        mw.db = None
        return mw

    client = FakeClient()
    main_toasts = []
    refreshes = []
    mw4 = compose_main(client)
    mw4.add_toast = lambda t: main_toasts.append(t.get_title())
    win5 = make_window(
        parent=mw4,
        on_saved=lambda: refreshes.append("saved"),
        on_published=lambda: refreshes.append("published"),
    )
    check(
        "S4 overlay is the window's own ToastOverlay",
        isinstance(win5._toast_overlay, Adw.ToastOverlay),
    )
    win5.title_row.set_text("Real Harness Draft")
    win5.compose.set_text("one two three four five")
    pump()
    win5.save_btn.emit("clicked")
    pump()
    wrap, old_id, unsigned = client.saved[0]
    check(
        "Save click hands UNSIGNED kind-31234 wrap (V7)",
        unsigned
        and wrap["kind"] == 31234
        and old_id == ""
        and wrap["content"] != "one two three four five",  # NIP-44 ct
    )
    check(
        "save toast on the compose window's own overlay",
        TOAST_LOG.get(id(win5._toast_overlay), []) == ["Draft saved"],
    )
    check(
        "save keeps window open, clean, chains the signed wrap id",
        win5.get_mapped()
        and win5.is_dirty() is False
        and win5.edited_wrap_id == wrap.get("id", "")
        and len(win5.edited_wrap_id) == 64,
    )
    check("on_saved refresh hook fired", refreshes == ["saved"])

    def fake_fetch(callback, _on_err=None):
        # Same fan-out shape the real client delivers: already-parsed
        # DraftEntry objects. Decryption goes through the REAL
        # parse_draft_event on the wrap the save produced; DraftsPage then
        # renders it with its own real code.
        entry = longform.parse_draft_event(
            dict(wrap), privkey_hex=priv, self_pubkey_hex=pub
        )
        callback([entry], {})

    mw4.client.fetch_drafts = fake_fetch
    drafts_page = articles_page.DraftsPage(mw4)
    drafts_page._fetch()
    pump()
    titles = []
    row = drafts_page.list_box.get_first_child()
    while row is not None:
        if isinstance(row, Adw.ActionRow):
            titles.append(row.get_title())
        row = row.get_next_sibling()
    check(
        "saved draft appears as a real Drafts row after refresh",
        titles == ["Real Harness Draft"],
    )

    # --- S5: row Edit button -> prefilled compose window -----------------
    def buttons_by_label(root):
        out = {}
        stack = [root]
        while stack:
            w = stack.pop()
            child = w.get_first_child()
            while child is not None:
                if isinstance(child, Gtk.Button):
                    out.setdefault(child.get_label(), []).append(child)
                stack.append(child)
                child = child.get_next_sibling()
        return out

    row0 = drafts_page.list_box.get_first_child()
    btns = buttons_by_label(row0)
    check(
        "row cluster carries View/Edit/Publish/Delete",
        all(lbl in btns for lbl in ("View", "Edit", "Publish", "Delete")),
    )
    edit_btn = btns["Edit"][0]
    check(
        "Edit visible for readable draft + local key",
        edit_btn.get_visible(),
    )
    holder2 = []

    class EditWatchWindow(real_cls):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            holder2.append(self)

    article_compose.ArticleComposeWindow = EditWatchWindow
    edit_btn.emit("clicked")
    pump()
    ew = holder2[-1] if holder2 else None
    check(
        "Edit opens prefilled Edit Draft window (chained wrap id)",
        ew is not None
        and ew.get_mapped()
        and ew.get_title() == "Edit Draft"
        and ew.title_row.get_text() == "Real Harness Draft"
        and ew.slug_row.get_text() == "real-harness-draft"
        and ew.compose.get_text() == "one two three four five"
        and ew.edited_wrap_id == wrap.get("id", ""),
    )
    check(
        "Edit prefill never reads as dirty",
        ew is not None and ew.is_dirty() is False,
    )
    if ew is not None:
        ew.title_row.set_text("Renamed")
        check(
            "prefilled slug pinned: title edit does not re-key d",
            ew.slug_row.get_text() == "real-harness-draft",
        )
        ew.destroy()
    article_compose.ArticleComposeWindow = real_cls

    # Edit hidden: undecryptable row (no readable body) and Bunker session.
    readable = longform.parse_draft_event(
        dict(wrap), privkey_hex=priv, self_pubkey_hex=pub
    )
    enc_entry = longform.DraftEntry(
        wrap_id="c" * 64,
        nevent_id=None,
        target_kind=31234,
        d="secret",
        created_at=1,
        title="Secret",
        content="",
    )
    mw_e = fake_main("aa" * 32)
    mw_e.client.fetch_drafts = lambda cb: cb([enc_entry], {})
    page_e = articles_page.DraftsPage(mw_e)
    page_e._fetch()
    pump()
    eb = buttons_by_label(page_e.list_box.get_first_child())["Edit"][0]
    check("Edit hidden for undecryptable wrap", not eb.get_visible())
    page_e.run_dispose()

    mw_b2 = fake_main(None)
    mw_b2.client.fetch_drafts = lambda cb: cb([readable], {})
    page_b2 = articles_page.DraftsPage(mw_b2)
    page_b2._fetch()
    pump()
    eb2 = buttons_by_label(page_b2.list_box.get_first_child())["Edit"][0]
    check("Edit hidden under Bunker (§2.2)", not eb2.get_visible())
    check(
        "Edit gating tooltip (§2.2)",
        eb2.get_tooltip_text()
        == "Drafts need a local key — publishing still works",
    )
    page_b2.run_dispose()
    drafts_page.run_dispose()

    # Publish click: chained wrap_id, unsigned template, main-window toast,
    # window closes (the close is CLEAN — publish marked the content saved).
    win5.publish_btn.emit("clicked")
    pump(300)
    template, wrap_id, unsigned = client.published[0]
    check(
        "Publish click hands UNSIGNED kind-30023 with chained wrap id",
        unsigned
        and template["kind"] == 30023
        and wrap_id == win5.edited_wrap_id
        and wrap_id != "",
    )
    check("main-window Published toast (modal is gone)", main_toasts == ["Published"])
    check("on_published refresh hook fired", refreshes == ["saved", "published"])
    check(
        "publish closes the window without the discard guard", not win5.get_realized()
    )

    # Publish FAILURE: window stays open, content never lost (§2.5).
    client_f = FakeClient(publish_ok=False)
    mw5 = compose_main(client_f)
    win6 = make_window(parent=mw5)
    win6.title_row.set_text("Never Sent")
    win6.compose.set_text("precious unfinished prose")
    pump()
    win6.publish_btn.emit("clicked")
    pump()
    check(
        "publish failure: toast on own overlay, window open, content kept",
        TOAST_LOG.get(id(win6._toast_overlay), []) == ["Could not publish"]
        and win6.get_mapped()
        and win6.compose.get_text() == "precious unfinished prose"
        and win6.is_dirty() is True,
    )
    win6.destroy()

    # --- S6: Preview toggle renders through the reader's renderer ------------
    V2_BODY = "# Hello\n\nFirst **long-form** draft.\n\n```py\nprint('hi')\n```\n"
    client_s6 = FakeClient()
    mw_s6 = compose_main(client_s6)
    win7 = make_window(parent=mw_s6)
    check("preview toggle is live (S6)", win7.preview_btn.get_sensitive())
    win7.title_row.set_text("Preview Check")
    win7.slug_row.set_text("preview-check")
    win7.compose.set_text(V2_BODY)
    pump()
    win7.preview_btn.set_active(True)  # emits toggled through the real handler
    pump()
    check(
        "Preview click swaps the stack to the preview page",
        win7._stack.get_visible_child_name() == "preview",
    )
    labels, scrolls = [], []
    child = win7._preview_box.get_first_child()
    while child is not None:
        if isinstance(child, Gtk.Label):
            labels.append(child)
        elif isinstance(child, Gtk.ScrolledWindow):
            scrolls.append(child)
        child = child.get_next_sibling()
    joined = "\n".join(lbl.get_text() for lbl in labels)
    check(
        "preview shows the heading text (markdown-as-plaintext policy)",
        "# Hello" in joined,
    )
    check(
        "preview renders bold via Pango (markers consumed, tags parsed)",
        "First long-form draft." in joined
        and "**" not in joined
        and "<b>" not in joined,
    )
    code_lbl = scrolls[0].get_child()
    if isinstance(code_lbl, Gtk.Viewport):  # ScrolledWindow auto-wraps labels
        code_lbl = code_lbl.get_child()
    check(
        "preview renders fenced code in its own monospace scroll block",
        len(scrolls) == 1
        and code_lbl.get_text() == "print('hi')"
        and "monospace" in code_lbl.get_css_classes(),
    )
    # §6 row: Save while Preview is visible must read the RichComposeBox
    # buffer — real button click, real wrap, decrypted back.
    win7.save_btn.emit("clicked")
    pump(300)
    wrap7, _, unsigned7 = client_s6.saved[0]
    entry7 = longform.parse_draft_event(
        dict(wrap7), privkey_hex=priv, self_pubkey_hex=pub
    )
    check(
        "Save while Preview active reads the buffer (§6)",
        unsigned7 and entry7.content == V2_BODY,
    )
    win7.preview_btn.set_active(False)
    pump()
    check(
        "Preview off swaps back to the editor page",
        win7._stack.get_visible_child_name() == "editor",
    )
    # Tags-cap inline hint through the real changed signal.
    win7.tags_row.set_text("a, b, c, d, e, f, g, h, i, j")
    pump()
    check(
        "tags hint names the dropped tags",
        win7._tags_hint.get_visible()
        and win7._tags_hint.get_text() == "2 dropped (8 max)",
    )
    win7.tags_row.set_text("nostr, linux")
    pump()
    check("tags hint clears under the cap", not win7._tags_hint.get_visible())
    # Cover row carries the Attach button; https rule gates Publish.
    check(
        "cover row carries the Attach button",
        win7.cover_attach_btn.get_visible()
        and win7.cover_attach_btn.get_parent() is not None,
    )
    win7.cover_row.set_text("http://insecure/x.png")
    pump()
    win7.publish_btn.emit("clicked")
    pump()
    check(
        "publish rejects a non-https cover (§5.1)",
        client_s6.published == []
        and TOAST_LOG.get(id(win7._toast_overlay), [])[-1]
        == "Cover image must be an https:// URL"
        and win7.get_mapped(),
    )
    win7.destroy()

    # --- S7: §5.4 d-collision confirm on the REAL dialog ---------------------
    class CollidingClient(FakeClient):
        """FakeClient + a db whose point query always hits: every Publish
        must confirm first (spec §5.4)."""

        def __init__(self):
            super().__init__()
            self.db = SimpleNamespace(
                get_event_by_a=lambda kind, pubkey, d: {"id": "e" * 64}
            )

    client_s7 = CollidingClient()
    win8 = make_window(parent=compose_main(client_s7))
    win8.title_row.set_text("Replace Me")
    win8.slug_row.set_text("replace-me")
    win8.compose.set_text("second edition")
    pump()
    SpyDialog.made.clear()
    win8.publish_btn.emit("clicked")
    pump()
    check(
        "collision presents the replace confirm",
        len(SpyDialog.made) == 1
        and SpyDialog.made[0].get_mapped()
        and SpyDialog.made[0].get_body()
        == "This replaces your existing article — continue?",
    )
    check(
        "replace confirm defaults to Cancel",
        SpyDialog.made[-1].get_default_response() == "cancel",
    )
    SpyDialog.made[-1].emit("response", "cancel")
    SpyDialog.made[-1].close()  # a real button press closes the dialog too
    pump()
    check(
        "Cancel publishes nothing, window survives",
        client_s7.published == [] and win8.get_mapped(),
    )
    win8.publish_btn.emit("clicked")
    pump()
    SpyDialog.made[-1].emit("response", "replace")
    SpyDialog.made[-1].close()
    pump(300)
    check(
        "Replace publishes the kind-30023 and closes",
        len(client_s7.published) == 1
        and client_s7.published[0][0]["kind"] == 30023
        and not win8.get_realized(),
    )
    # Save with a colliding d never confirms (§5.4: same-d draft
    # replacement is the feature).
    client_s7b = CollidingClient()
    win9 = make_window(parent=compose_main(client_s7b))
    win9.title_row.set_text("Replace Me")
    win9.slug_row.set_text("replace-me")
    win9.compose.set_text("draft edition")
    pump()
    SpyDialog.made.clear()
    win9.save_btn.emit("clicked")
    pump()
    check(
        "Save with colliding d saves without a dialog",
        SpyDialog.made == [] and len(client_s7b.saved) == 1,
    )
    win9.destroy()


app.connect("activate", on_activate)
code = app.run([])
sys.exit(1 if FAILS or code else 0)
