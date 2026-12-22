"""Video stage — VID-S1/S2/S3 (strategy §3/§5).

A full-screen stage for the active video: a ``Gtk.Overlay`` placed directly
under the toast overlay so toasts stay on top. Entering the stage only
RE-PARENTS the card's video_box into the stage (the pipeline is never
touched — a GstPlayer bin cannot live in two containers). Exit restores
the box to its original parent.

VID-S2 adds OS fullscreen for the stage's root window, a chrome toggle,
and a capture-phase Escape handler that closes the stage instead of
quitting the app.

VID-S3 (strategy §5 "control chrome v3") adds the polish layer:

- Auto-hiding chrome: while the staged video plays, the chrome (top bar +
  the card's own position row, parked into a bottom chrome bar) slides
  away after 3s of no interaction; a single tap on the frame (or any
  pointer motion) reveals it again. Play/pause moves to a chrome button
  so a frame tap never conflicts with the old frame-tap toggle.
- Swipe-down-to-close: a touch drag down the frame dismisses the stage
  (parallax translate + opacity, threshold-triggered close); presses that
  start on the chrome bars are rejected so seek/buttons win.
- The card's position row travels: it is parked in the stage's bottom
  chrome while staged and restored into the card on exit (the renderer's
  position timer follows ``video._position_row``, so it keeps ticking
  wherever the row lives).
- Desktop detach (strategy Option D): ``detach()`` hosts the staged
  video_box in a separate ``Adw.Window`` — a pure reparent, same pin
  contract. Closing the detach window reattaches the box to the stage.
  The affordance is desktop-only (revealed by main.py's display-metrics
  decision), so Phosh never sees it.

The stage NEVER touches the GstPlayer pipeline (strategy §3 rule 1); all
pipeline/pin lifecycle stays in ``VideoPlayer.stage_enter``/``stage_exit``.
"""

import ast
import os

# Strategy §4 tier-1: force the cairo renderer before any GL renderer can
# claim Gdk surfaces — same pattern as renderer.py's DM_GTK4_REAL_PHASE_OK
# import-time block. This MUST run before gi.repository loads Gdk; the
# stage window is never composited so the tier-1 tier is the correct
# trade.
os.environ.setdefault(
    "GSK_RENDERER",
    ast.literal_eval(
        os.environ.get(
            "GNOSTR_FALLBACK_CAIRO",
            "'cairo'",
        )
    ),
)

from gi.repository import Gdk, Gtk  # noqa: E402


def _find_video_widget(container):
    """First _gnostr_video_widget marker in the tree (same idiom as
    VideoPlayer._find_video, but without pulling renderer.py into a cycle).
    """
    if container is None:
        return None
    if getattr(container, "_gnostr_video_widget", False):
        return container
    child = container.get_first_child()
    while child is not None:
        found = _find_video_widget(child)
        if found is not None:
            return found
        child = child.get_next_sibling()
    return None


def _parent_alive(parent):
    """True when the remembered parent is still attached to a widget tree.

    A card torn down by a feed refresh has no parent and no root — its
    staged box must not be re-attached (H6 dead-parent fallback).
    """
    if parent is None:
        return False
    try:
        return parent.get_parent() is not None or parent.get_root() is not None
    except Exception:
        return False


