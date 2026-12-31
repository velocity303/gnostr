"""FailureCard — the plain-language failure card (NIPW-UA avenue 3.7).

Spec: docs/specs/legible-failures-v1.md. Doctrine (spec §0): the card is the
ONE surface every publish/subscribe failure renders through — one plain
sentence per line, no relay names, no protocol vocabulary. Raw OK/CLOSED
frames appear ONLY inside the Details drawer, so power users lose nothing
while first-time users never see jargon.

All copy comes from gnostr.failure_copy (a pure stdlib engine); this module
adds no strings of its own beyond the widget skeleton. compose_lines() is a
module-level pure function so tier-1 tests can exercise the exact assembly
the card paints without constructing GTK (under the mock-gi harness the
class body below is skipped, but module-level defs stay real).

GNOSTR-RELAYSTATUS-FIX narrowed that doctrine for recurring connection/sync
noise: a device backlog with no live failure no longer paints this card (it
rides the sidebar relay-status indicator instead). The card stays reserved for
genuine one-shot failures — the user's own action was refused, or signing or
saving itself failed.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gtk, Pango  # noqa: E402

from gnostr import failure_copy as fc  # noqa: E402


class FailureCard(Gtk.Box):
    """Docked card above the content stack: headline, one-sentence body, a
    state line (queue count / fan-out), and Retry now · Later · Details.

    main.py injects the retry behaviour (set_retry_handler); the card itself
    decides nothing about failures — it renders what failure_copy composes
    from the client's own classification (ui/AGENTS.md: widgets render, they
    do not decide).
    """

    def __init__(self, main_window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.main_window = main_window
        self._retry_handler = None
        self._kind = "publish"
        self._event_id = None
        self._active_failure = False
        self._queued = 0
        self._frames = []
        self._pending = ("", "", "")  # (label, message, extra state inputs)
        self._sent = 0
        self._total = 0

        self.add_css_class("card")
        self.set_margin_start(12)
        self.set_margin_end(12)
        self.set_margin_top(8)
        self.set_margin_bottom(0)

        # G13 wrap contract (same as the details drawer below and the
        # sidebar relay log): wrap=True alone still reports the longest
        # word as MIN width, so a long unbreakable token in any of these
        # labels would stretch AdwToastOverlay past the 540 px FLX1
        # viewport (t_9776bfb7: "requested 650 px, 540 px available").
        # WORD_CHAR lets a lone long word break mid-token;
        # max_width_chars(1) collapses the natural width so the card
        # fills the row instead of stretching it.
        #
        # CRITICAL: the enum must be Pango.WrapMode, NOT Gtk.WrapMode —
        # Gtk.WrapMode is the GTK3 legacy enum and passing it to
        # GtkLabel.set_wrap_mode silently disables the contract (label
        # min width becomes the full natural width; measured on GTK
        # 4.20.4: 756 px vs 17 px). t_9776bfb7 root cause.
        self._headline = Gtk.Label(xalign=0)
        self._headline.add_css_class("heading")
        self._headline.set_wrap(True)
        self._headline.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self._headline.set_max_width_chars(1)

        self._body = Gtk.Label(xalign=0)
        self._body.set_wrap(True)
        self._body.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self._body.set_max_width_chars(1)

        self._state = Gtk.Label(xalign=0)
        self._state.add_css_class("dim-label")
        self._state.set_wrap(True)
        self._state.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self._state.set_max_width_chars(1)

        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._retry_btn = Gtk.Button(label=fc.ACTION_RETRY)
        self._retry_btn.add_css_class("suggested-action")
        self._retry_btn.connect("clicked", self._on_retry_clicked)
        self._later_btn = Gtk.Button(label=fc.ACTION_LATER)
        self._later_btn.add_css_class("flat")
        self._later_btn.connect("clicked", self._on_later_clicked)
        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        buttons.append(self._retry_btn)
        buttons.append(self._later_btn)
        buttons.append(spacer)

        # Details drawer: the ONLY place a protocol frame is ever painted.
        # Wrap contract copied from the sidebar relay log (G13): max_width_chars
        # =1 collapses the natural width so a long wss:// line wraps on a phone
        # instead of stretching the card.
        self._expander = Gtk.Expander(label=fc.ACTION_DETAILS)
        details_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._details_label = Gtk.Label(xalign=0)
        # .monospace CSS class (GTK 4.0 built-in) — Label.set_monospace() is
        # GTK 4.30 and crashes on the phone's older org.gnome.Platform.
        self._details_label.add_css_class("monospace")
        self._details_label.set_selectable(True)
        self._details_label.set_wrap(True)
        self._details_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self._details_label.set_max_width_chars(1)
        self._details_label.set_hexpand(True)
        details_box.append(self._details_label)
        self._expander.set_child(details_box)

        self.append(self._headline)
        self.append(self._body)
        self.append(self._state)
        self.append(buttons)
        self.append(self._expander)

        self.set_visible(False)

    # --- public API (main.py handlers) ---

    def set_retry_handler(self, handler):
        """main.py injects 'Retry now' behaviour here (flush queue + re-REQ
        refused subs). Keeping the action outside the widget keeps copy and
        client policy out of the UI layer."""
        self._retry_handler = handler

    def show_publish_failure(
        self, *, label, message, relay_url, sent, total, queued, frames, event_id=None
    ):
        headline, body, state = fc.compose_lines(
            label, message, kind="publish", sent=sent, total=total, queued=queued
        )
        self._kind = "publish"
        self._event_id = event_id
        self._active_failure = True
        self._queued = queued
        self._sent = sent
        self._total = total
        self._paint(headline, body, state, frames)

    def show_subscribe_failure(self, *, relay_url, reason, frames):
        headline, body, state = fc.compose_lines("", "", kind="subscribe")
        self._kind = "subscribe"
        self._event_id = None
        self._active_failure = True
        self._paint(headline, body, state, frames)

    def show_signer_failure(self):
        headline, body, state = fc.compose_lines("", "", kind="signer")
        self._kind = "signer"
        self._event_id = None
        self._active_failure = True
        self._paint(headline, body, state, [])

    def set_queue_count(self, count):
        count = int(count or 0)
        self._queued = count
        if count <= 0:
            if not self._active_failure:
                self.set_visible(False)
            return
        if not self._active_failure:
            # GNOSTR-RELAYSTATUS-FIX: a device backlog with no live failure is
            # recurring CONNECTION noise (posts waiting because no sync server
            # answered). It used to paint this card on every auto-retry round,
            # which is exactly the window-disrupting popup the relay-status
            # work removes — the status-bar indicator carries waiting posts
            # now, so the card stays hidden until a genuine one-shot failure.
            return

    def dismiss_for(self, event_id):
        """An accepted publish settles exactly the failure it belongs to."""
        if event_id and self._event_id == event_id:
            self._reset()
            self.set_visible(False)

    # --- internals ---

    def _paint(self, headline, body, state, frames):
        self._headline.set_text(headline)
        self._body.set_text(body)
        self._state.set_text(state)
        self._state.set_visible(bool(state))
        lines = fc.details_lines(frames)
        self._frames = list(frames or [])
        self._expander.set_visible(bool(lines))
        if lines:
            self._details_label.set_text("\n".join(lines))
        self._expander.set_expanded(False)
        # Retry now only makes sense when there is something to retry:
        # queued events (publish) or refused subs (subscribe). A signer
        # failure has nothing on the wire to re-send.
        retryable = (self._kind == "subscribe") or (
            self._kind == "publish" and self._queued > 0
        )
        self._retry_btn.set_visible(retryable)
        self.set_visible(True)

    def _reset(self):
        self._active_failure = False
        self._kind = "publish"
        self._event_id = None
        self._sent = 0
        self._total = 0

    def _on_retry_clicked(self, _btn):
        if self._retry_handler is not None:
            self._retry_handler()

    def _on_later_clicked(self, _btn):
        # 'Later' hides the card, never the queue: the signed events stay in
        # the outbox and the state line re-appears with the next failure or
        # queue change.
        self.set_visible(False)
