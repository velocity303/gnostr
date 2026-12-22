"""VID-S1/VID-S2: VideoStage — the in-app expand overlay with OS fullscreen
toggle (video-fullscreen strategy Phases 1-2, Tier A).

A window-wide dark overlay that hosts one video card at expanded size. The
card's whole video_box is reparented into the stage and returned to its
remembered parent on exit — reparent only, the GStreamer pipeline is never
touched (pipeline lifetime is sacred).

Phase 2 adds the window-level chrome:
- fullscreen toggle button (``window.fullscreen()`` on the stage's root —
  a real GTK call, not just a flag; icon swaps to view-restore-symbolic);
- Escape closes the stage (then un-fullscreens via exit());
- Alt+Left BACK-NAV INTERLOCK: while staged, the desktop back gesture
  closes the stage instead of popping the feed page underneath — the
  handler runs at CAPTURE phase, so Adw.NavigationView (PR #122 chrome)
  never sees the key. On Phosh there is no keyboard: the always-visible
  exit button carries the same contract.
Idle inhibit lives in MainWindow._sync_video_idle_inhibit (main.py); the
renderer routes staged play/pause transitions through it — this widget
stays cache-agnostic.

Public API:
    stage.enter(video_box)  -> reparent the card in, show the overlay
    stage.exit()            -> return the card to its card, hide the overlay
                               (and un-fullscreen if staged-fullscreen)
    stage.is_staged()       -> True while a card is hosted
    stage.staged_video()    -> the inner video widget (or None)

Pin-flag bookkeeping (``player._staged``, LRU touch) lives in
VideoPlayer.stage_enter / stage_exit (renderer.py) — this widget stays
cache-agnostic so it imports and reasons about nothing but GTK.
"""

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gtk  # noqa: E402


