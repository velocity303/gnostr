# src/gnostr/ui/link_card.py
"""LinkCard: one service link as one tappable card (link-enrichment-v1 §5.2).

The reader paints a standalone link line (util/blocks LINK block) as a card
instead of raw text: fixed thumbnail slot, service pill, title line, host
line. The WHOLE card is the click target — it IS a Gtk.Button (flat), so
there is no inner gesture to fight the reader's scroll (the PostWidget
gesture lessons in ui/AGENTS.md apply: no CLAIM gesture here, the button's
own click is enough).

v1 renders a themed icon centered in the thumb slot; the real YouTube
thumbnail arrives with slice E (media-promotion parity) — the slot size is
already the final 120x68 so nothing reflows when the picture lands.

Width contract (G13): the thumb slot is a FIXED 120x68 box
(set_size_request — spec §5.2: a variable-size slot is the overflow class)
and both text labels carry max_width_chars=1 + hexpand so their natural
width never pushes the clamp column; the title ellipsizes at 2 lines. The
real-GTK harness measures it (tests/test_link_card_gtk_real.py).

Click opens via Gtk.UriLauncher (the Flatpak portal — never a spawned
xdg-open); a failed launch surfaces a window toast, never silent
(dialogs.on_open_tor_docs is the same pattern).
"""

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Pango  # noqa: E402

from ..util.linkmeta import classify  # noqa: E402
from .icons import resolve_icon  # noqa: E402

__all__ = ["LinkCard", "pretty_url", "host_of", "THUMB_WIDTH", "THUMB_HEIGHT"]

# Fixed thumb slot (spec §5.2: 120x68 = 16:9, the size of YouTube's
# mqdefault thumbnail). The size lives in CODE (set_size_request); CSS only
# paints the slot background — a CSS min-height on a widget whose content
# can grow is the overflow class again.
THUMB_WIDTH = 120
THUMB_HEIGHT = 68


def host_of(url):
    """Bare hostname for the card's dim host line ('en.wikipedia.org').

    Port and userinfo stripped, no www. prefix. Returns '' for a URL with no
    parseable host — the reader then renders the card without a host line
    rather than an empty label.
    """
    from urllib.parse import urlsplit

    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def pretty_url(url):
    """Display form of a URL with no title (spec §5.2): host without `www.`
    plus the first two path segments.

    The query is kept (spec does not mention it): for the dominant case —
    youtube.com/watch?v=ID — the query IS the identity of the link, and a
    title line reading 'youtube.com/watch' would say nothing. Ellipsis is
    the label's job (ELLIPSIZE_END, 2 lines), not this function's.
    """
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    host = parts.hostname or ""
    if host.startswith("www."):
        host = host[4:]
    segments = [seg for seg in parts.path.split("/") if seg][:2]
    out = host
    if segments:
        out += "/" + "/".join(segments)
    if parts.query:
        out += "?" + parts.query
    return out or url


