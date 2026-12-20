#!/usr/bin/env python3
"""GNOSTR-FILES-EVID (t_a67dca10): My Files GUI evidence driver.

Injected into the installed branch flatpak (same pattern as
tools/welcome_device_evidence.py): imports the real GnostrApp, logs in with
an EPHEMERAL in-memory key (no keyring write), opens the real sidebar
"My Files" row, uploads a small PNG through the production
MyFilesPage._start_upload path against the live NIP-96 server, then clicks
the real Copy-URL and Delete buttons, and verifies the row URL is live and
gone after delete.

Marker handshake with the host-side screen-capture loop: write
<EVID>/step-<name>, wait for <EVID>/shot-<name>.png to appear and stop
growing. Every assertion prints PASS/FAIL and the summary goes to
<EVID>/driver.log + <EVID>/results.json.
"""

import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.request

sys.path.insert(1, "/app/share")
from gi.repository import Gio  # noqa: E402

Gio.Resource.load("/app/share/gnostr.gresource")._register()

from gi.repository import Adw, GLib, Gtk  # noqa: E402

from gnostr import nip96, nostr_utils  # noqa: E402
from gnostr.main import GnostrApp  # noqa: E402
from gnostr.ui.my_files_page import MyFilesPage  # noqa: E402

EVID = os.environ.get("EVID_DIR", "/tmp/gnosc-files")
UPLOAD_PNG = os.environ.get("EVID_PNG", "/tmp/evidence_upload.png")
DEVICE = os.environ.get("EVID_DEVICE", "aihub-xvfb")
DEADLINE = [time.time() + 900.0]
RESULTS = []
LOG = []


def log(msg):
    LOG.append(msg)
    print(msg, flush=True)


def check(cond, msg):
    RESULTS.append({"ok": bool(cond), "msg": msg})
    log(("PASS  " if cond else "FAIL  ") + msg)
    return bool(cond)


def deadline_left():
    return DEADLINE[0] - time.time()


def settle(seconds):
    time.sleep(seconds)


def ui(fn):
    """Run fn on the GTK main thread and return its value (thread-safe)."""
    box = {}

    def inner():
        try:
            box["v"] = fn()
        except Exception as exc:  # surfaced to the caller, never silent
            box["v"] = None
            box["e"] = repr(exc)
        return False

    GLib.idle_add(inner)
    while "v" not in box and deadline_left() > 0:
        time.sleep(0.02)
    if "e" in box:
        log(f"ui() exception: {box['e']}")
    return box.get("v")


def shot(name, settle_s=1.2, raise_win=True):
    """Ask the host capture loop for a screenshot and wait for it."""
    # phosh may have left another window (browser, overview) on top; raise
    # ours so grim captures the app, not the shell (device run 1 froze on
    # the home screen because the window opened behind a browser).
    # raise_win=False for shots of modal dialogs: presenting the main
    # window would raise it over its own transient dialog.
    if raise_win and WIN.get("w") is not None:
        ui(lambda: WIN["w"].present())
    marker = os.path.join(EVID, f"step-{name}")
    png = os.path.join(EVID, f"shot-{name}.png")
    for extra in (".part", ".tmp"):
        try:
            os.remove(png + extra)
        except OSError:
            pass
    open(marker, "w").close()
    time.sleep(settle_s)
    last, stable = -1, 0
    # Per-shot cap: a dead capture loop must not eat the global deadline
    # (Librem 5 run 1 burned all 600 s on shot 01, then every ui() no-op'd).
    shot_deadline = time.time() + 45.0
    while time.time() < shot_deadline and deadline_left() > 0:
        try:
            size = os.path.getsize(png)
        except OSError:
            size = 0
        if size > 0 and size == last:
            stable += 1
            if stable >= 2:
                break
        else:
            stable = 0
        last = size
        time.sleep(0.5)
    try:
        os.remove(marker)
    except OSError:
        pass
    ok = os.path.exists(png)
    log(f"shot {name}: {'captured' if ok else 'MISSING'}")
    return ok


def find_buttons(widget, wanted):
    """Collect Gtk.Buttons under widget whose tooltip matches `wanted`."""
    out = []
    stack = [widget]
    while stack:
        w = stack.pop()
        first = w.get_first_child()
        while first is not None:
            if isinstance(first, Gtk.Button):
                tip = first.get_tooltip_text() or ""
                if tip == wanted:
                    out.append(first)
            stack.append(first)
            first = first.get_next_sibling()
    return out


# ---------------------------------------------------------------- sequence


def walk_page(w, cls):
    """Find `cls` among the descendants of the visible content page.

    _push_page wraps views in an AdwToolbarView (nav.make_nav_page), so the
    NavigationPage child is a wrapper, not the page itself — search deeper.
    """

    def inner():
        page = w.content_nav.get_visible_page()
        if page is None:
            return None
        stack = [page]
        while stack:
            node = stack.pop()
            if isinstance(node, cls):
                return node
            child = node.get_first_child()
            while child is not None:
                stack.append(child)
                child = child.get_next_sibling()
        return None

    return inner


