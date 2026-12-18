"""Peer actions shared by the DM views (GNOSTR-DMNAV).

Strangers in DMs must be reachable: the counterparty identity block (avatar +
display name + npub) is a button that opens their profile, and a long-press
(touch) or right-click (desktop) anywhere on the row opens a context menu
with View Profile / Copy npub / Copy pubkey (hex).

Why a suppression flag: a long-press that triggers on a GtkListBoxRow (or on
a Gtk.Button inside one) may still let the row/button click fire on release —
GTK4 claims only deny *ancestor* controllers, siblings on the same widget
need explicit grouping, and the row/button internal gestures are private.
PostWidget solved the same race with a cooldown (0.6s); we record the moment
the menu opened and the activation handlers skip a tap that lands right after
(`long_pressed()`), so a long-press never also navigates.
"""

import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gtk, Pango

from ..nostr_utils import hex_to_npub

# A tap released within this window after a long-press is the long-press's
# own release, not a new tap (PostWidget cooldown precedent).
LP_SUPPRESS_S = 0.8


def copy_to_clipboard(main_window, text, toast_title):
    """House clipboard idiom: Gdk.ContentProvider (never Gtk.Clipboard.set_text)."""
    display = Gdk.Display.get_default()
    if display is None:
        return
    clipboard = display.get_clipboard()
    if clipboard is None:
        return
    clipboard.set_content(Gdk.ContentProvider.new_for_value(text))
    add_toast = getattr(main_window, "add_toast", None)
    if callable(add_toast):
        add_toast(Adw.Toast(title=toast_title))


class PeerActions:
    """Per-conversation peer menu + long-press suppression state."""

    def __init__(self, main_window, pubkey):
        self.main_window = main_window
        self.pubkey = pubkey
        self._lp_at = 0.0

    def npub(self):
        return hex_to_npub(self.pubkey) or self.pubkey

    def long_pressed(self):
        """True if a peer menu opened just now — activation handlers skip."""
        return (time.monotonic() - self._lp_at) < LP_SUPPRESS_S

    def open_profile(self):
        self.main_window.show_profile(self.pubkey)

    def _build_menu(self):
        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)
        items = (
            ("View Profile", self.open_profile),
            (
                "Copy npub",
                lambda: copy_to_clipboard(self.main_window, self.npub(), "Copied npub"),
            ),
            (
                "Copy pubkey (hex)",
                lambda: copy_to_clipboard(
                    self.main_window, self.pubkey, "Copied pubkey"
                ),
            ),
        )
        for label, fn in items:
            btn = Gtk.Button(label=label, css_classes=["flat"])
            btn.set_hexpand(True)

            def _on(_btn, _fn):
                pop.popdown()
                _fn()

            btn.connect("clicked", _on, fn)
            box.append(btn)
        pop.set_child(box)
        return pop

    def attach(self, widget):
        """Long-press + right-click on `widget` open the peer menu."""
        pop = self._build_menu()

        def _present():
            self._lp_at = time.monotonic()
            pop.set_parent(widget)
            pop.popup()

        lp = Gtk.GestureLongPress()
        # Same feel as PostWidget long-press: delay-factor multiplies the
        # gtk-long-press-time setting (~500ms -> ~750ms).
        lp.set_delay_factor(1.5)
        lp.connect("pressed", lambda _g, _x, _y: _present())
        widget.add_controller(lp)

        rc = Gtk.GestureClick()
        rc.set_button(3)  # secondary button = desktop right-click
        rc.connect("pressed", lambda _g, _n, _x, _y: _present())
        widget.add_controller(rc)
        return pop


def make_identity_button(actions, name, npub, picture=None):
    """Flat button: avatar + name + npub. Click opens the peer profile.

    `actions` is the row's PeerActions; the same menu is attached to the
    button so long-press works on the identity area too, and the button's
    click handler honours the long-press suppression flag.
    """
    btn = Gtk.Button(css_classes=["flat"])
    btn.set_has_frame(False)
    btn.set_valign(Gtk.Align.CENTER)

    row_box = Gtk.Box(spacing=12)
    pic_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    avatar = Adw.Avatar(size=40, show_initials=True, text=name)
    pic_box.append(avatar)
    row_box.append(pic_box)

    labels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    labels.set_valign(Gtk.Align.CENTER)
    name_lbl = Gtk.Label(label=name)
    # GNOSTR-DMNAV: stable handle for the peer-name label (theming + the
    # real-GTK recipient harness reads rows through the identity button).
    name_lbl.add_css_class("peer-name")
    name_lbl.set_xalign(0.0)
    name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
    name_lbl.set_max_width_chars(14)
    npub_lbl = Gtk.Label(label=npub)
    npub_lbl.add_css_class("caption")
    npub_lbl.add_css_class("dim-label")
    npub_lbl.set_xalign(0.0)
    npub_lbl.set_ellipsize(Pango.EllipsizeMode.END)
    npub_lbl.set_max_width_chars(16)
    labels.append(name_lbl)
    labels.append(npub_lbl)
    row_box.append(labels)
    btn.set_child(row_box)

    def _clicked(_btn):
        if actions.long_pressed():
            return  # this release is the long-press's own
        actions.open_profile()

    btn.connect("clicked", _clicked)
    actions.attach(btn)

    if picture:
        try:
            from ..renderer import ImageLoader

            ImageLoader.load_avatars(picture, avatar.set_custom_image)
        except Exception:
            pass
    return btn