class LinkCard(Gtk.Button):
    """Flat full-width card for one classified link (spec §5.2).

    `url` is the target (always the RAW url, never the display form);
    `title` is the markdown link title or None for a bare URL. The card
    never decides what to show beyond the LinkMeta classify() already
    settled (ui/AGENTS.md: widgets render, they don't decide) — a
    generic-service URL is the reader's call to render as a plain link
    instead (Q2 policy point, articles_page).
    """

    def __init__(self, url, title=None, main_window=None, activation_gate=None):
        super().__init__()
        self.url = url
        self.title = title
        self.meta = classify(url)
        self._main_window = main_window
        # Slice E (link-enrichment-v1 §7): the FEED injects a predicate
        # (ContentRenderer._activation_gated) so a press during the
        # touch-scroll glide cooldown is treated as a swipe, not a tap
        # (issues #18/#22 — same contract as video/image activation). The
        # reader passes no gate: only the feed page is gated. The widget
        # still decides nothing — it only calls what it was handed
        # (ui/AGENTS.md: widgets render, they don't decide).
        self._activation_gate = activation_gate

        self.add_css_class("card")  # house card chrome (failure_card:49)
        self.add_css_class("link-card")
        self.set_hexpand(True)
        self.set_halign(Gtk.Align.FILL)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._thumb_slot = self._build_thumb()
        row.append(self._thumb_slot)
        row.append(self._build_text())
        self.set_child(row)

        # Slice D (link-enrichment-v1 §6.2/§6.3): the texture is fetched
        # lazily by ThumbScheduler — NEVER at construction (zero fetch at
        # render time, §6.4 budget).
        self._thumb_requested = False
        self._thumb_picture = None

        self.connect("clicked", self._on_clicked)

    # ------------------------------------------------------------------
    # Thumb (link-enrichment-v1 §6.2/§6.3: lazy, scheduler-driven)
    # ------------------------------------------------------------------

    def ensure_thumb(self):
        """Fetch the service thumbnail once (idempotent). ThumbScheduler
        calls this when the card enters the viewport+margin after the
        scroll settles; a service with no deterministic thumb URL (v1:
        only YouTube has one) keeps the icon placeholder forever."""
        if self._thumb_requested:
            return
        self._thumb_requested = True
        thumb_url = getattr(self.meta, "thumb_url", None)
        if not thumb_url:
            return
        from ..renderer import ImageLoader  # lazy: renderer is heavy

        ImageLoader.load_thumb(thumb_url, self._on_thumb_ready)

    def _on_thumb_ready(self, texture):
        """Main-thread swap (ImageLoader hands back via idle_add). None =
        failure or negative-cache: keep the icon placeholder — the card
        degrades silently, no error UI (spec §6.2 step 4). The texture
        overlays the FIXED 120x68 slot, so the swap can never shift the
        layout (§6.4: "layout shift on thumb arrival: 0")."""
        if texture is None or self._thumb_picture is not None:
            return
        pic = Gtk.Picture.new_for_paintable(texture)
        pic.set_content_fit(Gtk.ContentFit.COVER)
        pic.set_can_shrink(True)
        pic.set_size_request(THUMB_WIDTH, THUMB_HEIGHT)
        self._thumb_slot.add_overlay(pic)
        self._thumb_picture = pic

    # ------------------------------------------------------------------
    # Layout (spec §5.2)
    # ------------------------------------------------------------------

    def _build_thumb(self):
        """Fixed 120x68 slot with the service icon centered (v1).

        Gtk.Overlay per spec §5.2: slice D stacks the fetched texture over
        this icon placeholder without touching the layout. The size lives in
        CODE (set_size_request) so the slot can never be squeezed by a long
        title (G13); CSS only paints the placeholder background.
        """
        slot = Gtk.Overlay()
        slot.set_size_request(THUMB_WIDTH, THUMB_HEIGHT)
        slot.add_css_class("link-card-thumb")
        icon = Gtk.Image.new_from_icon_name(resolve_icon(self.meta.icon_candidates))
        icon.set_halign(Gtk.Align.CENTER)
        icon.set_valign(Gtk.Align.CENTER)
        icon.set_pixel_size(32)
        slot.set_child(icon)
        return slot

    def _build_text(self):
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        col.set_hexpand(True)
        col.set_valign(Gtk.Align.CENTER)

        pill = Gtk.Label(label=self.meta.label)
        pill.add_css_class("link-card-service")
        pill.add_css_class("caption")
        pill.set_halign(Gtk.Align.START)
        col.append(pill)

        # Title line: the markdown title when present, else the pretty URL.
        # 2 lines max, ellipsized — never a wrap that grows the card.
        text = self.title or pretty_url(self.url)
        line = Gtk.Label(label=text)
        line.set_lines(2)
        line.set_ellipsize(Pango.EllipsizeMode.END)
        line.set_wrap(True)
        line.set_max_width_chars(1)  # G13: natural width tiny, clamp decides
        line.set_hexpand(True)
        line.set_xalign(0)
        col.append(line)

        host = host_of(self.url)
        if host:
            dim = Gtk.Label(label=host)
            dim.add_css_class("dim-label")
            dim.add_css_class("caption")
            dim.set_ellipsize(Pango.EllipsizeMode.END)
            dim.set_max_width_chars(1)
            dim.set_hexpand(True)
            dim.set_xalign(0)
            col.append(dim)
        return col

    # ------------------------------------------------------------------
    # Click (spec §5.2: Gtk.UriLauncher, failure -> window toast)
    # ------------------------------------------------------------------

    def _on_clicked(self, _btn):
        # Feed tap gating (slice E, issues #18/#22): the injected predicate
        # returns True while the feed's touch-scroll glide is cooling down —
        # that press is a swipe, so swallow the click (no launch, no toast).
        if self._activation_gate is not None and self._activation_gate():
            return
        launcher = Gtk.UriLauncher(uri=self.url)
        launcher.launch(self.get_root(), None, self._on_launch_done)

    def _on_launch_done(self, launcher, res):
        try:
            launcher.launch_finish(res)
        except Exception:
            # Never silent: a link that will not open must say so
            # (dialogs.on_open_tor_docs precedent — a None callback hid
            # the Flatpak failure entirely).
            self._toast("Could not open link")

    def _toast(self, title):
        """Toast on the host window's Adw.ToastOverlay; duck-typed
        test/main windows without add_toast stay silent (house getattr
        rule, articles_page._toast precedent)."""
        add = getattr(self._main_window, "add_toast", None)
        if callable(add):
            try:
                from gi.repository import Adw

                add(Adw.Toast(title=title))
            except Exception:
                pass