class VideoStage(Gtk.Overlay):
    """Full-screen video stage (strategy §3/§5).

    enter()/exit() reparent the card's video_box between the card slot
    and the stage overlay; chrome auto-hides while playing (VID-S3).
    """

    def __init__(self, on_exit=None, on_toggle_play=None):
        super().__init__()
        self._on_exit = on_exit
        self._on_toggle_play = on_toggle_play
        self._staged_box = None
        self._original_parent = None  # where the box came from (reparent target)
        self._saved_size = None  # (video, size_request, content_fit) — item 8
        # VID-S3 chrome state
        self._staged_video = None  # cached widget (survives detach reparents)
        self._prev_state_cb = None  # wrapped _video_state_cb, restored on exit
        self._state_cb = None  # bound wrapper (identity-stable for unwrap)
        self._position_row = None  # card row parked in the bottom chrome
        self._detach_win = None  # Adw.Window while detached (desktop only)
        self._fullscreen = False  # VID-S2: OS-fullscreen state of the stage
        self._swipe_dy = 0.0  # last swipe offset for threshold decisions
        self._chrome_visible = True  # revealer starts revealed
        self._chrome_timer = None  # GLib source id (1s tick)
        self._last_interaction = 0.0  # time.monotonic()

        # Full-bleed backdrop; the staged card fills it, chrome floats.
        backdrop = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        backdrop.add_css_class("video-stage-backdrop")
        backdrop.set_hexpand(True)
        backdrop.set_vexpand(True)
        self.set_child(backdrop)

        # Container the staged video_box is appended to.
        self.content_slot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.content_slot.set_hexpand(True)
        self.content_slot.set_vexpand(True)
        self.content_slot.set_valign(Gtk.Align.FILL)
        backdrop.append(self.content_slot)

        # --- VID-S3 chrome (strategy §5: exit top-left, play/pause on the
        # chrome, position row parked bottom; fade after 3s idle) ---
        top_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        top_bar.add_css_class("osd")
        top_bar.set_margin_start(6)
        top_bar.set_margin_end(6)
        top_bar.set_margin_top(6)
        top_bar.set_margin_bottom(6)

        self.exit_button = Gtk.Button.new_from_icon_name("window-close-symbolic")
        self.exit_button.set_tooltip_text("Close video")
        # §7 touch target: 44px minimum hit area on the phone.
        self.exit_button.set_size_request(44, 44)
        self.exit_button.add_css_class("flat")
        top_bar.append(self.exit_button)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        top_bar.append(spacer)

        # VID-S3: play/pause lives on the chrome — the frame tap is now
        # reveal-only while staged, so the two never conflict.
        self.play_button = Gtk.Button.new_from_icon_name("media-playback-start-symbolic")
        self.play_button.set_size_request(44, 44)
        self.play_button.add_css_class("flat")
        self.play_button.set_tooltip_text("Play/Pause")
        top_bar.append(self.play_button)

        # VID-S3 Option D: detach-to-window is a desktop affordance;
        # main.py reveals it only when not on a phone form factor.
        self.detach_button = Gtk.Button.new_from_icon_name("window-new-symbolic")
        self.detach_button.set_size_request(44, 44)
        self.detach_button.add_css_class("flat")
        self.detach_button.set_tooltip_text("Detach to window")
        self.detach_button.set_visible(False)
        top_bar.append(self.detach_button)

        # VID-S2: OS-fullscreen toggle lives in the stage chrome (the card
        # row's fullscreen button is hidden while staged).
        self.fullscreen_button = Gtk.Button.new_from_icon_name("view-fullscreen-symbolic")
        self.fullscreen_button.set_size_request(44, 44)
        self.fullscreen_button.add_css_class("flat")
        self.fullscreen_button.set_tooltip_text("Fullscreen")
        top_bar.append(self.fullscreen_button)

        self._top_revealer = Gtk.Revealer()
        self._top_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_UP)
        self._top_revealer.set_transition_duration(200)
        self._top_revealer.set_valign(Gtk.Align.START)
        self._top_revealer.set_hexpand(True)
        self._top_revealer.set_halign(Gtk.Align.FILL)
        self._top_revealer.set_reveal_child(True)
        self._top_revealer.set_child(top_bar)

        # Bottom chrome: hosts the card's own position row while staged
        # (seek + time + mute + expand stay in one place, per chrome v1).
        self._bottom_holder = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self._bottom_holder.add_css_class("osd")
        self._bottom_holder.set_hexpand(True)
        self._bottom_holder.set_halign(Gtk.Align.FILL)
        self._bottom_revealer = Gtk.Revealer()
        self._bottom_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self._bottom_revealer.set_transition_duration(200)
        self._bottom_revealer.set_valign(Gtk.Align.END)
        self._bottom_revealer.set_hexpand(True)
        self._bottom_revealer.set_halign(Gtk.Align.FILL)
        self._bottom_revealer.set_reveal_child(False)
        self._bottom_revealer.set_child(self._bottom_holder)

        self.add_overlay(self._top_revealer)
        self.add_overlay(self._bottom_revealer)

        self.exit_button.connect("clicked", self._on_exit_clicked)
        self.play_button.connect("clicked", self._on_play_clicked)
        self.detach_button.connect("clicked", self._on_detach_clicked)
        self.fullscreen_button.connect("clicked", self._on_fullscreen_clicked)

        self.set_visible(False)
        self.set_can_focus(True)

        # VID-S2: capture-phase Escape closes the stage instead of quitting
        # the app. Capture fires before the window/controller default
        # handler; returning True claims the key.
        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_ctrl)

        # VID-S3: swipe-down-to-close. Touch-only so desktop mouse drags
        # (and the position row's own drag-to-seek) are never hijacked;
        # presses starting on the chrome bars are rejected in drag-begin.
        swipe = Gtk.GestureDrag()
        swipe.set_touch_only(True)
        swipe.connect("drag-begin", self._on_drag_begin)
        swipe.connect("drag-update", self._on_drag_update)
        swipe.connect("drag-end", self._on_drag_end)
        self.add_controller(swipe)

        # Any pointer motion counts as an interaction (reveal + timer reset).
        motion_ctrl = Gtk.EventControllerMotion()
        motion_ctrl.connect("motion", lambda *_args: self._interact())
        self.add_controller(motion_ctrl)

    def enter(self, video_box):
        """Host ``video_box`` full-screen. Returns True if entered.

        Pure reparent: the box is removed from its current parent (the
        card) and appended to the stage's content slot. Card-fixed sizing
        (video size_request + FILL fit) is cleared for the stage so the
        contain-fit cascade actually fills the screen.
        """
        if video_box is None or self._staged_box is not None:
            return False
        self._original_parent = video_box.get_parent()
        if self._original_parent is not None:
            self._original_parent.remove(video_box)
        video_box.set_hexpand(True)
        video_box.set_vexpand(True)
        self.content_slot.append(video_box)
        self._staged_box = video_box
        self._saved_size = self._relax_for_stage(video_box)
        self.set_visible(True)
        # VID-S3 chrome wiring: park the card's seek row into the bottom
        # chrome, wrap the state callback (play/pause icon + auto-hide),
        # and start with chrome visible + timer armed.
        self._park_position_row(video_box)
        self._wrap_state_cb(video_box)
        self._reveal_chrome()
        self.grab_focus()
        return True

    def exit(self):
        """Return the staged card to its remembered parent and hide.

        Dead-parent fallback (H6): if the card was torn down while staged,
        the box is dropped instead of re-attached — the pipeline is left to
        the normal pause/eviction path (stage_exit clears _staged in a
        finally, so the next viewport sweep pauses the orphan). The box is
        only destroyed when its pipeline is already gone.
        """
        box = self._staged_box
        if box is None:
            return False
        # VID-S3: closing while detached returns the box to the stage
        # first, then follows the normal exit path below.
        if getattr(self, "_detach_win", None) is not None:
            self._on_detach_close()
        if getattr(self, "_fullscreen", False):
            # VID-S2: staged-fullscreen ends with the stage — dropping out
            # of the stage never leaves the window stuck fullscreened.
            self._set_fullscreen(False)
        parent = self._original_parent
        self._staged_box = None
        self._original_parent = None
        self._disarm_chrome_timer()
        self._unwrap_state_cb()
        self._hide_chrome()
        try:
            self._restore_for_card(box)
            self._unpark_position_row(box)
            box.set_hexpand(False)
            box.set_vexpand(False)
            box.set_opacity(1.0)  # VID-S3: undo swipe fade
            current = box.get_parent()
            if current is not None:
                current.remove(box)
            if _parent_alive(parent):
                parent.append(box)
            else:
                video = _find_video_widget(box)
                if video is not None and getattr(video, "_pipeline", None) is None:
                    box.destroy()
        finally:
            self.set_visible(False)
        return True

    def is_staged(self):
        return self._staged_box is not None

    def staged_box(self):
        """The hosted video_box (None when nothing is staged)."""
        return self._staged_box

    def staged_video(self):
        """The staged GstGL video widget (used by the pin-flag lifecycle).

        VID-S3: prefer the widget cached at enter() — while detached the
        box lives in the detach window, outside content_slot, and a tree
        scan would miss it.
        """
        cached = getattr(self, "_staged_video", None)
        if cached is not None:
            return cached
        return _find_video_widget(self.content_slot)

    def _relax_for_stage(self, video_box):
        """Item 8: stash the video widget's caps-driven size_request and
        FILL content-fit, then clear them for contain-fit sizing.
        """
        video = _find_video_widget(video_box)
        if video is None:
            return None
        saved = (video, video.get_size_request(), video.get_content_fit())
        video.set_size_request(-1, -1)
        video.set_content_fit(Gtk.ContentFit.CONTAIN)
        return saved

    def _restore_for_card(self, video_box):
        """Item 8: put the saved size_request/content_fit back on exit."""
        saved = self._saved_size
        if saved is None:
            return
        video, size_request, content_fit = saved
        video.set_size_request(size_request[0], size_request[1])
        video.set_content_fit(content_fit)

    # ------------------------------------------------------------------
    # VID-S3 chrome: auto-hide, tap-reveal, play/pause button
    # ------------------------------------------------------------------

    def _park_position_row(self, video_box):
        """Move the card's seek row into the stage's bottom chrome.

        The renderer saves the row on the video (``_position_row``) when
        its position timer starts — the timer follows that reference, so
        seeking keeps working after the move. Fallback: scan video_box for
        the box holding a Gtk.Scale (belt; skipped when mocks are foreign
        types).
        """
        video = _find_video_widget(video_box)
        row = getattr(video, "_position_row", None) if video is not None else None
        if row is None or row.get_parent() is not video_box:
            row = None
            try:
                for child in video_box:
                    if not isinstance(child, Gtk.Box):
                        continue
                    for inner in child:
                        if isinstance(inner, Gtk.Scale):
                            row = child
                            break
                    if row is not None:
                        break
            except TypeError:
                row = None
        if row is None:
            return
        video_box.remove(row)
        self._bottom_holder.append(row)
        self._position_row = row
        if video is not None:
            # The renderer's position timer follows video._position_row —
            # keep it pointing at the parked row even when the timer had
            # not started yet at enter time.
            video._position_row = row

    def _unpark_position_row(self, video_box):
        """Return the parked seek row into the card, right after the video
        area (its original slot in the child order).
        """
        row = self._position_row
        self._position_row = None
        if row is None:
            return
        parent = row.get_parent()
        if parent is not None:
            parent.remove(row)
        first = video_box.get_first_child()
        if first is not None:
            video_box.insert_child_after(row, first)
        else:
            video_box.append(row)

    def _wrap_state_cb(self, video_box):
        """Intercept the player's state callback while staged.

        ``VideoPlayer.stage_enter`` wires ``_video_state_cb`` to the
        window's idle-inhibit sync just before calling enter(); wrapping
        it here gives the chrome its play/pause icon + auto-hide arming
        without duplicating the inhibit contract. stage_exit clears the
        cb in its finally afterwards, so the restore is defensive only.
        """
        video = _find_video_widget(video_box)
        if video is None:
            return
        self._staged_video = video
        self._prev_state_cb = getattr(video, "_video_state_cb", None)
        # Keep ONE bound wrapper: bound methods compare `is`-different on
        # every attribute access, so unwrap must test the stored object.
        self._state_cb = self._on_player_state
        video._video_state_cb = self._state_cb
        self._update_play_icon()

    def _unwrap_state_cb(self):
        video = self._staged_video
        self._staged_video = None
        if video is not None and getattr(video, "_video_state_cb", None) is self._state_cb:
            video._video_state_cb = self._prev_state_cb
        self._prev_state_cb = None
        self._state_cb = None

    def _on_player_state(self):
        """Staged-player state change: icon, auto-hide arm/hold, then the
        window's own sync callback (idle inhibit). Errors are the
        renderer's business, not the chrome's.
        """
        import time as _time

        self._last_interaction = _time.monotonic()
        self._update_play_icon()
        video = self._staged_video
        if video is not None and getattr(video, "_is_playing", False):
            self._arm_chrome_timer()
        else:
            # Paused: chrome stays put (controls are wanted when paused).
            self._reveal_chrome()
        cb = self._prev_state_cb
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    def _update_play_icon(self):
        video = self._staged_video
        playing = bool(video is not None and getattr(video, "_is_playing", False))
        self.play_button.set_icon_name(
            "media-playback-pause-symbolic" if playing else "media-playback-start-symbolic"
        )

    def frame_tap(self):
        """A single tap on the staged frame.

        VID-S3 contract: reveal chrome (and defer the fade) — play/pause
        is deliberately NOT toggled here; that moved to the chrome's
        play button so the two gestures can't conflict.
        """
        if self._staged_box is None:
            return
        self._interact()

    def _interact(self):
        import time as _time

        self._last_interaction = _time.monotonic()
        if self._staged_box is not None and not self._chrome_visible:
            self._reveal_chrome()

    def _reveal_chrome(self):
        self._chrome_visible = True
        self._top_revealer.set_reveal_child(True)
        if self._bottom_holder.get_first_child() is not None:
            self._bottom_revealer.set_reveal_child(True)
        self._arm_chrome_timer()

    def _hide_chrome(self):
        self._chrome_visible = False
        self._top_revealer.set_reveal_child(False)
        self._bottom_revealer.set_reveal_child(False)

    def _arm_chrome_timer(self):
        """One 1s tick, cheap; the tick itself decides whether enough
        idle time has passed to hide (a per-interaction source churn
        under constant mouse motion is worse). Plays only while the
        staged player is playing — paused chrome stays.
        """
        if self._chrome_timer is not None:
            return
        video = self._staged_video
        if video is None or not getattr(video, "_is_playing", False):
            return
        from gi.repository import GLib

        self._chrome_timer = GLib.timeout_add_seconds(1, self._chrome_tick)

    def _chrome_tick(self):
        import time as _time

        video = self._staged_video
        if video is None or not getattr(video, "_is_playing", False) or not self._chrome_visible:
            self._chrome_timer = None
            return False
        if _time.monotonic() - self._last_interaction < 3.0:
            return True  # still interacting — keep waiting, no source churn
        self._hide_chrome()
        self._chrome_timer = None
        return False

    def _disarm_chrome_timer(self):
        timer = self._chrome_timer
        self._chrome_timer = None
        if timer is None:
            return
        try:
            from gi.repository import GLib

            GLib.Source.remove(timer)
        except Exception:
            pass

    def _on_play_clicked(self, _button):
        self._interact()
        if self._on_toggle_play is not None:
            self._on_toggle_play()
        self._update_play_icon()

    # ------------------------------------------------------------------
    # VID-S3 swipe-down-to-close (strategy §5: "swipe down on the frame")
    # ------------------------------------------------------------------

    def _in_bar_zone(self, x, y):
        """True if a press at stage coords (x, y) starts on a revealed
        chrome bar — those drags belong to the bar (seek/buttons), not
        the swipe. A concealed revealer has no allocation, so hidden
        chrome never swallows a swipe.
        """
        for revealer in (self._top_revealer, self._bottom_revealer):
            if revealer is None or not revealer.get_reveal_child():
                continue
            alloc = revealer.get_allocation()
            if alloc is None:
                continue
            if alloc.x <= x < alloc.x + alloc.width and alloc.y <= y < alloc.y + alloc.height:
                return True
        return False

    def _on_drag_begin(self, gesture, start_x, start_y):
        self._swipe_dy = 0.0
        if self._staged_box is None:
            gesture.reject_sequence()
            return
        if self._in_bar_zone(start_x, start_y):
            gesture.reject_sequence()

    def _on_drag_update(self, gesture, offset_x, offset_y):
        self._swipe_dy = offset_y
        if offset_y > 0 and self._staged_box is not None:
            # Dismissal preview: gentle fade as the drag drops. (No visual
            # translate — GTK4 widgets expose no translate property and
            # set_child_transform is not introspectable in the //51
            # runtime; opacity is the real-API subset that works.)
            self._staged_box.set_opacity(max(0.5, 1.0 - offset_y / 600.0))

    def _on_drag_end(self, gesture, offset_x, offset_y):
        if self._staged_box is not None:
            self._staged_box.set_opacity(1.0)
        # Down-dominant drag past ~100px closes; anything less snaps back
        # and behaves like a tap (renderer's click handler reveals chrome).
        if offset_y >= 100.0 and offset_y >= abs(offset_x):
            self._request_close()

    # ------------------------------------------------------------------
    # VID-S3 desktop detach — strategy Option D (desktop-only affordance)
    # ------------------------------------------------------------------

    def set_detach_available(self, available):
        """main.py reveals the detach button only on non-phone display
        metrics; Phosh never sees it."""
        self.detach_button.set_visible(bool(available))

    def _on_detach_clicked(self, _button):
        self.detach()

    def detach(self):
        """Host the staged video_box in a separate Adw.Window.

        Same reparent-only contract as enter(): the pipeline is never
        touched, the pin flags and idle inhibit stay held. The card's
        seek row is returned to the box first so the detach window shows
        the full card chrome. Closing the window reattaches to the stage.
        """
        if self._staged_box is None or self._detach_win is not None:
            return False
        from gi.repository import Adw

        box = self._staged_box
        self._unpark_position_row(box)
        # The box lives in content_slot, not directly on the overlay —
        # remove it from its real parent (gtk_overlay_remove on a
        # grandchild would Gtk-CRITICAL and silently fail to reparent).
        parent = box.get_parent()
        if parent is not None:
            parent.remove(box)
        win = Adw.Window()
        win.set_title("gnostr video")
        win.set_default_size(800, 450)
        root = self.get_root()
        if root is not None and hasattr(root, "set_transient_for"):
            win.set_transient_for(root)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        header = Gtk.HeaderBar()
        close_btn = Gtk.Button.new_from_icon_name("window-close-symbolic")
        close_btn.connect("clicked", lambda *_a: win.close())
        header.pack_end(close_btn)
        content.append(header)
        box.set_hexpand(True)
        box.set_vexpand(True)
        content.append(box)
        win.set_content(content)
        win.connect("close-request", self._on_detach_close)
        self._detach_win = win
        self.set_visible(False)
        win.present()
        return True

    def _on_detach_close(self, *_args):
        """Close-request (or exit-while-detached): reattach the box to the
        stage and re-park its seek row into the bottom chrome."""
        win = self._detach_win
        self._detach_win = None
        box = self._staged_box
        if box is not None:
            parent = box.get_parent()
            if parent is not None:
                parent.remove(box)
            self.content_slot.append(box)
            self._park_position_row(box)
            self.set_visible(True)
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass
        return False

    def _on_exit_clicked(self, _button):
        self._request_close()

    def _request_close(self):
        """Single funnel for every stage-close request (chrome ✕ button,
        Escape, Alt+Left, swipe-down). The window's Alt+Left handler runs
        even while the stage is open, so the same stage-close decision must
        also live there (interlock below) — both paths end here.

        The renderer's ``VideoPlayer.stage_exit`` owns the pin-flag and
        callback lifecycle, so the card's next tap re-triggers
        ``_on_expand`` (stage_enter) instead of firing a button-less
        gesture. Without that callback (stage built without wiring) fall
        back to this widget's own ``exit()`` so the chrome is never a
        dead end.
        """
        if self._on_exit is not None:
            self._on_exit()
            return
        self.exit()

    # ------------------------------------------------------------------
    # VID-S2 OS-fullscreen for the stage's root window
    # ------------------------------------------------------------------

    def _stage_window(self):
        """The fullscreen-capable root window the stage lives in (or None)."""
        try:
            win = self.get_root()
        except Exception:
            return None
        if win is not None and hasattr(win, "fullscreen"):
            return win
        return None

    def _set_fullscreen(self, on):
        """Toggle OS fullscreen on the stage's window and swap the button
        icon. A real ``window.fullscreen()`` call, not a flag (strategy §5:
        "a real gtk_window_fullscreen() call, not a CSS pseudo-maximize").
        """
        win = self._stage_window()
        if win is None:
            return False
        try:
            if on:
                win.fullscreen()
            else:
                win.unfullscreen()
        except Exception:
            return False
        self._fullscreen = on
        self.fullscreen_button.set_icon_name(
            "view-restore-symbolic" if on else "view-fullscreen-symbolic"
        )
        self.fullscreen_button.set_tooltip_text(
            "Exit fullscreen" if on else "Fullscreen"
        )
        return True

    def _on_fullscreen_clicked(self, _button):
        self._interact()
        self._set_fullscreen(not self._fullscreen)

    def _on_key_pressed(self, _ctrl, key, _keycode, state):
        """Capture-phase key filter for the stage (VID-S2).

        A capture-phase controller on the overlay fires before the window's
        own key handling, so Escape can be claimed instead of letting it
        reach the app's quit path. Only the exact keys the strategy names
        are claimed — Escape closes the stage, Alt+Left closes the stage
        *and* swallows the gesture so it cannot also navigate the feed
        (interlock); every other key returns False and stays untouched.
        """
        if key == Gdk.KEY_Escape:
            if self._staged_box is not None:
                self._request_close()
                return True
            return False
        if key == Gdk.KEY_Left and (state & Gdk.ModifierType.ALT_MASK):
            if self._staged_box is not None:
                self._request_close()
                return True
        return False
