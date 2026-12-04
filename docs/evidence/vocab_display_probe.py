"""Form-factor detection on whatever display the sandbox has (540px = phone)."""
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio  # noqa: E402

res = Gio.Resource.load("/app/share/gnostr.gresource")
if res is not None:
    res._register()

from gnostr import vocab  # noqa: E402

mon = Gdk.Display.get_default().get_monitors().get_item(0).get_geometry()
width = getattr(mon, "width", None) or mon.get_width()
print("monitor width:", width)
vocab.ensure_defaults(is_phone=width < 600)
print("form factor:", vocab.form_factor())
print("show_technical_names():", vocab.show_technical_names())
for key in ("relays_page_title", "relay_activity_title", "copy_npub_tip",
            "login_key_row", "zap_btn_label", "show_technical_names_row"):
    print(f"  {key}: {vocab.text(key)!r}")
