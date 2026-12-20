"""MyFilesPage — the user's NIP-96 file shelf (GNOSTR-FILES, t_1c291691).

The friction this page removes: a new account cannot set an avatar because
kind-0 `picture` wants a hosted URL. Here every upload lands on a NIP-96
file server (first target: nostrcheck.me), appears in this list, and its
URL is one click away for the profile editor or the composer.

Layout: boxed list of Adw.ActionRows — title is the hosted URL (the thing
the user actually needs), subtitle is size · date · mime; suffix buttons
copy the URL to the clipboard or delete the file (confirmed). The Upload
button reuses the compose_box FileChooserNative posture (GNOME portal
picker — the phone-friendly path, no custom camera UI).

Server resolution follows the Media Upload settings: `nip96-server-url`
(GSettings, default https://nostrcheck.me). All transport goes through the
GTK-free nip96 module (discover → NIP-98 auth → HTTP), so a Blossom-style
second backend can slot in without touching this page.

Network verbs run on worker threads with GLib.idle_add callbacks (house
pattern — main.py:2544/#107); the page never blocks the UI.
"""

import threading

from gi.repository import Adw, Gdk, GLib, Gtk

from .. import nip96, uploader


def _server_url():
    return uploader.settings_get("nip96-server-url", nip96.DEFAULT_SERVER)


