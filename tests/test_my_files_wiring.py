"""GNOSTR-FILES wiring guards (t_1c291691).

Source-level scans (house pattern, cf. test_nav_back_button.py): the My
Files flow spans five files (sidebar row → main dispatch → page →
uploader backend → settings + profile-editor hook). A dropped wire in any
one of them silently breaks the upload→URL→avatar flow, so every seam is
pinned here. Behaviour lives in test_nip96.py (protocol) and the live E2E.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "gnostr"


def _read(rel):
    return (SRC / rel).read_text(encoding="utf-8")


def test_sidebar_has_my_files_row():
    src = _read("ui/sidebar.py")
    # Bare base "folder": the sidebar loop appends "-symbolic" itself, so the
    # original "folder-symbolic" literal built "folder-symbolic-symbolic"
    # (fixed by the GNOSTR-ICON pass; see test_icons.py contract tests).
    assert '("files", "My Files", "folder")' in src
    # always visible: unlike articles/goals there is no set_visible(False)
    # gate on the files row
    assert 'self.rows["files"].set_visible(False)' not in src


def test_main_dispatch_opens_page():
    src = _read("main.py")
    assert 'elif r_id == "files":' in src
    assert "self.show_my_files()" in src
    assert "def show_my_files(self):" in src
    assert 'self._push_page("My Files", view)' in src


def test_page_uses_nip96_and_async_pattern():
    src = _read("ui/my_files_page.py")
    for needle in (
        "nip96.list_files",
        "nip96.upload_file",
        "nip96.delete_file",
        "GLib.idle_add",
        "threading.Thread",
        "FileChooserNative",
        "edit-copy-symbolic",
        "user-trash-symbolic",
        "Adw.AlertDialog",
        "nip96-server-url",
    ):
        assert needle in src, f"MyFilesPage missing: {needle}"
    # never sign inline on the UI thread: signing happens inside workers
    assert re.search(r"def worker\(\):", src)


def test_uploader_nip96_backend():
    src = _read("uploader.py")
    assert 'if backend == "nip96":' in src
    assert "nip96.upload_file(" in src
    assert "nip96-server-url" in src


def test_settings_offer_nip96_backend():
    src = _read("dialogs.py")
    assert '("nip96", "NIP-96 file server (nostrcheck.me)")' in src
    assert "nip96-server-url" in src
    # profile editor hook: upload button + worker + URL fill
    for needle in (
        "on_upload_picture",
        "_picture_uploaded",
        'self.ent_picture.set_text(entry.get("url", ""))',
        "threading.Thread",
    ):
        assert needle in src, f"EditProfileDialog hook missing: {needle}"


def test_gschema_nip96_server_key():
    xml = (ROOT / "data" / "tech.livingonlinux.gnostr.gschema.xml").read_text(
        encoding="utf-8"
    )
    assert 'name="nip96-server-url"' in xml
    assert "<default>'https://nostrcheck.me'</default>" in xml


def test_refresh_rebuild_unparents_rows_via_list_remove():
    # Live flatpak GUI run (GNOSTR-FILES-EVID): _finish_refresh called
    # row.destroy(), but GTK4 removed GtkWidget.destroy() — AttributeError
    # inside the GLib idle callback made Refresh silently keep stale rows
    # whenever the shelf was non-empty (first paint looked fine only
    # because the list was empty). Rebuild must unparent via ListBox.remove.
    src = _read("ui/my_files_page.py")
    seg = src.split("def _finish_refresh")[1].split("    def ")[0]
    code = "\n".join(
        line for line in seg.splitlines() if not line.lstrip().startswith("#")
    )
    assert ".destroy()" not in code, "GTK4 removed destroy(); use _list.remove(row)"
    assert "_list.remove(" in code