def _find_video_widget(root):
    """Depth-first search for the live video widget inside a card box.

    Matches on the ``_gnostr_video_widget`` tag the nv12 tier stamps at
    build time (same marker VideoPlayer._find_video uses); a Gtk.Picture
    with no tag is NOT assumed — only tagged widgets qualify.
    """
    stack = [root]
    while stack:
        widget = stack.pop()
        if getattr(widget, "_gnostr_video_widget", False):
            return widget
        try:
            stack.extend(widget)
        except TypeError:
            pass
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
    """Dark full-window overlay hosting one expanded video card."""

    def __init__(self, on_exit=None):
        super().__init__()
        self._staged_box = None
        self._original_parent = None
        self._saved_size = None
        self._on_exit = on_exit
        # Hidden until enter(). GTK4 has no show_all cascade — an explicit
        # set_visible(False) here survives the window's initial show pass.
        self.set_visible(False)

        backdrop = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        backdrop.add_css_class("video-stage-backdrop")

        top_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        top_bar.set_margin_top(8)
        top_bar.set_margin_bottom(4)
        top_bar.set_margin_start(8)
        top_bar.set_margin_end(8)
        # 44px touch floor (house pattern: size_request + CSS min via the
        # .touch-target class used across the video controls).
        self.exit_button = Gtk.Button.new_from_icon_name("window-close-symbolic")
        self.exit_button.set_size_request(44, 44)
        self.exit_button.add_css_class("flat")
        self.exit_button.add_css_class("touch-target")
        self.exit_button.set_tooltip_text("Exit expanded view")
        self.exit_button.connect("clicked", self._on_exit_clicked)
        # VID-S2: OS fullscreen toggle, right-aligned in the top bar next to
        # the exit button (spacer pushes the control cluster to the edge).
        self._fullscreen = False
        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        top_bar.append(spacer)
        self.fullscreen_button = Gtk.Button.new_from_icon_name("view-fullscreen-symbolic")
        self.fullscreen_button.set_size_request(44, 44)
        self.fullscreen_button.add_css_class("flat")
        self.fullscreen_button.add_css_class("touch-target")
        self.fullscreen_button.set_tooltip_text("Fullscreen")
        self.fullscreen_button.connect("clicked", self._on_fullscreen_clicked)
        top_bar.append(self.fullscreen_button)
        top_bar.append(self.exit_button)

        self.content_slot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.content_slot.set_vexpand(True)

        backdrop.append(top_bar)
        backdrop.append(self.content_slot)
        self.set_child(backdrop)

        # VID-S2 keyboard chrome (desktop-only affordance; Phosh relies on
        # the always-visible exit button). CAPTURE phase: while the stage is
        # visible these keys close the stage and never reach the feed page's
        # Adw.NavigationView underneath — the back-nav interlock (PR #122
        # contract: back must close the stage, not pop the feed page).
        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_ctrl)

    # ------------------------------------------------------------------ API

    def enter(self, video_box):
        """Reparent video_box into the stage and show the overlay.

        Sizing per strategy item 8: the card's fixed size_request (set by
        on_ready from the negotiated caps) is cleared for the stage and
        restored on exit; the video widget gets hexpand/vexpand and
        content-fit=contain so it letterboxes instead of cropping.
        """
        if self._staged_box is not None or video_box is None:
            return False
        parent = video_box.get_parent()
        if parent is not None:
            parent.remove(video_box)
        self._staged_box = video_box
        self._original_parent = parent
        self._saved_size = self._relax_for_stage(video_box)
        video_box.set_hexpand(True)
        video_box.set_vexpand(True)
        # The card box appended video_area last, so re-appending on exit
        # restores the original child order.
        self.content_slot.append(video_box)
        self.set_visible(True)
        # VID-S2: key events target the focus widget. Pull focus into the
        # stage (it may still sit on the feed's expand button underneath)
        # so the capture-phase Escape / Alt+Left chrome above actually
        # fires — the back-nav interlock only works while it sees the key.
        self.set_can_focus(True)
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
        if getattr(self, "_fullscreen", False):
            # VID-S2: staged-fullscreen ends with the stage — dropping out
            # of the stage never leaves the window stuck fullscreened.
            self._set_fullscreen(False)
        parent = self._original_parent
        self._staged_box = None
        self._original_parent = None
        try:
            self._restore_for_card(box)
            box.set_hexpand(False)
            box.set_vexpand(False)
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

    def staged_video(self):
        """The live video widget inside the staged box (or None)."""
        if self._staged_box is None:
            return None
        return _find_video_widget(self._staged_box)

    # ------------------------------------------------------------- internals

    def _on_exit_clicked(self, _button):
        if self._on_exit is not None:
            self._on_exit()

    def _request_close(self):
        """Route a keyboard close through the same callback the exit button
        uses (VideoPlayer.stage_exit), so pin clearing and idle-inhibit sync
        happen exactly once regardless of which affordance fired."""
        if self._on_exit is not None:
            self._on_exit()
        else:
            self.exit()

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
        self._set_fullscreen(not self._fullscreen)

    def _on_key_pressed(self, _controller, keyval, _keycode, state):
        """VID-S2 keyboard chrome — see the capture-phase controller in
        __init__. Returns True (stop) when the stage consumed the key so
        NavigationView / shortcuts underneath never see it."""
        if self._staged_box is None:
            return False
        if keyval == Gdk.KEY_Escape:
            self._request_close()
            return True
        if keyval == Gdk.KEY_Left and (state & Gdk.ModifierType.ALT_MASK):
            # Back-nav interlock: close the stage instead of popping the
            # feed page underneath (PR #122 back-button contract).
            self._request_close()
            return True
        return False

    def _relax_for_stage(self, video_box):
        """Clear the caps-driven size_request; remember what to restore."""
        video = _find_video_widget(video_box)
        if video is None:
            return None
        try:
            saved = tuple(video.get_size_request())
        except Exception:
            saved = (-1, -1)
        content_fit = None
        if hasattr(video, "get_content_fit") and hasattr(video, "set_content_fit"):
            try:
                content_fit = video.get_content_fit()
                video.set_content_fit(Gtk.ContentFit.CONTAIN)
            except Exception:
                content_fit = None
        video.set_size_request(-1, -1)
        return (video, saved, content_fit)

    def _restore_for_card(self, video_box):
        """Undo _relax_for_stage: put the card's sizing back as it was."""
        saved = self._saved_size
        self._saved_size = None
        if saved is None:
            return
        video, size, content_fit = saved
        video.set_size_request(size[0], size[1])
        if content_fit is not None:
            try:
                video.set_content_fit(content_fit)
            except Exception:
                pass