class MyFilesPage(Gtk.Box):
    """List / upload / delete / copy-URL for the account's file-server shelf."""

    PAGE_COUNT = 50

    def __init__(self, main_window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.main_window = main_window
        self.client = getattr(main_window, "client", None)
        self.server = _server_url()
        self._rows = []
        self._busy = False
        self._chooser = None  # keep alive until response (compose_box pattern)

        clamp = Adw.Clamp(maximum_size=680)
        clamp.set_hexpand(True)

        head = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            margin_top=12,
            margin_start=12,
            margin_end=12,
        )
        title = Gtk.Label(label="My Files", css_classes=["title-2"])
        title.set_hexpand(True)
        title.set_xalign(0)
        head.append(title)

        self._subtitle = Gtk.Label(label=self.server, css_classes=["dim-label"])
        head.append(self._subtitle)

        self._refresh_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        self._refresh_btn.set_tooltip_text("Refresh")
        self._refresh_btn.connect("clicked", lambda _b: self._start_refresh())
        head.append(self._refresh_btn)

        self._upload_btn = Gtk.Button(
            label="Upload…", css_classes=["pill", "suggested-action"]
        )
        self._upload_btn.connect("clicked", self._on_upload_clicked)
        head.append(self._upload_btn)

        scroll = Gtk.ScrolledWindow(vexpand=True)
        self._list = Gtk.ListBox(
            css_classes=["boxed-list"], selection_mode=Gtk.SelectionMode.NONE
        )
        self._list.set_margin_top(12)
        self._list.set_margin_start(12)
        self._list.set_margin_end(12)
        self._list.set_margin_bottom(12)
        scroll.set_child(self._list)

        self._empty = Gtk.Label(
            label="No uploads yet. Upload a picture to get a URL you can use for your profile.",
            css_classes=["dim-label"],
            margin_top=24,
        )
        self._empty.set_wrap(True)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        body.append(head)
        body.append(scroll)
        clamp.set_child(body)
        self.append(clamp)

        # First paint: load on idle so construction never blocks the nav push.
        self.connect("map", self._on_map)

    # -- helpers ------------------------------------------------------------

    def _toast(self, msg):
        # AdwToast renders its title as Pango markup: raw exception text
        # (e.g. 'File server unreachable: <urlopen error ...>') fails the
        # parse and the toast renders BLANK (blade17/flx1 2026-12-19).
        # Escape so arbitrary server/error text always displays.
        try:
            self.main_window.add_toast(Adw.Toast(title=GLib.markup_escape_text(msg)))
        except Exception:
            pass

    def _sign_fn(self):
        sign_fn = getattr(self.client, "_sign", None)
        if sign_fn is None:
            self._toast("No account loaded — sign in first")
            return None
        return sign_fn

    # -- list -----------------------------------------------------------------

    def _on_map(self, _widget):
        GLib.idle_add(self._start_refresh)

    def _start_refresh(self):
        if self._busy:
            return
        sign_fn = self._sign_fn()
        if sign_fn is None:
            return
        self._busy = True
        server = self.server

        def worker():
            try:
                entries = nip96.list_files(
                    server, sign_fn, page=0, count=self.PAGE_COUNT
                )
            except nip96.Nip96Error as exc:
                GLib.idle_add(self._finish_refresh, None, str(exc))
                return
            except Exception as exc:  # never silent, never crash the UI
                GLib.idle_add(self._finish_refresh, None, f"File list failed: {exc}")
                return
            GLib.idle_add(self._finish_refresh, entries, None)

        threading.Thread(target=worker, daemon=True).start()

    def _finish_refresh(self, entries, error):
        self._busy = False
        if error:
            self._toast(error)
            return
        for row in self._rows:
            # GTK4 removed GtkWidget.destroy(); rows must be unparented via
            # ListBox.remove (a destroy() here raises AttributeError inside
            # the idle callback and Refresh silently keeps stale rows).
            try:
                self._list.remove(row)
            except Exception:
                pass
        self._rows = []
        for entry in entries:
            row = self._make_row(entry)
            self._list.append(row)
            self._rows.append(row)
        self._list.set_visible(bool(entries))
        self._empty.set_visible(not entries)

    def _make_row(self, entry):
        row = Adw.ActionRow()
        url = entry.get("url") or ""
        row.set_title(url)
        row.set_subtitle(self._subtitle_for(entry))
        # Adw.ActionRow ellipsizes its internal title label by default; long
        # URLs shrink instead of pushing the suffix buttons off-screen.
        row.set_activatable(False)

        copy_btn = Gtk.Button.new_from_icon_name("edit-copy-symbolic")
        copy_btn.set_valign(Gtk.Align.CENTER)
        copy_btn.set_tooltip_text("Copy URL")
        copy_btn.connect("clicked", self._make_copy_handler(url))
        row.add_suffix(copy_btn)

        trash_btn = Gtk.Button.new_from_icon_name("user-trash-symbolic")
        trash_btn.set_valign(Gtk.Align.CENTER)
        trash_btn.set_tooltip_text("Delete file")
        trash_btn.add_css_class("destructive-action")
        trash_btn.connect("clicked", self._make_delete_handler(entry, row))
        row.add_suffix(trash_btn)
        return row

    @staticmethod
    def _subtitle_for(entry):
        bits = [nip96.human_size(entry.get("size"))]
        created = entry.get("created_at")
        if created:
            try:
                import time as _time

                bits.append(_time.strftime("%Y-%m-%d", _time.localtime(created)))
            except Exception:
                pass
        mime = entry.get("mime") or ""
        if mime:
            bits.append(mime)
        return " · ".join(b for b in bits if b)

    def _make_copy_handler(self, url):
        def _copy(_btn):
            try:
                clipboard = Gdk.Display.get_default().get_clipboard()
                clipboard.set_content(Gdk.ContentProvider.new_for_value(url))
                self._toast("URL copied")
            except Exception:
                self._toast("Could not copy the URL")

        return _copy

    # -- delete ------------------------------------------------------------------

    def _make_delete_handler(self, entry, row):
        def _ask(_btn):
            dialog = Adw.AlertDialog(
                heading="Delete this file?",
                body="The hosted URL stops working immediately — posts or a profile picture using it lose the media.",
            )
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("delete", "Delete")
            dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_default_response("cancel")
            dialog.set_close_response("cancel")

            def _resp(_d, response):
                if response == "delete":
                    self._start_delete(entry, row)

            dialog.connect("response", _resp)
            dialog.present(self.main_window)

        return _ask

    def _start_delete(self, entry, row):
        if self._busy:
            return
        sign_fn = self._sign_fn()
        if sign_fn is None:
            return
        self._busy = True
        ox = entry.get("ox")
        server = self.server

        def worker():
            try:
                ok = nip96.delete_file(server, sign_fn, ox)
            except nip96.Nip96Error as exc:
                GLib.idle_add(self._finish_delete, row, False, str(exc))
                return
            except Exception as exc:
                GLib.idle_add(self._finish_delete, row, False, f"Delete failed: {exc}")
                return
            GLib.idle_add(self._finish_delete, row, ok, None)

        threading.Thread(target=worker, daemon=True).start()

    def _finish_delete(self, row, ok, error):
        self._busy = False
        if error:
            self._toast(error)
            return
        if ok:
            try:
                self._list.remove(row)
            except Exception:
                pass
            if row in self._rows:
                self._rows.remove(row)
            self._toast("File deleted")
            if not self._rows:
                self._list.set_visible(False)
                self._empty.set_visible(True)
        else:
            self._toast("Server refused the delete")

    # -- upload -----------------------------------------------------------------

    def _on_upload_clicked(self, _btn):
        parent = self.get_root()
        chooser = Gtk.FileChooserNative.new(
            "Upload file",
            parent if isinstance(parent, Gtk.Window) else None,
            Gtk.FileChooserAction.OPEN,
            "_Upload",
            "_Cancel",
        )
        chooser.set_select_multiple(True)
        both = Gtk.FileFilter()
        both.set_name("All media")
        for m in ("image/*", "video/mp4", "video/webm", "audio/*"):
            both.add_mime_type(m)
        chooser.add_filter(both)
        chooser.connect("response", self._on_chooser_response)
        self._chooser = chooser  # keep alive until response
        chooser.show()

    def _on_chooser_response(self, chooser, response):
        paths = []
        if response == Gtk.ResponseType.ACCEPT:
            for f in chooser.get_files():
                path = f.get_path() if f else None
                if path:
                    paths.append(path)
        chooser.destroy()
        self._chooser = None
        for path in paths:
            self._start_upload(path)

    def _start_upload(self, path):
        if self._busy:
            self._toast("One file operation at a time")
            return
        sign_fn = self._sign_fn()
        if sign_fn is None:
            return
        cap_mb = uploader.settings_get("upload-max-mb", uploader.DEFAULT_MAX_MB)
        self._busy = True
        self._upload_btn.set_sensitive(False)
        server = self.server

        def worker():
            try:
                # My Files always means the NIP-96 shelf, so hit nip96
                # directly (not uploader's configured-backend path) and keep
                # the GSettings size cap in front of it.
                entry = nip96.upload_file(
                    server,
                    path,
                    sign_fn,
                    max_bytes=(cap_mb * 1024 * 1024) if cap_mb else None,
                )
            except nip96.Nip96Error as exc:
                GLib.idle_add(self._finish_upload, None, str(exc))
                return
            except Exception as exc:
                GLib.idle_add(self._finish_upload, None, f"Upload failed: {exc}")
                return
            GLib.idle_add(self._finish_upload, entry, None)

        threading.Thread(target=worker, daemon=True).start()

    def _finish_upload(self, entry, error):
        self._busy = False
        self._upload_btn.set_sensitive(True)
        if error:
            self._toast(error)
            return
        self._toast("Uploaded — URL is in your list")
        row = self._make_row(entry)
        self._list.append(row)
        self._rows.insert(0, row)
        self._list.set_visible(True)
        self._empty.set_visible(False)
