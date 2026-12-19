"""NIP-58 badge detail surfaces (spec badges-ux-v1 §Q5, P1).

Adw.Dialog renders as a bottom sheet on mobile and a centered floating
dialog on desktop from one widget — the house pattern (zaps/ui.py
ZapSheet/ZapReceiptsDialog). Tooltips are never the only detail path:
they are dead on touch (spec §Q5).
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402

from .. import profile_nips  # noqa: E402
from ..nostr_utils import hex_to_npub  # noqa: E402
from ..renderer import ImageLoader  # noqa: E402


def _short_pk(pk):
    return f"{pk[:8]}..{pk[-4:]}" if pk and len(pk) > 12 else (pk or "")


def badge_visual(definition, coord, size):
    """Chip-ladder visual (spec §Q4): image/thumb → monogram, never a bare
    🏅. Returns a widget sized `size` x `size`."""
    img_url = (definition.get("thumb") or "") or (definition.get("image") or "")
    name = definition.get("name") or ""
    if img_url:
        pic = Gtk.Picture()
        pic.set_size_request(size, size)
        pic.set_content_fit(Gtk.ContentFit.CONTAIN)
        pic.set_can_shrink(True)

        def apply_texture(texture, pic=pic):
            if texture is not None:
                pic.set_paintable(texture)
            return False

        ImageLoader.load_avatars(img_url, apply_texture)
        return pic
    label = Gtk.Label(label=profile_nips.badge_monogram(name, coord))
    label.add_css_class("badge-monogram")
    if size >= 64:
        label.add_css_class("badge-monogram-lg")
    label.set_size_request(size, size)
    return label


# --- Badge sheet geometry (GNOSTR-BADGESCROLL) ---------------------------
# ~40px visual + row padding per row:
_LIST_ROW_H = 64
# dialog header bar + pinned summary label allowance:
_LIST_CHROME_H = 72
_SCROLL_CAP_FRACTION = 0.7


def _monitor_height():
    """Logical height of the primary monitor; 0 when no display is present.
    get_monitors() is a Gio.ListStore (get_item/get_n_items) with the
    primary first, and works on every backend — get_primary_monitor() is
    X11-only (AttributeError on Wayland), so it stays a fallback only. The
    get_monitor(n) C accessor is not exposed by PyGObject on all runtimes."""
    try:
        display = Gdk.Display.get_default()
        if display is None:
            return 0
        monitors = display.get_monitors()
        monitor = monitors.get_item(0) if monitors.get_n_items() else None
        if monitor is None:
            monitor = display.get_primary_monitor()
        geometry = monitor.get_geometry() if monitor is not None else None
        return int(geometry.height) if geometry is not None else 0
    except Exception:
        return 0


def _scroll_cap(monitor_h):
    """Hard ceiling for the sheet: ~70% of the monitor height so it always
    fits the screen; the legacy 520 cap when no display metrics exist
    (headless CI/mock). round(), not int(): 1080 * 0.7 is 755.999... in
    binary floats."""
    return round(monitor_h * _SCROLL_CAP_FRACTION) if monitor_h > 0 else 520


def _list_content_height(n_rows, monitor_h):
    """Natural sheet height (chrome + rows) clamped by the scroll cap — a
    short list stays natural (no scrollbar, no dead space), a long one hands
    the remainder to the ScrolledWindow."""
    return min(_LIST_CHROME_H + _LIST_ROW_H * max(n_rows, 1), _scroll_cap(monitor_h))


class BadgeDialog(Adw.Dialog):
    """Tap-a-chip bottom sheet: image, name, description, issuer row
    (navigates to the issuer's profile), and 'awarded <date>' when the
    kind-8 award event is known (spec §Q5)."""

    def __init__(self, main_window, definition, coord, award=None):
        super().__init__()
        self.main_window = main_window
        self.set_title("Badge")
        self.set_content_width(360)
        self.set_content_height(460)

        clamp = Adw.Clamp(maximum_size=360)
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            margin_top=18,
            margin_bottom=18,
            margin_start=18,
            margin_end=18,
        )
        clamp.set_child(box)
        self.set_child(clamp)

        name = definition.get("name") or ""
        visual = badge_visual(definition, coord, 96)
        visual.set_halign(Gtk.Align.CENTER)
        box.append(visual)

        title = Gtk.Label(label=name or profile_nips.badge_monogram("", coord))
        title.add_css_class("title-2")
        title.set_wrap(True)
        title.set_justify(Gtk.Justification.CENTER)
        box.append(title)

        description = definition.get("description") or ""
        if description:
            desc = Gtk.Label(label=description)
            desc.set_wrap(True)
            desc.set_selectable(True)
            desc.set_xalign(0)
            box.append(desc)

        awarded_at = (award or {}).get("awarded_at")
        if awarded_at:
            dt = GLib.DateTime.new_from_unix_local(int(awarded_at))
            if dt:
                when = Gtk.Label(label=f"awarded {dt.format('%b %d, %Y')}")
                when.add_css_class("caption")
                when.add_css_class("dim-label")
                box.append(when)

        issuer = definition.get("pubkey") or ""
        if issuer:
            row = Adw.ActionRow()
            prof = main_window.db.get_profile(issuer) or {}
            row.set_title(
                prof.get("display_name") or prof.get("name") or _short_pk(issuer)
            )
            row.set_subtitle(_short_pk(issuer))
            try:
                row.set_subtitle(f"{row.get_subtitle()} · {hex_to_npub(issuer)[:16]}..")
            except Exception:
                pass
            row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            row.set_activatable(True)
            row.connect("activate", self._on_issuer_activated, issuer)
            box.append(row)

    def _on_issuer_activated(self, row, issuer):
        # Issuer navigates to their profile (spec §Q5); close first so the
        # nav stack doesn't keep the sheet behind.
        self.close()
        self.main_window.show_profile(issuer)
        return True


class BadgeListDialog(Adw.Dialog):
    """'+N' overflow sheet: every badge beyond the 16-chip strip cap, as
    rows (40px visual + name + 2-line description). Row tap opens the
    full BadgeDialog (spec §Q6).

    GNOSTR-BADGESCROLL: the flat row box overflowed the sheet on 20+ badge
    profiles (20 rows > the old 520px cap) and the tail was unreachable.
    Rows now live in a vertical-only kinetic ScrolledWindow capped at ~70%
    of the monitor height — touch drag feels natural on the Librem 5 —
    with the summary label pinned above the scroll area. Rows sit in a
    Gtk.ListBox (an Adw.ActionRow needs a real list ancestor for its
    focus grab — see the grab_focus note in __init__)."""

    def __init__(self, main_window, pubkey, pairs):
        super().__init__()
        self.main_window = main_window
        self.pubkey = pubkey
        self.set_title("Badges")
        self.set_content_width(380)
        monitor_h = _monitor_height()
        self.set_content_height(_list_content_height(len(pairs), monitor_h))

        clamp = Adw.Clamp(maximum_size=380)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        n = len(pairs)
        summary = Gtk.Label(label=f"{n} badge{'s' if n != 1 else ''}")
        summary.add_css_class("dim-label")
        summary.set_xalign(0)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_propagate_natural_height(True)
        scroller.set_max_content_height(max(1, _scroll_cap(monitor_h) - _LIST_CHROME_H))
        scroller.set_kinetic_scrolling(True)
        # ListBox, not a plain Box: Adw.ActionRow IS a GtkListBoxRow, and
        # its focus grab calls gtk_list_box_row_grab_focus — inside a plain
        # Box the ancestor lookup fails (Gtk-CRITICAL 'assertion box !=
        # NULL' on every sheet open) and keyboard focus cannot reach rows.
        # Selection NONE: rows activate on tap, never select.
        box = Gtk.ListBox()
        box.set_selection_mode(Gtk.SelectionMode.NONE)
        scroller.set_child(box)
        outer.append(summary)
        outer.append(scroller)
        clamp.set_child(outer)
        self.set_child(clamp)

        for coord, award_id in pairs:
            definition = main_window.db.get_badge_definition(coord) or {}
            name = definition.get("name") or coord.split(":")[-1]
            row = Adw.ActionRow(title=name)
            desc = definition.get("description") or ""
            if desc:
                row.set_subtitle(desc)
                # 2-line clamp without ellipsis loss on wrap
                row.set_subtitle_lines(2)
            visual = badge_visual(definition, coord, 40)
            row.add_prefix(visual)
            row.set_activatable(True)
            row.connect(
                "activate",
                self._on_row_activated,
                definition,
                coord,
                award_id,
            )
            box.append(row)

    def _on_row_activated(self, row, definition, coord, award_id):
        self.close()
        award = self.main_window.db.get_badge_award(self.pubkey, coord)
        BadgeDialog(self.main_window, definition, coord, award).present()
        return True