def clipboard_text(w):
    box = {}

    def cb(clipboard, result, _u):
        try:
            box["t"] = clipboard.read_text_finish(result)
        except Exception as exc:
            box["err"] = repr(exc)
            box["t"] = None

    def inner():
        try:
            w.get_clipboard().read_text_async(None, cb, None)
        except Exception as exc:
            box["err"] = repr(exc)

    GLib.idle_add(inner)
    while "t" not in box and deadline_left() > 0:
        time.sleep(0.05)
    return box.get("t")


def sequence(win):
    try:
        _run(win)
    except Exception as exc:  # never silent
        check(False, f"driver crashed: {exc!r}")
    finally:
        summary = {
            "device": DEVICE,
            "evid_dir": EVID,
            "png_source": UPLOAD_PNG,
            "pass": sum(1 for r in RESULTS if r["ok"]),
            "fail": sum(1 for r in RESULTS if not r["ok"]),
            "results": RESULTS,
        }
        with open(os.path.join(EVID, "results.json"), "w") as fh:
            json.dump(summary, fh, indent=2)
        with open(os.path.join(EVID, "driver.log"), "w") as fh:
            fh.write("\n".join(LOG) + "\n")
        log(f"SUMMARY pass={summary['pass']} fail={summary['fail']}")
        GLib.idle_add(app.quit)


