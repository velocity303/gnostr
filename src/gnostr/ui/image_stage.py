"""IMGZOOM: ImageViewStage — fullscreen tap-to-zoom image viewer.

Same in-app expand pattern as VideoStage (VID-S1): a window-wide dark
overlay docked in MainWindow.stage_overlay, hidden until enter(). Unlike
the video stage this does NOT reparent the inline card — the inline
thumbnail stays put (UX 2026-12-17); the viewer shows its own full-res
texture (ImageLoader.load_full_image, GNOSTR_IMAGE_VIEW_CAP philosophy)
on a zero-measure zoom surface that draws the texture itself.

The zoom surface is a Gtk.DrawingArea that snapshot-draws the texture
(append_texture under a clip). PyGObject's do_measure override is only
honored for widgets without a C measure implementation — measured on
GTK 4.20.4: Gtk.Box/Gtk.Fixed subclass overrides are never called,
Gtk.DrawingArea's is — and only a zero-measuring surface keeps a zoomed
texture from inflating the window's minimum size (a plain Gtk.Fixed
propagates its child bounding box upward: measured 1620x1568 at 5x on
Xvfb, and once inflated the fit-to-area layout sustains it).

Touch-first (Librem 5):
  * pinch-zoom via Gtk.GestureZoom (fixed-point math in zoom_about)
  * drag-pan via Gtk.GestureDrag while zoomed
  * horizontal swipe between images while fit (position label "2/4")
  * tap while fit, the 44px close button, or Esc closes

The zoom/pan math lives in module-level pure functions so Tier-1 tests
exercise it without GTK (the class body is untestable under the conftest
gi mocks — same split as video_stage.py + test_video_stage.py).
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Graphene", "1.0")
from gi.repository import Gdk, Graphene, Gtk  # noqa: E402

MIN_SCALE = 1.0
MAX_SCALE = 5.0
# Horizontal travel (logical px) that pages to the next/previous image.
SWIPE_SWITCH_PX = 80
# Press->release travel still counted as a tap (matches ScrollGate's).
TAP_TRAVEL_PX = 30


def clamp_scale(scale):
    """Zoom stays between fit (1.0) and MAX_SCALE."""
    return max(MIN_SCALE, min(MAX_SCALE, scale))


def anchor_pan(pan, point, center, ratio):
    """New pan for one axis when the scale changed by ``ratio`` (already
    clamped), keeping the image coordinate under ``point`` fixed on screen.

    The image center sits at center+pan with extent base*scale.
    """
    return point - center - (point - center - pan) * ratio


def zoom_about(scale, pan, factor, point, center):
    """One-axis pinch zoom keeping ``point`` fixed on screen.

    Returns (new_scale, new_pan) such that the image coordinate under
    ``point`` is unchanged (standard pinch anchoring).
    """
    new_scale = clamp_scale(scale * factor)
    return new_scale, anchor_pan(pan, point, center, new_scale / scale)


def fit_size(tex_w, tex_h, area_w, area_h):
    """Contain-fit size of a tex_w x tex_h image inside area_w x area_h."""
    if tex_w <= 0 or tex_h <= 0 or area_w <= 0 or area_h <= 0:
        return (0, 0)
    s = min(area_w / tex_w, area_h / tex_h)
    return (max(1, int(tex_w * s)), max(1, int(tex_h * s)))


def pan_limit(extent, area_extent, scale):
    """Max |pan| on one axis: the image edge never leaves the viewport."""
    return max(0.0, (extent * scale - area_extent) / 2.0)


class _ZoomArea(Gtk.DrawingArea):
    """Zero-measure zoom surface that snapshot-draws the current texture.

    Zoom = destination rect (fit base * scale), pan = rect offset, clip =
    own allocation (that clip IS the zoom viewport). do_measure returns
    (0,0) so nothing inside the stage can inflate the window's minimum
    size — the DrawingArea subclass is the one place GTK 4.20 honors the
    override (see module docstring).
    """

    def __init__(self):
        super().__init__()
        self.set_hexpand(True)
        self.set_vexpand(True)
        self._texture = None
        self._scale = 1.0
        self._pan_x = 0.0
        self._pan_y = 0.0

    def set_view(self, texture, scale, pan_x, pan_y):
        self._texture = texture
        self._scale = scale
        self._pan_x = pan_x
        self._pan_y = pan_y
        self.queue_draw()

    def do_measure(self, orientation, for_size):
        return (0, 0, -1, -1)

    def do_snapshot(self, snapshot):
        if self._texture is None:
            return
        w = self.get_width()
        h = self.get_height()
        if w <= 0 or h <= 0:
            return
        tw = self._texture.get_intrinsic_width()
        th = self._texture.get_intrinsic_height()
        fw, fh = fit_size(tw, th, w, h)
        if fw <= 0 or fh <= 0:
            return
        dw = max(1, int(fw * self._scale))
        dh = max(1, int(fh * self._scale))
        pos_x = int((w - dw) / 2.0 + self._pan_x)
        pos_y = int((h - dh) / 2.0 + self._pan_y)
        snapshot.push_clip(Graphene.Rect().init(0, 0, w, h))
        snapshot.append_texture(
            self._texture, Graphene.Rect().init(pos_x, pos_y, dw, dh)
        )
        snapshot.pop()


class ImageViewStage(Gtk.Overlay):
    """Dark full-window overlay hosting the fullscreen image viewer."""

    def __init__(self, on_exit=None):
        super().__init__()
        self._on_exit = on_exit
        self._urls = []
        self._index = 0
        self._author_pk = None
        self._texture = None
        self._scale = 1.0
        self._pan_x = 0.0
        self._pan_y = 0.0
        self._drag_last = (0.0, 0.0)
        self._zoom_last_factor = 1.0
        self._press_x = None
        self._press_y = None
        self._load_seq = 0
        # Hidden until enter(). GTK4 has no show_all cascade — an explicit
        # set_visible(False) here survives the window's initial show pass
        # (same as VideoStage).
        self.set_visible(False)

        backdrop = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        backdrop.add_css_class("image-stage-backdrop")

        top_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        top_bar.set_margin_top(8)
        top_bar.set_margin_bottom(4)
        top_bar.set_margin_start(8)
        top_bar.set_margin_end(8)
        # 44px touch floor (house pattern, cf. VideoStage.exit_button).
        self.exit_button = Gtk.Button.new_from_icon_name("window-close-symbolic")
        self.exit_button.set_size_request(44, 44)
        self.exit_button.add_css_class("flat")
        self.exit_button.add_css_class("touch-target")
        self.exit_button.set_tooltip_text("Close image viewer")
        self.exit_button.connect("clicked", lambda _b: self.close())
        top_bar.append(self.exit_button)
        # Position indicator for multi-image posts ("2/4"); hidden for a
        # single image (UX: only the tap target is new, chrome stays quiet).
        self.pos_label = Gtk.Label(label="", css_classes=["caption"])
        self.pos_label.set_halign(Gtk.Align.END)
        self.pos_label.set_valign(Gtk.Align.CENTER)
        self.pos_label.set_hexpand(True)
        self.pos_label.set_visible(False)
        top_bar.append(self.pos_label)
        backdrop.append(top_bar)

        self.content = Gtk.Overlay()
        self.content.set_vexpand(True)
        # Zoom surface: measures zero, draws the texture itself (see
        # _ZoomArea — a Fixed+Picture pair propagates the zoomed size and
        # inflates the phone window).
        self.area = _ZoomArea()
        self.area.set_can_focus(True)
        self.content.set_child(self.area)
        self.spinner = Gtk.Spinner()
        self.spinner.set_halign(Gtk.Align.CENTER)
        self.spinner.set_valign(Gtk.Align.CENTER)
        self.spinner.set_visible(False)
        self.content.add_overlay(self.spinner)
        backdrop.append(self.content)
        self.set_child(backdrop)

        # Touch gestures on the image area. GestureZoom claims two-finger
        # sequences; GestureDrag claims one-finger drags (pan while zoomed,
        # swipe-to-page while fit). GestureClick must NOT claim on press:
        # that would deny the sequence to the drag/zoom siblings and kill
        # pan and pinch on a real device. It claims on release only when
        # the tap actually closes the viewer.
        zoom = Gtk.GestureZoom()
        zoom.connect("begin", self._on_zoom_begin)
        zoom.connect("end", self._on_zoom_end)
        zoom.connect("scale-changed", self._on_zoom)
        self.area.add_controller(zoom)
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        drag.connect("drag-end", self._on_drag_end)
        self.area.add_controller(drag)
        click = Gtk.GestureClick()
        click.connect("pressed", self._on_press)
        click.connect("released", self._on_release)
        self.area.add_controller(click)
        # Esc closes (desktop parity with the tap/close-button paths). The
        # area grabs focus on enter() so the key event propagates
        # up to the stage's controller.
        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.connect("key-pressed", self._on_key)
        self.add_controller(key_ctrl)

    # ------------------------------------------------------------------ API

    def enter(self, urls, index=0, author_pk=None):
        """Open the viewer on urls[index]. Returns False on empty input."""
        if not urls:
            return False
        self._urls = list(urls)
        self._index = max(0, min(index, len(self._urls) - 1))
        self._author_pk = author_pk
        self._reset_view()
        self._update_pos_label()
        self.set_visible(True)
        self._load_current()
        self.area.grab_focus()
        return True

    def exit(self):
        """Hide the viewer and drop its texture."""
        if not self.get_visible():
            return False
        self._load_seq += 1  # invalidate any in-flight load
        self._texture = None
        self.area.set_view(None, 1.0, 0.0, 0.0)
        self._urls = []
        self._index = 0
        self._reset_view()
        self.spinner.stop()
        self.spinner.set_visible(False)
        self.set_visible(False)
        return True

    def close(self):
        """Close path for buttons/taps: routes through on_exit when set."""
        if self._on_exit is not None:
            self._on_exit()
        else:
            self.exit()

    def is_open(self):
        return self.get_visible()

    def next_image(self):
        if self._index < len(self._urls) - 1:
            self._index += 1
            self._reset_view()
            self._update_pos_label()
            self._load_current()

    def prev_image(self):
        if self._index > 0:
            self._index -= 1
            self._reset_view()
            self._update_pos_label()
            self._load_current()

    # ------------------------------------------------------------ internals

    def _reset_view(self):
        self._scale = 1.0
        self._pan_x = 0.0
        self._pan_y = 0.0
        self._drag_last = (0.0, 0.0)
        self._zoom_last_factor = 1.0

    def _update_pos_label(self):
        if len(self._urls) > 1:
            self.pos_label.set_text(f"{self._index + 1}/{len(self._urls)}")
            self.pos_label.set_visible(True)
        else:
            self.pos_label.set_visible(False)

    def _load_current(self):
        self._load_seq += 1
        seq = self._load_seq
        self._texture = None
        self.area.set_view(None, 1.0, 0.0, 0.0)
        self.spinner.start()
        self.spinner.set_visible(True)

        def on_texture(texture):
            if seq != self._load_seq:
                return  # user paged on / viewer closed while loading
            self.spinner.stop()
            self.spinner.set_visible(False)
            self._texture = texture
            self._layout()

        # Lazy import: image_stage must stay importable without the heavy
        # renderer module (tier-2 harnesses stub gnostr.renderer entirely).
        try:
            from ..renderer import ImageLoader

            ImageLoader.load_full_image(
                self._urls[self._index], on_texture, author_pk=self._author_pk
            )
        except Exception:
            on_texture(None)

    def _layout(self):
        """Push the current scale+pan to the zoom surface (which draws it).

        fit_size gives the contain-fit base; scale multiplies it; pan
        offsets from the centered position. The area clips to its own
        allocation — that clip IS the zoom viewport.
        """
        self.area.set_view(self._texture, self._scale, self._pan_x, self._pan_y)

    def _clamp_pan(self, width, height):
        if self._texture is None:
            return
        fw, fh = fit_size(
            self._texture.get_intrinsic_width(),
            self._texture.get_intrinsic_height(),
            width,
            height,
        )
        lx = pan_limit(fw, width, self._scale)
        ly = pan_limit(fh, height, self._scale)
        self._pan_x = max(-lx, min(lx, self._pan_x))
        self._pan_y = max(-ly, min(ly, self._pan_y))

    def _pinch_origin(self, gesture, width, height):
        """Pinch midpoint in area coords, or the viewport center.

        GTK >= 4.20 removed the origin params from GestureZoom::scale-changed;
        the active sequences still carry the finger points. Any binding
        difference falls back to center anchoring (still correct, just not
        origin-anchored).
        """
        try:
            pts = []
            for seq in gesture.get_sequences():
                got = gesture.get_point(seq)
                if got and got[0]:
                    pts.append((got[1], got[2]))
            if pts:
                return (
                    sum(p[0] for p in pts) / len(pts),
                    sum(p[1] for p in pts) / len(pts),
                )
        except Exception:
            pass
        return (width / 2.0, height / 2.0)

    # ------------------------------------------------------------- handlers

    def _on_zoom_begin(self, _gesture):
        # GestureZoom's scale-changed factor is CUMULATIVE since gesture
        # begin, so each emission must apply only the delta against the
        # previous one — multiplying the accumulated factor into the
        # current scale every event compounds exponentially.
        self._zoom_last_factor = 1.0

    def _on_zoom_end(self, _gesture):
        self._zoom_last_factor = 1.0

    def _on_zoom(self, gesture, factor):
        # GTK >= 4.20: scale-changed passes ONLY the cumulative factor
        # (the origin params were removed); anchor via _pinch_origin.
        delta = factor / (self._zoom_last_factor or 1.0)
        self._zoom_last_factor = factor
        w = max(1, self.area.get_width())
        h = max(1, self.area.get_height())
        ox, oy = self._pinch_origin(gesture, w, h)
        # ONE scale update per event; the same ratio anchors both axes
        # (calling zoom_about per axis would multiply delta twice).
        new_scale = clamp_scale(self._scale * delta)
        ratio = new_scale / self._scale
        self._scale = new_scale
        self._pan_x = anchor_pan(self._pan_x, ox, w / 2.0, ratio)
        self._pan_y = anchor_pan(self._pan_y, oy, h / 2.0, ratio)
        self._clamp_pan(w, h)
        self._layout()

    def _on_drag_begin(self, _gesture, _sx, _sy):
        self._drag_last = (0.0, 0.0)

    def _on_drag_update(self, _gesture, offset_x, offset_y):
        if self._scale <= 1.0:
            return  # panning only makes sense while zoomed
        self._pan_x += offset_x - self._drag_last[0]
        self._pan_y += offset_y - self._drag_last[1]
        self._drag_last = (offset_x, offset_y)
        self._clamp_pan(max(1, self.area.get_width()), max(1, self.area.get_height()))
        self._layout()

    def _on_drag_end(self, _gesture, offset_x, offset_y):
        # Horizontal swipe pages the gallery while fit (never while zoomed).
        if self._scale > 1.0:
            return
        if abs(offset_x) > SWIPE_SWITCH_PX and abs(offset_x) > abs(offset_y):
            if offset_x < 0:
                self.next_image()
            else:
                self.prev_image()

    def _on_press(self, _gesture, _n_press, x, y):
        # No claim on press: GestureClick, GestureDrag and GestureZoom are
        # siblings on this area — a claim here would DENY the sequence to
        # drag and zoom, killing pan and pinch on a real device.
        self._press_x = x
        self._press_y = y

    def _on_release(self, gesture, _n_press, x, y):
        # Tap closes while fit (gallery convention); while zoomed a tap is a
        # pan attempt, not a close. Travel guard so a swipe never closes.
        if self._scale > 1.0:
            return
        if self._press_x is not None:
            dx = x - self._press_x
            dy = y - self._press_y
            if (dx * dx + dy * dy) > TAP_TRAVEL_PX * TAP_TRAVEL_PX:
                return
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        self.close()

    def _on_key(self, _ctrl, keyval, _keycode, _state):
        if keyval == Gdk.KEY_Escape:
            self.close()
            return True
        return False
