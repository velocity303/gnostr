"""ThumbScheduler — lazy near-viewport thumb loading (spec
docs/specs/link-enrichment-v1.md §6.3).

Zero fetch at render time: LinkCards register on construction and only
fetch once the scroll has SETTLED with the card inside the viewport +/- one
viewport height of margin. The debounce mirrors FeedView's settle pattern
(feed_view.py:199 SCROLL_SETTLE_MS): every ``vadjustment::value-changed``
restarts a one-shot timer, so a fast flick past a card never triggers its
GET (spec §6.4: "network per thumb <= 1 GET/session", "zero fetch during
scroll").

The decision layer is GTK-free by injection: the timer is a parameter
(the default is GLib.timeout_add), so the debounce contract is testable
headless with a fake timer — the ``util/scroll_gate.py`` /
``test_scroll_gate.py`` doctrine (ui/AGENTS.md).
"""

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib  # noqa: E402

__all__ = ["ThumbScheduler", "SCROLL_SETTLE_MS", "VIEWPORT_MARGIN_VIEWS"]

# Spec §6.3: 150 ms after the last scroll tick. FeedView uses 200 ms for
# video pause (a different budget); the thumb sweep is pure Python + a
# scandir, so 150 keeps first-paint snappy without ever firing mid-scroll.
SCROLL_SETTLE_MS = 150

# Prefetch one viewport ahead/behind (spec §6.3: "viewport + 1 viewport
# margin") — nothing more, or a long feed would fetch the whole page.
VIEWPORT_MARGIN_VIEWS = 1.0


class _GLibTimer:
    """Default timer: one-shot GLib timeouts on the main context."""

    def schedule(self, ms, callback):
        return GLib.timeout_add(ms, callback)

    def cancel(self, handle):
        GLib.source_remove(handle)


class ThumbScheduler:
    """One per scrolled window (spec §6.3). Cards call ``register()`` at
    construction; the sweep calls ``card.ensure_thumb()`` (idempotent) for
    every live card inside the viewport+margin once scrolling settles."""

    def __init__(self, scrolled, timer=None):
        self._scrolled = scrolled
        self._timer = timer if timer is not None else _GLibTimer()
        self._cards = []
        self._pending = None
        vadj = scrolled.get_vadjustment()
        # value-changed is the scroll signal (feed_view.py:161 lesson:
        # "changed" fires on upper changes, not scrolls) — but "changed" is
        # connected too: it fires when `upper` grows during the FIRST
        # allocation (map-time), which moves no value and would otherwise
        # leave the initial sweep blind on a page that never scrolls.
        vadj.connect("value-changed", self._on_scroll_tick)
        vadj.connect("changed", self._on_scroll_tick)

    # ------------------------------------------------------------------
    # registration
    # ------------------------------------------------------------------

    def register(self, card):
        """Cards call this on construction (spec §6.3)."""
        self._cards.append(card)

    # ------------------------------------------------------------------
    # debounce (the testable core)
    # ------------------------------------------------------------------

    def note_scroll(self):
        """Restart the settle timer: the sweep fires SCROLL_SETTLE_MS after
        the LAST tick — zero fetches during scroll."""
        if self._pending is not None:
            self._timer.cancel(self._pending)
        self._pending = self._timer.schedule(SCROLL_SETTLE_MS, self._on_settle)

    def _on_scroll_tick(self, *_args):
        self.note_scroll()

    def _on_settle(self):
        self._pending = None
        self.sweep()
        return False  # one-shot; the next tick re-arms

    # ------------------------------------------------------------------
    # sweep
    # ------------------------------------------------------------------

    def sweep(self):
        """Fetch thumbs for live cards inside the viewport+margin. Dead
        cards (rebuilt away by the collapse toggle) are dropped here — the
        only place holding their references."""
        live = []
        for card in self._cards:
            if card.get_parent() is None:
                continue
            live.append(card)
            if self.is_visible(card):
                card.ensure_thumb()
        self._cards = live

    def is_visible(self, card):
        """translate_coordinates intersection with the viewport rect +/-
        one viewport height (the VideoPlayer.scan_viewport pattern,
        renderer.py:2670). Unlaid-out widgets (None coords, height 0) are
        NOT visible — the next settle sweep retries them once the frame is
        allocated."""
        try:
            vp_h = self._scrolled.get_height()
            pos = card.translate_coordinates(self._scrolled, 0, 0)
        except Exception:
            return False
        if pos is None or vp_h <= 0:
            return False
        h = card.get_height()
        if h <= 0:
            return False
        margin = vp_h * VIEWPORT_MARGIN_VIEWS
        y = pos[1]
        return (y < vp_h + margin) and (y + h > -margin)