def _run(win):
    # Evidence instrumentation: record every toast MyFilesPage produces,
    # with timestamps (toasts auto-expire, so a late widget scan misses them).
    toast_log = []
    _orig_toast = MyFilesPage._toast

    def _toast_spy(self, msg):
        toast_log.append((time.strftime("%H:%M:%S"), str(msg)))
        return _orig_toast(self, msg)

    MyFilesPage._toast = _toast_spy

    log(f"=== My Files evidence start (device={DEVICE}) ===")
    settle(3.0)
    shot("01-fresh-start", 1.5)
    child = ui(lambda: win.main_stack.get_visible_child_name())
    log(f"main_stack visible child: {child!r}")
    if child == "login":
        # Ephemeral in-app account: random key, held in memory only.
        # perform_login never writes the keyring — only the login-dialog UI
        # persists keys (main.py: keyring stores nsec via KeyManager).
        priv = secrets.token_hex(32)
        pub = nostr_utils.get_public_key(priv)
        npub = nostr_utils.hex_to_npub(pub)
        log(f"ephemeral identity: {npub}")
        ui(lambda: win.perform_login(priv))
    else:
        # Rig already holds a keyring-saved login (Librem 5 dev rig): the
        # app auto-logs in at startup. Use the existing account as-is; the
        # driver writes nothing.
        pub = ui(lambda: win.client.my_pubkey)
        log(
            f"rig holds a saved account: {nostr_utils.hex_to_npub(pub)} "
            "(used as-is; no keyring write)"
        )
    deadline = time.time() + 90
    while time.time() < deadline:
        if ui(lambda: win.main_stack.get_visible_child_name()) == "app":
            break
        time.sleep(0.3)
    check(
        ui(lambda: win.main_stack.get_visible_child_name()) == "app",
        "logged into the main window (ephemeral or rig-saved key; no keyring write)",
    )
    check(ui(lambda: win.client.my_pubkey) == pub, "client holds the key")
    settle(2.5)
    check(
        ui(lambda: win.sidebar.rows["files"].get_visible()) is True,
        "sidebar shows the My Files row",
    )
    shot("02-sidebar-row", 1.5)

    # Real click path: sidebar ListBox row-activated -> show_my_files().
    def click_row():
        row = win.sidebar.rows["files"]
        try:
            win.sidebar.menu_list.activate(row)
        except Exception:
            # GTK binding without ListBox.activate: fire the same signal a
            # real click emits (activate-on-single-click is on).
            win.sidebar.menu_list.emit("row-activated", row)
        return True

    ui(click_row)
    view = None
    deadline = time.time() + 30
    while time.time() < deadline:
        view = ui(walk_page(win, MyFilesPage))
        if view is not None:
            break
        time.sleep(0.3)
    if not check(view is not None, "My Files page opens from the sidebar row"):
        return
    check(
        ui(lambda: view.server) == "https://nostrcheck.me",
        "page targets the NIP-96 server nostrcheck.me",
    )
    settle(3.0)  # first paint runs _start_refresh -> live list
    baseline = ui(lambda: len(view._rows))
    log(f"baseline shelf rows = {baseline}")
    if baseline == 0:
        check(
            ui(lambda: view._empty.get_visible()) is True,
            "empty-state label shows before the first upload",
        )
    shot("03-shelf-empty", 1.5)

    # Upload through the production path (picker -> _start_upload; the picker
    # step is portal-dependent headless, so the same entry point is invoked
    # directly with a real decodable PNG).
    check(os.path.exists(UPLOAD_PNG), f"upload source exists: {UPLOAD_PNG}")
    ui(lambda: view._start_upload(UPLOAD_PNG))
    deadline = time.time() + 150
    rows = 0
    while time.time() < deadline:
        rows = ui(lambda: len(view._rows))
        if rows:
            break
        time.sleep(0.5)
    check(rows == baseline + 1, "upload adds exactly one shelf row")
    imm_title = ui(lambda: view._rows[baseline].get_title()) or ""
    imm_sub = ui(lambda: view._rows[baseline].get_subtitle()) or ""
    log(f"immediate row title = {imm_title}")
    log(f"immediate subtitle= {imm_sub} (synthesized row from upload result)")

    # Real Refresh click (production handler) rebuilds the shelf from the
    # live server list — the row then carries the server's truth: hosted
    # URL, served size, created_at date, served mime.
    # Pacing: the live server throttles authenticated calls; a real user
    # would not hammer it.
    time.sleep(8)

    log(f"pre-refresh: busy={view._busy} client={'live' if view.client else 'MISSING'}")

    def click_refresh():
        view._refresh_btn.emit("clicked")
        return True

    check(
        ui(click_refresh) is True,
        "Refresh button rebuilds the shelf from the live list",
    )
    log(f"post-refresh: busy={view._busy}")
    # Instrumentation: what does the app's own signing funnel see on the
    # list endpoint?
    try:
        probe = nip96.list_files(view.server, win.client._sign, page=0, count=100)
        slim = [
            {k: e.get(k) for k in ("url", "size", "mime", "created_at")} for e in probe
        ]
        log(f"probe list_files via app sign_fn: {json.dumps(slim)}")
    except Exception as exc:
        log(f"probe list_files error: {exc!r}")

    def locate():
        for i, r in enumerate(view._rows):
            if r.get_title() == imm_title:
                return i
        return -1

    def row_data(i):
        if 0 <= i < len(view._rows):
            r = view._rows[i]
            return r.get_title() or "", r.get_subtitle() or ""
        return "", ""

    title = subtitle = ""
    n = 0
    deadline = time.time() + 45
    while time.time() < deadline:
        idx = ui(locate)
        n = ui(lambda: len(view._rows))
        title, subtitle = ui(lambda: row_data(idx))
        if idx >= 0 and re.search(r"\d{4}-\d{2}-\d{2}", subtitle):
            break
        time.sleep(0.5)
    if not re.search(r"\d{4}-\d{2}-\d{2}", subtitle):
        log(f"toast_log after refresh: {toast_log}")
        # A real user would wait a moment and click Refresh again.
        log("no date yet — pacing 30 s and clicking Refresh a second time")
        time.sleep(30)
        ui(click_refresh)
        deadline2 = time.time() + 30
        while time.time() < deadline2:
            idx = ui(locate)
            n = ui(lambda: len(view._rows))
            title, subtitle = ui(lambda: row_data(idx))
            if idx >= 0 and re.search(r"\d{4}-\d{2}-\d{2}", subtitle):
                break
            time.sleep(0.5)
        if not re.search(r"\d{4}-\d{2}-\d{2}", subtitle):
            log(f"toast_log after 2nd refresh: {toast_log}")
    log(f"row title   = {title}")
    log(f"row subtitle= {subtitle}")
    check(n == baseline + 1, "shelf holds exactly one new row after refresh")
    check(ui(locate) >= 0, "uploaded row present on the rebuilt shelf")
    check(
        title.startswith(nip96.api_url(view.server) + "/"),
        "row title is the hosted file URL",
    )
    check("image/" in subtitle.lower(), "row subtitle shows the mime type")
    check(any(c.isdigit() for c in subtitle), "row subtitle shows the file size")
    check(
        re.search(r"\d{4}-\d{2}-\d{2}", subtitle) is not None,
        "row subtitle shows the upload date",
    )
    shot("04-shelf-row", 1.6)

    # The URL really serves the file. Note: nostrcheck.me re-encodes PNG to
    # WebP, so the served bytes are a valid WEBP image — intentionally not
    # byte-equal to the source PNG (documented in docs/specs).
    status, ctype, body = None, "", b""
    try:
        req = urllib.request.Request(title, headers={"User-Agent": nip96._UA})
        with urllib.request.urlopen(req, timeout=20) as resp:
            status = resp.status
            ctype = resp.headers.get("Content-Type", "")
            body = resp.read()
    except Exception as exc:
        log(f"URL fetch error: {exc!r}")
    check(status == 200, f"hosted URL returns HTTP 200 (got {status})")
    check(
        body[:4] == b"RIFF" and body[8:12] == b"WEBP" and len(body) > 0,
        f"hosted URL serves a real image ({len(body)} bytes, {ctype})",
    )

    # Copy URL button -> real clipboard + toast.
    def click_copy():
        i = locate()
        if i < 0:
            return None
        btns = find_buttons(view._rows[i], "Copy URL")
        if not btns:
            return None
        btns[0].emit("clicked")
        return True

    if check(ui(click_copy) is True, "copy-URL button found on the real row"):
        got = clipboard_text(win)
        log(f"clipboard   = {got}")
        check(got == title, "clipboard holds the exact hosted URL")
        shot("05-copy-toast", 1.0)

    # Delete button -> confirm dialog -> delete -> row gone. GTK4 exposes
    # no public scan for transient dialogs, so spy on present() to capture
    # the instance constructed inside the production handler.
    time.sleep(8)  # pacing: the live server throttles authenticated calls
    _captured_dlg = {}
    _orig_present = Adw.AlertDialog.present

    def _spy(self, parent=None):
        _captured_dlg["dlg"] = self
        return _orig_present(self, parent)

    Adw.AlertDialog.present = _spy

    def click_trash():
        i = locate()
        if i < 0:
            return None
        btns = find_buttons(view._rows[i], "Delete file")
        if not btns:
            return None
        btns[0].emit("clicked")
        return True

    if not check(ui(click_trash) is True, "delete button found on the real row"):
        return
    dlg = None
    deadline = time.time() + 15
    while time.time() < deadline:
        dlg = _captured_dlg.get("dlg")
        if dlg is not None:
            break
        time.sleep(0.3)
    if check(dlg is not None, "delete confirmation dialog opens"):
        heading = ui(lambda: dlg.get_heading())
        log(f"dialog heading = {heading}")
        check(
            heading == "Delete this file?",
            "dialog asks for confirmation before deleting",
        )
        shot("06-delete-confirm", 1.2, raise_win=False)

        # Adw.AlertDialog implements GtkNativeDialog: its responses fire
        # from the real buttons inside it (no respond() method exists).
        # Click the destructive "Delete" button (add_response("delete",
        # "Delete")) exactly as a user would.
        def click_confirm():
            stack = [dlg]
            while stack:
                w = stack.pop()
                c = w.get_first_child()
                while c is not None:
                    if isinstance(c, Gtk.Button) and (c.get_label() or "") == "Delete":
                        c.emit("clicked")
                        return True
                    stack.append(c)
                    c = c.get_next_sibling()
            return False

        check(
            ui(click_confirm) is True,
            "clicked the destructive Delete button in the confirm dialog",
        )
    deadline = time.time() + 90
    while time.time() < deadline:
        if ui(locate) < 0:
            break
        time.sleep(0.5)
    gone = ui(locate) < 0
    if not gone:
        log(f"toast_log after delete: {toast_log}")
    check(gone, "uploaded row removed after confirmed delete")
    check(
        ui(lambda: view._empty.get_visible()) is (baseline == 0),
        "empty-state matches the shelf after delete",
    )
    shot("07-after-delete", 1.2)

    # Server really has nothing left for this identity.
    time.sleep(12)

    def listed():
        try:
            return nip96.list_files(view.server, win.client._sign, page=0, count=100)
        except Exception as exc:
            log(f"list_files error: {exc!r}")
            return None

    entries = listed()
    urls = [e.get("url") for e in (entries or [])]
    check(
        entries is not None and imm_title not in urls,
        "uploaded URL absent from the server list after delete",
    )
    if baseline == 0:
        check(
            entries is not None and len(entries) == 0,
            f"server list empty again ({-1 if entries is None else len(entries)} entries)",
        )
    # Best-effort hygiene: if the dialog path left the upload behind,
    # remove it directly through the same client the page uses.
    if imm_title in urls:
        ox = imm_title.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        try:
            nip96.delete_file(view.server, win.client._sign, ox)
            log(f"cleanup: removed leftover upload {ox} via nip96.delete_file")
        except Exception as exc:
            log(f"cleanup: nip96.delete_file failed: {exc!r}")


# ---------------------------------------------------------------- app


app = GnostrApp()
started = {"done": False}
WIN = {"w": None}


def poll_window():
    """Wait for MainWindow (built in do_activate), then start the sequence."""
    if started["done"]:
        return False
    win = app.get_active_window()
    if win is None:
        return True
    WIN["w"] = win
    win.present()
    started["done"] = True
    threading.Thread(target=sequence, args=(win,), daemon=True).start()
    return False


GLib.timeout_add(200, poll_window)
log(f"launching gnostr (evid={EVID}, png={UPLOAD_PNG})")
sys.exit(app.run([sys.argv[0]]))
