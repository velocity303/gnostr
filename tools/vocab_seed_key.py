"""Seed a throwaway test key so the sandboxed app reaches its main window.

The logged-out app only ever shows the welcome screen, so screenshots of the
renamed surfaces (sidebar, Sync log, Copy handle, Support) need an account.
This uses the app's own KeyManager to store a RANDOM LOCAL key in the run's
isolated data home — never a real key, and the value is never printed. Import
gnostr only after registering the compiled gresource (the UI modules use
@Gtk.Template with resource paths).
"""
import secrets

import gi
from gi.repository import Gio

res = Gio.Resource.load("/app/share/gnostr.gresource")
if res is not None:
    res._register()

from gnostr.key_manager import KeyManager  # noqa: E402

KeyManager.save_key(secrets.token_hex(32))
print("seeded:", bool(KeyManager.load_key()))  # nosemgrep: gnostr-key-plaintext-sink -- dev seed tool; ephemeral test key only
