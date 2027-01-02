import re
import html
import os
from collections import OrderedDict
import gi
import urllib.request
import threading
import concurrent.futures
from urllib.parse import urlparse, parse_qs
import traceback
import subprocess
import time

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GstVideo", "1.0")
gi.require_version("GstApp", "1.0")
try:
    gi.require_version("Gst", "1.0")
    print("Gst 1.0 required successfully")
except Exception as e:
    print(f"Failed to require Gst 1.0: {e}")
from gi.repository import Gtk, Adw, GLib, Gdk, GdkPixbuf, Pango, Gst, GstApp, Gio

from . import nostr_utils
from . import proxy_opener
from . import video_policy
from . import media_resolver
from . import video_probe
from . import proxy_env
from . import proxy_settings
from . import yt_cookies
from . import longform as gnostr_longform
from .markup import emphasis_to_pango
from .util.linkmeta import classify

# GNOSTR-BOLT11: pasted-invoice detection (regex + decode guard, see
# zaps/bolt11.py). A lnbc... token in post/thread text becomes a payable
# card via _add_invoice_card(); the card itself is display-only.
from .zaps.bolt11 import BOLT11_RE, Bolt11Error, decode_invoice

# VID-DECODE-UX: translatable UI strings. At runtime gnostr.in calls
# gettext.install('gnostr'), which binds a domain-aware `_` into builtins
# before this module imports; capture it so the overlay label is translated.
# The mocked test harness never runs gnostr.in and installs no catalog, so
# fall back to the identity gettext — the string still carries the `_()`
# marker xgettext collects, and the suite never NameErrors on it.
import builtins as _builtins
import gettext as _gettext

_ = getattr(_builtins, "_", _gettext.gettext)

# Set to True to enable verbose 🎬 debug logging. Now env-driven so the whole
# verbose picture (sink/caps setup, state changes, QOS, per-video [PERF] line)
# can be captured in one session on a low-end device without a code edit:
#   GNOSTR_VIDEO_LOG=1 flatpak run tech.livingonlinux.gnostr
# The [PERF] line in _inspect_pipeline always prints (separate plain print).
_DEBUG_VIDEO = os.environ.get("GNOSTR_VIDEO_LOG") == "1"

# ---------------------------------------------------------------------------
# VID-DMABUF renderer experiment (Librem 5 rig, GNOME 50 flatpak, 2026-11-13
# harness logs). Card rule: a renderer override, if any, must be a
# devicetree-gated env, never a global default.
#
# Measurements / findings captured live on the L5:
#   - GSK_RENDERER=gl ("ngl" was renamed to "gl" in GTK4/GNOME 50):
#       Gsk-WARNING: The new GL renderer has been renamed to gl.
#       Gsk-WARNING: Failed to realize renderer 'GskGLRenderer' for surface
#                    'GdkWaylandToplevel': No EGL configuration available
#     GTK then silently falls back to GskVulkanRenderer: the GL renderer
#     never actually ran on-device. Earlier partial CPU sampling
#     (vulkan ~0.3 cores at 720p; a 0.18 figure that cannot be told apart
#     from the desktop CPU-tier sample) is NOT evidence that gl wins.
#     Card condition "bake only if ngl clearly wins" is therefore UNMET.
#   - Root cause is shared with the dmabuf tier blocker: gtk4paintablesink
#     cannot obtain a GDK GL context either ("Failed to create GDK GL
#     Context: No EGL configuration available"), while raw EGL in the same
#     sandbox initializes fine and enumerates configs (probe_egl.py: Mesa,
#     etnaviv renderD128 accessible, EGL_EXT_image_dma_buf_import present).
#     GDK's stricter window-surface EGL config request is what fails on
#     etnaviv — an upstream/runtime issue, not a gnostr pipeline issue.
#
# Delivered: the gated machinery + kill switch, with NO value baked in —
# desktop, FLX1 and L5 behavior is byte-unchanged. Once the EGL blocker is
# fixed upstream, pick the winner by re-running the on-device A/B harness and
# setting the renderer through the devicetree-gated env (devicetree-only
# device: desktop/FLX1 ignore it even when set):
#   GNOSTR_DEVICE_GSK=gl flatpak run tech.livingonlinux.gnostr
# ---------------------------------------------------------------------------


def _device_tree_compatible():
    """Return /proc/device-tree/compatible as one lower-cased space-joined
    string (the real file is NUL-separated). "" when the tree is absent
    (desktop/VM) or unreadable — never raises: runs at import time."""
    try:
        with open("/proc/device-tree/compatible", "rb") as handle:
            raw = handle.read().decode("utf-8", "replace")
        return raw.replace("\0", " ").lower()
    except Exception:
        return ""


def _librem5_devicetree_match():
    """True only on a Purism Librem 5 board: both 'purism' and 'librem5'
    must appear in the compatible list (e.g. 'purism,librem5'). Vendor+board
    match, never CPU arch: FLX1 (different vendor / no such tree) and
    desktop never match."""
    compat = _device_tree_compatible().lower()
    return "purism" in compat and "librem5" in compat


def _apply_devicetree_gsk_renderer():
    """Apply a GNOSTR_DEVICE_GSK=<renderer> override ONLY on a devicetree
    match, never globally (card rule). Returns True when applied.
    - env unset        -> no-op: nothing is baked in (no renderer has
      clearly won on-device — see the evidence header above).
    - GNOSTR_DEVICE_GSK=0 -> explicit kill switch, no-op even on the L5.
    - user-set GSK_RENDERER always wins over this gate.
    - no devicetree match (desktop / FLX1) -> no-op EVEN with the env set:
      the gate cannot be turned into a global override from the environment.
    """
    requested = os.environ.get("GNOSTR_DEVICE_GSK", "").strip().lower()
    if not requested or requested == "0":
        return False
    if os.environ.get("GSK_RENDERER", "").strip():
        return False
    if not _librem5_devicetree_match():
        return False
    os.environ["GSK_RENDERER"] = requested
    print(
        "🎬 [Video] devicetree match (purism,librem5): "
        f"GSK_RENDERER={requested} applied via GNOSTR_DEVICE_GSK gate"
    )
    return True


_apply_devicetree_gsk_renderer()


# Task 10 (measured): videos decode at up to 1080p into a ~600px feed widget.
# Cap the frame size delivered to the sink so decodebin3 scales to fit this box
# first — cuts per-frame copy / GPU-upload cost on low-power mobile. decodebin3
# auto-inserts videoscale to satisfy the sink caps; 0 disables the cap.
#
# Perf pass 2 (Librem 5 rig): decode is already HW (decodebin3 picks
# v4l2slh264dec on the i.MX8M VPU inside the sandbox — verified via
# GST_DEBUG=decodebin3:5). The residual stutter is POST-decode: videoconvert
# NV12->RGBA + paintable upload run on the A53 cores at whatever size the cap
# allows. The feed widget is 360 logical px wide = 720 physical on the Librem 5
# (GDK scale 2), so a 1280x720 delivery converts/uploads ~3x more pixels than
# ever reach the screen. 720x406 (16:9 at physical width) cuts that ~3x while
# staying pixel-exact at native scale. Override for A/B on-device without a
# rebuild: GNOSTR_VIDEO_CAP=1280x720 (or 0x0 to disable the cap entirely).
def _parse_cap():
    """Parse GNOSTR_VIDEO_CAP=WxH at call time (no import-time env capture, so
    tests can monkeypatch without reloading the module). Invalid values fall
    back to the default; negatives clamp to 0 (cap disabled)."""
    try:
        w, h = os.environ.get("GNOSTR_VIDEO_CAP", "").lower().split("x", 1)
        return max(0, int(w)), max(0, int(h))
    except Exception:
        return 720, 406


_MAX_VIDEO_WIDTH, _MAX_VIDEO_HEIGHT = _parse_cap()


# Perf pass 2 (Librem 5 rig, measured on-device): decode is free — the i.MX8M
# VPU (v4l2slh264dec) does a 10s 720p clip in 0.29s user. The stutter is the
# CPU videoconvert NV12->RGBA that gtk4paintablesink forces: ~14s user per 10s
# of 720p24 (~1.4 A53 cores), which cannot sustain 60fps sources at all.
# Dropping to 30fps BEFORE the convert halves that cost for high-fps sources
# and is a no-op for <=30fps content. drop-only=true means videorate never
# duplicates frames, only discards. Override with GNOSTR_VIDEO_FPS (0 disables).
def _parse_fps():
    try:
        return max(0, int(os.environ.get("GNOSTR_VIDEO_FPS", "30")))
    except Exception:
        return 30


_MAX_VIDEO_FPS = _parse_fps()


# Perf pass 3 (Librem 5 rig, measured on-device): two more wins on top of the
# fps/res caps. (1) videoconvert n-threads: the stock single-thread converter
# tops out ~14 fps at 720p NV12->RGBA on one A53; the runtime's 1.28 build
# parallelizes by image slice and n-threads=4 measured ~2x (28 fps). Clamp
# 1..8; 0 means "let GStreamer decide" (auto). Override GNOSTR_VIDEO_THREADS.
# (2) Scale AFTER convert, never before: NV12 videoscale measured 38 s per 10 s
# clip (pathological) vs 10.4 s convert-then-scale — see the sink-bin builder.
def _parse_threads():
    try:
        return min(8, max(0, int(os.environ.get("GNOSTR_VIDEO_THREADS", "4"))))
    except Exception:
        return 4


_MAX_CONVERT_THREADS = _parse_threads()

# VID-1: mobile pre-buffer target. playbin3 forwards buffer-size/buffer-duration
# to the buffering queue it inserts after the source, so the network stream runs
# this far ahead of the sink before playback is allowed to starve. 5 s target;
# playback starts/resumes at _BUFFER_PLAY_PCT of it (~3 s) so a Librem 5 on
# Wi-Fi rides out jitter instead of stuttering black frames (issue VID-1).
# Plain ints, not Gst.SECOND math — the test suite's Gst mock has no SECOND.
_BUFFER_TARGET_NS = 5 * 1000 * 1000 * 1000
_BUFFER_TARGET_BYTES = 4 * 1024 * 1024
_BUFFER_PLAY_PCT = 60

# VID-DECODE-UX: grace window after PLAYING before we declare "no video". A
# dead/404 stream that yields audio-only (or a media whose video codec has no
# decoder) reaches PLAYING with the video-sink unlinked — the user heard sound
# from a black box. We wait this long after PLAYING for a video pad to appear;
# if none ever negotiated caps, we replace the black frame with a label. Kept
# short so a genuine codec gap surfaces fast, long enough that a slow-but-real
# negotiation (measured: caps land well under 1 s) is never mis-flagged.
_OVERLAY_GRACE_MS = 2000

# Numeric message bits (same rationale as _qos_bit below: enum names are
# inconsistently present across Flatpak GStreamer bindings).
_BUFFERING_MSG_BIT = 1 << 5  # GST_MESSAGE_BUFFERING
_ASYNC_DONE_MSG_BIT = 1 << 21  # GST_MESSAGE_ASYNC_DONE (preroll complete)
_PLAY_FLAG_DOWNLOAD = 1 << 7  # GST_PLAY_FLAG_DOWNLOAD (progressive download-ahead)


def _vlog(msg):
    if _DEBUG_VIDEO:
        print(msg)


# Issue #18: HW-decode probe. The GNOME 50 runtime ships the modern `va`
# (VA-API) and `v4l2codecs` (V4L2 stateless) codec plugins — the legacy
# gst-vaapi names (vaapih264dec/v4l2h264dec) no longer exist. These plugins
# only register their decoders when the sandbox can open the GPU/VPU nodes
# (VA-API needs the DRI render node; the Librem 5 i.MX8 VPU needs /dev/video*
# via --device=all). decodebin3 already prefers them by rank (primary+1) and
# silently falls back to software (avdec_*) when they are absent or the stream
# profile is unsupported in HW — this probe only logs which path is available,
# once per session, so the choice is visible next to the per-video [PERF] line.
_HW_DECODER_ELEMENTS = (
    "vah264dec",
    "vah265dec",
    "vavp8dec",
    "vavp9dec",
    "v4l2slh264dec",
    "v4l2slh265dec",
    "v4l2slvp8dec",
    "v4l2slvp9dec",
    "vaapih264dec",  # legacy gst-vaapi (older runtimes)
    "v4l2h264dec",  # legacy gst-plugins-good v4l2videodec
)
_hw_decode_report_cache = None


def hw_decode_report():
    """Return the HW decoder elements registered in this process (possibly
    empty = software decode). Logs the choice once; cached thereafter."""
    global _hw_decode_report_cache
    if _hw_decode_report_cache is None:
        found = []
        try:
            for name in _HW_DECODER_ELEMENTS:
                if Gst.ElementFactory.find(name):
                    found.append(name)
        except Exception:
            found = []
        _hw_decode_report_cache = found
        if found:
            print(f"🎬 [Video] HW decode available: {', '.join(found)}")
        else:
            print("🎬 [Video] HW decode unavailable — software fallback (avdec_*)")
    return _hw_decode_report_cache


class ContentRenderer:
    # Lookbehind (not (?:^|\s)) so the leading whitespace before a link/mention is
    # NOT consumed by the split — keeps inline spacing: "text @user", not "text@user".
    LINK_REGEX = re.compile(r"(?<!\w)((?:https?://|nostr:)[^\s]+)")
    IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
    VIDEO_EXTS = {".mp4", ".mov", ".webm", ".gif"}

    @staticmethod
    def is_image_url(url):
        try:
            path = urlparse(url).path.lower()
            return any(path.endswith(ext) for ext in ContentRenderer.IMAGE_EXTS)
        except Exception:
            return False

    @staticmethod
    def is_video_url(url):
        try:
            path = urlparse(url).path.lower()
            return any(path.endswith(ext) for ext in ContentRenderer.VIDEO_EXTS)
        except Exception:
            return False

    @staticmethod
    def _add_video(box, url, window_ref, original_url=None, author_pk=None,
                   poster_url=None):
        video_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        video_area = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        video_area.set_halign(Gtk.Align.FILL)
        video_area.set_hexpand(True)
        video_area.set_size_request(-1, 200)

        is_gif = url.lower().endswith(".gif")

        if is_gif:
            # GIFs are small animated images; keep the existing preroll+loop UX.
            # autoplay=True so GIFs actually reach PLAYING — omitting it (a
            # lazy-load regression) built the pipeline to PAUSED and left the
            # spinner spinning forever with no playback.
            spinner = Gtk.Spinner()
            spinner.start()
            spinner.set_halign(Gtk.Align.CENTER)
            spinner.set_valign(Gtk.Align.CENTER)
            spinner.set_vexpand(True)
            video_area.append(spinner)
            _schedule_media_build(
                url, video_area, spinner, window_ref, original_url, author_pk
            )
        else:
            # Real videos: lazy-load. Don't build a playbin3 pipeline (and pull
            # the stream) until the user actually taps play — prerolling every
            # video in a feed builds 6+ concurrent pipelines and costs seconds of
            # preroll (measured, Task 10). Show a placeholder "playable video"
            # graphic instead; the pipeline builds on first play.
            placeholder = Gtk.Overlay()
            # Base surface so the overlay has an allocation to center against.
            # YT-THUMB: when a poster URL is given (YouTube), the base is a
            # Gtk.Picture filled asynchronously via the thumb-class load path
            # (ImageLoader.load_thumb -> _thumb_get: shared SOCKS/proxy opener,
            # 10 s timeout, 512 KB cap — never on the main thread, same rule as
            # the yt-dlp deferral above). A failed load leaves the plain dark
            # base + play icon, i.e. today's placeholder — silent degradation.
            if poster_url:
                base = Gtk.Picture()
                base.set_content_fit(Gtk.ContentFit.COVER)
                base.set_can_shrink(True)
                base.set_hexpand(True)
                base.set_vexpand(True)

                def _on_poster(texture, _pic=base):
                    if texture is not None:
                        _pic.set_paintable(texture)

                ImageLoader.load_thumb(poster_url, _on_poster)
            else:
                base = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
                base.set_vexpand(True)
            placeholder.set_child(base)
            ph_icon = Gtk.Image.new_from_icon_name("media-playback-start-symbolic")
            ph_icon.set_pixel_size(56)
            ph_icon.set_opacity(0.9)
            ph_icon.set_halign(Gtk.Align.CENTER)
            ph_icon.set_valign(Gtk.Align.CENTER)
            placeholder.add_overlay(ph_icon)
            ph_label = Gtk.Label(label="Play video")
            ph_label.add_css_class("dim-label")
            ph_label.set_halign(Gtk.Align.CENTER)
            ph_label.set_valign(Gtk.Align.END)
            ph_label.set_margin_bottom(12)
            placeholder.add_overlay(ph_label)
            video_area._placeholder = placeholder
            video_area.append(placeholder)

        video_box.append(video_area)

        # Clicking the video frame toggles play/pause (or lazily starts playback).
        click_ctrl = Gtk.GestureClick()

        # CLAIM the click sequence on press so the enclosing PostWidget's
        # open-thread gesture is DENIED for this same event — clicking the video
        # must play/pause only, never navigate into the post. GTK4 lets a
        # descendant gesture claim a sequence to stop parent gestures firing
        # (cooperative sequence-state check documented in GtkGesture).
        # VID-S3: while the video is staged the frame tap belongs to the stage
        # chrome (single-tap reveal) and the stage's swipe-down gesture must be
        # free to claim the sequence — so no claim here (the PostWidget is not
        # in the staged tree anyway).
        def _on_frame_press(g, _n, _x, _y):
            if VideoPlayer.is_staged_container(video_area):
                return
            g.set_state(Gtk.EventSequenceState.CLAIMED)

        def _on_frame_release(c, _n, _x, _y):
            # VID-S3: a staged frame tap reveals the chrome instead of
            # toggling playback (play/pause moved to the stage chrome button).
            if ContentRenderer.stage_frame_tap(window_ref, video_area):
                return
            ContentRenderer._start_playback(
                video_area, url, window_ref, original_url, is_gif, author_pk
            )

        click_ctrl.connect("pressed", _on_frame_press)
        click_ctrl.connect("released", _on_frame_release)
        video_area.add_controller(click_ctrl)

        # VID-S1/S3: expand button — hidden until a pipeline exists (revealed
        # in on_ready). Tapping before playback starts playback and auto-enters
        # the stage on delivery. Videos carry it on the position row; GIFs get
        # a minimal expand-only row (VID-S3: GIF expand reuses the stage
        # without pipeline-specific chrome — no seek/mute applies to a loop).
        expand_btn = Gtk.Button(icon_name="view-fullscreen-symbolic")
        expand_btn.set_tooltip_text("Expand")
        expand_btn.set_visible(False)

        def _on_expand(_btn):
            v = VideoPlayer._find_video(video_area)
            if v is not None and getattr(v, "_pipeline", None) is not None:
                if ContentRenderer._activation_gated(window_ref):
                    return
                VideoPlayer.stage_enter(window_ref, video_area)
            else:
                video_area._pending_stage_enter = True
                ContentRenderer._start_playback(
                    video_area, url, window_ref, original_url,
                    is_gif, author_pk,
                )

        expand_btn.connect("clicked", _on_expand)
        video_area._expand_btn = expand_btn

        # Animated GIFs loop; the seek bar + mute button don't apply — skip them.
        if not is_gif:
            # Position/seek bar with the mute button adjacent to it (no volume UI).
            position_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            position_row.set_margin_start(6)
            position_row.set_margin_end(6)
            position_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL)
            position_scale.set_range(0, 100)
            position_scale.set_value(0)
            position_scale.set_hexpand(True)
            position_scale.set_draw_value(False)
            position_scale.set_sensitive(False)

            def _seek_on_drag(s):
                # VID-DECODE-UX: the 500 ms position timer also drives
                # set_value(); without this guard every tick re-entered
                # seek_to() -> seek_simple(FLUSH) at 2 Hz — the audible
                # "finger-tap" stutter. Only user drags may seek.
                if getattr(s, "_quiet", False):
                    return
                VideoPlayer.seek_to(video_area, s.get_value())

            position_scale.connect("value-changed", _seek_on_drag)
            position_label = Gtk.Label(label="0:00 / 0:00")
            # VID-DECODE-UX: tabular digits keep the label pixel-width constant.
            # With a proportional font every tick changed the label width →
            # queue_resize → scrolled-viewport relayout at 2 Hz — the exact
            # "finger-tap" stutter (A1b Finding 3; scale/label damage was the
            # last suspect after decode/main-loop/bursts were exonerated).
            position_label.add_css_class("numeric")
            mute_btn = Gtk.Button(icon_name="audio-volume-high-symbolic")
            mute_btn.set_tooltip_text("Mute/Unmute")
            mute_btn.connect(
                "clicked", lambda b: VideoPlayer.toggle_mute(video_area, mute_btn)
            )
            position_row.append(position_scale)
            position_row.append(position_label)
            position_row.append(mute_btn)
            position_row.append(expand_btn)
            video_box.append(position_row)
        else:
            # VID-S3: GIF expand — minimal right-aligned expand-only row.
            expand_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
            expand_row.set_margin_end(6)
            expand_row.set_halign(Gtk.Align.END)
            expand_row.append(expand_btn)
            video_box.append(expand_row)

        controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        controls.set_margin_top(6)
        controls.set_margin_bottom(6)
        controls.set_margin_start(6)
        controls.set_margin_end(6)

        # No dedicated play button — the video frame is the play/pause control
        # (lazy-start on first tap, toggle on later taps).

        if original_url and (
            "youtube.com" in original_url or "youtu.be" in original_url
        ):
            yt_link = Gtk.LinkButton(uri=original_url, label="Open in YouTube")
            yt_link.set_halign(Gtk.Align.END)
            yt_link.set_hexpand(True)
            controls.append(yt_link)

        video_box.append(controls)
        box.append(video_box)

    @staticmethod
    def _start_playback(video_area, url, window_ref, original_url, is_gif=False,
                        author_pk=None):
        """Lazy playback bootstrap. If the pipeline is already built, just
        toggle; otherwise remove the placeholder, show a spinner, and build the
        pipeline with autoplay. Keeps preroll cost to videos the user actually
        plays (Task 10 contention fix).

        Touch-activation cooldown: if a fast-scroll glide is still running, a
        press here is almost certainly a swipe, not a deliberate tap — swallow
        it BEFORE building/tearing down the playbin3 pipeline so one accidental
        flick can't spin up + tear down a decoder (issue #18). The gate check is
        the first statement because that is the whole cost this avoids.
        """
        if ContentRenderer._activation_gated(window_ref):
            print("[scroll-gate] swallowed video activation")
            return
        video = VideoPlayer._find_video(video_area)
        if video and getattr(video, "_pipeline", None) is not None:
            VideoPlayer.toggle_play(video_area)
            return
        # First play tap — remove the placeholder if present, swap in a spinner,
        # then build + autoplay.
        ph = getattr(video_area, "_placeholder", None)
        if ph is not None and ph.get_parent() == video_area:
            video_area.remove(ph)
            try:
                delattr(video_area, "_placeholder")
            except Exception:
                pass
        # If a dead video widget (evicted pipeline, _pipeline=None) is still in
        # the container, remove it so the spinner + fresh build replace it.
        if video is not None and video.get_parent() == video_area:
            # VID-DECODE-UX: strip any stale unsupported-overlay label (it was
            # parented to video_area, not the video widget) before rebuilding.
            VideoPlayer._clear_overlay(video)
            video_area.remove(video)
        spinner = Gtk.Spinner()
        spinner.start()
        spinner.set_halign(Gtk.Align.CENTER)
        spinner.set_valign(Gtk.Align.CENTER)
        spinner.set_vexpand(True)
        video_area.append(spinner)
        _schedule_media_build(
            url, video_area, spinner, window_ref, original_url, author_pk
        )

    @staticmethod
    def _activation_gated(window_ref):
        """Return True if the feed's touch-activation cooldown is active.

        Consults the gate exposed on the window ref (set by FeedView, wired from
        the vadjustment). ``getattr`` keeps static render helpers working when
        there is no feed attached (thread view, legacy feeds, tests): no gate
        object means the handlers run unconditionally, so only the feed page is
        gated. Touch-only activation consults the last-scroll device class: if
        the last scroll was touch-originated we're still cooling down, so gate;
        a desktop wheel/trackpad scroll must not swallow a mouse click.
        """
        gate = getattr(window_ref, "scroll_gate", None)
        if gate is None or not gate.in_cooldown():
            return False
        # The device class lives on the GATE (FeedView records it there), not on
        # the window — reading a window attribute here made this gate inert
        # (issue #22 review, bug 2).
        return bool(gate.last_scroll_was_touch)

    @staticmethod
    def stage_frame_tap(window_ref, video_area):
        """VID-S3: route a frame tap on a staged card to the stage's
        reveal-chrome contract.

        Returns True when the tap was consumed (the card's video is the
        staged one); the release handler then skips the normal playback
        toggle — play/pause lives on the stage chrome button now, so a
        staged frame tap can never both reveal chrome and toggle play.
        """
        stage = getattr(window_ref, "video_stage", None)
        if stage is None or not stage.is_staged():
            return False
        video = VideoPlayer._find_video(video_area)
        if video is None or not getattr(video, "_staged", False):
            return False
        stage.frame_tap()
        return True

    @staticmethod
    def render(content, window_ref, post_widget_ref=None):
        # VID-PROBE: one-shot startup capability probe (🎬[PROBE] block).
        # Guarded + deferred inside the module; costs one bool check per render.
        video_probe.ensure_probe(window_ref)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        # NIPW-P1: media in this post was authored by the post's author —
        # threaded to the loaders so dead content-addressed links can be
        # recovered from THAT author's Blossom servers (NIP-B7).
        author_pk = getattr(post_widget_ref, "pubkey", None) if post_widget_ref else None

        if not content:
            error_label = Gtk.Label(label="[No content to display]", xalign=0)
            error_label.add_css_class("dim-label")
            box.append(error_label)
            return box

        try:
            clean_content = html.unescape(content)
            parts = ContentRenderer.LINK_REGEX.split(clean_content)
            # IMGZOOM: the fullscreen viewer pages between all images of the
            # post, so the gallery list is known before the first image box
            # is built (pre-pass over the same split parts, deduped).
            image_urls = []
            for _part in parts:
                if _part and ContentRenderer.LINK_REGEX.match(_part):
                    _clean = _part.rstrip(".!,?;']}")
                    if ContentRenderer.is_image_url(_clean) and _clean not in image_urls:
                        image_urls.append(_clean)
            # Accumulate (pubkey_or_None, pango_markup) fragments for one inline text
            # label. Profile mentions become small inline @name links; other text is
            # escaped plain text that flows together with them.
            text_fragments = []

            def flush_text():
                if not text_fragments:
                    return
                has_mention = any(pk for pk, _ in text_fragments)
                markup = "".join(frag for _, frag in text_fragments)
                lbl = ContentRenderer._text_label(markup, window_ref)
                if has_mention:
                    lbl.mention_fragments = list(text_fragments)
                    if post_widget_ref:
                        if not hasattr(post_widget_ref, "inline_mention_labels"):
                            post_widget_ref.inline_mention_labels = []
                        post_widget_ref.inline_mention_labels.append(lbl)
                text_fragments.clear()
                box.append(lbl)

            for part in parts:
                if not part:
                    continue

                if ContentRenderer.LINK_REGEX.match(part):
                    clean_part = part.rstrip(".!,?;']}`")
                    trailing = part[len(clean_part) :]

                    if clean_part.startswith("nostr:"):
                        if "nprofile" in clean_part or "npub" in clean_part:
                            hex_pk = ContentRenderer._extract_hex_id(
                                clean_part.split(":", 1)[1]
                                if ":" in clean_part
                                else clean_part
                            )
                            if hex_pk:
                                name = ContentRenderer._mention_name(hex_pk, window_ref)
                                # Decorative inline mention: bold @name link.
                                disp = f'<span weight="bold">@{GLib.markup_escape_text(name)}</span>'
                                text_fragments.append(
                                    (hex_pk, f'<a href="nostr:{hex_pk}">{disp}</a>')
                                )
                                if trailing:
                                    text_fragments.append(
                                        (
                                            None,
                                            emphasis_to_pango(
                                                GLib.markup_escape_text(trailing)
                                            ),
                                        )
                                    )
                                continue
                            # malformed profile uri -> plain link
                            flush_text()
                            ContentRenderer._add_link(box, clean_part)
                            if trailing:
                                text_fragments.append(
                                    (
                                        None,
                                        emphasis_to_pango(
                                            GLib.markup_escape_text(trailing)
                                        ),
                                    )
                                )
                            continue
                        # nostr:naddr -> addressable-event quote card (NIP-19/NIP-33)
                        if "naddr" in clean_part:
                            flush_text()
                            ContentRenderer._add_naddr_card(
                                box, clean_part, window_ref, post_widget_ref
                            )
                            if trailing:
                                text_fragments.append(
                                    (
                                        None,
                                        emphasis_to_pango(
                                            GLib.markup_escape_text(trailing)
                                        ),
                                    )
                                )
                            continue
                        # nostr:nrelay -> plain link (deprecated NIP-19 type)
                        if "nrelay" in clean_part:
                            flush_text()
                            ContentRenderer._add_link(box, clean_part)
                            if trailing:
                                text_fragments.append(
                                    (
                                        None,
                                        emphasis_to_pango(
                                            GLib.markup_escape_text(trailing)
                                        ),
                                    )
                                )
                            continue
                        # nostr event quote -> block card
                        flush_text()
                        ContentRenderer._add_nostr_card(
                            box, clean_part, window_ref, post_widget_ref
                        )
                        if trailing:
                            text_fragments.append(
                                (
                                    None,
                                    emphasis_to_pango(
                                        GLib.markup_escape_text(trailing)
                                    ),
                                )
                            )
                        continue
                    # http(s) link / media -> block widget
                    flush_text()
                    if ContentRenderer.is_image_url(clean_part):
                        ContentRenderer._add_image(
                            box,
                            clean_part,
                            window_ref,
                            author_pk,
                            gallery=image_urls,
                            index=image_urls.index(clean_part),
                        )
                    elif ContentRenderer.is_video_url(clean_part):
                        ContentRenderer._add_video(
                            box, clean_part, window_ref, author_pk=author_pk
                        )
                    elif _is_youtube(clean_part):
                        # Defer everything to play time: rendering a feed must
                        # never block on yt-dlp (the old get_youtube_stream call
                        # resolved on the main thread for every YT post).
                        # YT-THUMB: the poster fetch is likewise deferred —
                        # load_thumb runs it on the worker pool, off this
                        # thread. None (no extractable id) keeps the plain
                        # play-icon placeholder.
                        ContentRenderer._add_video(
                            box, clean_part, window_ref, clean_part,
                            poster_url=_youtube_thumb_url(clean_part),
                        )
                    else:
                        # link-enrichment-v1 §7 slice E: a standalone link to
                        # a KNOWN service (podcast/music host, audio file)
                        # becomes a LinkCard; unknown services keep the plain
                        # link (Q2 policy — same rule as the reader's LINK
                        # branch). This else runs only AFTER is_image_url /
                        # is_video_url / _is_youtube above, so existing media
                        # promotion always wins over the card (e.g. a .mp4
                        # never reaches classify's video/audio rules).
                        meta = classify(clean_part)
                        if meta is not None and meta.service != "generic":
                            ContentRenderer._add_link_card(
                                box, clean_part, meta, window_ref
                            )
                        else:
                            ContentRenderer._add_link(box, clean_part)
                    if trailing:
                        text_fragments.append(
                            (None, emphasis_to_pango(GLib.markup_escape_text(trailing)))
                        )
                else:
                    # NLOG-BLOGPOST: nlog article references (nlogpost:<d>:<title>)
                    # become blog cards; the raw reference text stays visible
                    # until the article resolves (see _add_nlogpost_card).
                    pos = 0
                    for _s, _e, _d, _np_title in gnostr_longform.parse_nlogpost(part):
                        text_fragments.append(
                            (
                                None,
                                emphasis_to_pango(GLib.markup_escape_text(part[pos:_s])),
                            )
                        )
                        flush_text()
                        ContentRenderer._add_nlogpost_card(
                            box,
                            part[_s:_e],
                            _d,
                            _np_title,
                            window_ref,
                            post_widget_ref,
                        )
                        pos = _e
                    # GNOSTR-BOLT11: pasted BOLT-11 invoices become payable
                    # cards (display-only; payment needs an explicit confirm
                    # tap on the card — see ui/invoice_card.py). The decode
                    # guard keeps look-alike tokens plain text; the raw lnbc
                    # blob a card replaces never renders as text.
                    for m in BOLT11_RE.finditer(part, pos):
                        try:
                            decoded = decode_invoice(m.group(1))
                        except Bolt11Error:
                            continue  # look-alike: stays inside the tail text
                        text_fragments.append(
                            (
                                None,
                                emphasis_to_pango(
                                    GLib.markup_escape_text(part[pos : m.start()])
                                ),
                            )
                        )
                        flush_text()
                        ContentRenderer._add_invoice_card(
                            box, m.group(1), decoded, window_ref, post_widget_ref
                        )
                        pos = m.end()
                    text_fragments.append(
                        (None, emphasis_to_pango(GLib.markup_escape_text(part[pos:])))
                    )
            flush_text()

        except Exception as e:
            error_label = Gtk.Label(label=f"[Render error: {str(e)[:50]}]", xalign=0)
            error_label.add_css_class("dim-label")
            box.append(error_label)

        return box

    @staticmethod
    def _add_text(box, text):
        label = Gtk.Label(label=text, xalign=0)
        label.set_use_markup(False)
        label.set_wrap(True)
        label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        label.set_max_width_chars(60)
        box.append(label)

    @staticmethod
    def _text_label(markup, window_ref):
        """Inline text label rendered with Pango markup. nostr: links (profile
        mentions) are routed to the profile view via activate-link."""
        lbl = Gtk.Label(label=markup, xalign=0, use_markup=True)
        lbl.set_wrap(True)
        lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        lbl.set_max_width_chars(60)
        lbl.connect(
            "activate-link",
            lambda _lbl, url: ContentRenderer._on_mention_link(url, window_ref),
        )
        return lbl

    @staticmethod
    def _on_mention_link(url, window_ref):
        # Touch-activation cooldown: during the post-scroll glide window a press
        # on a mention link is almost certainly a swipe, not a deliberate tap.
        # Swallow it (return True) so the profile view doesn't launch. No gesture
        # device on activate-link, so key off the touch-originated scroll stamp.
        if ContentRenderer._activation_gated(window_ref):
            print("[scroll-gate] swallowed mention activation")
            return True
        if url.startswith("nostr:"):
            hex_pk = url[len("nostr:") :]
            if window_ref and len(hex_pk) == 64 and hasattr(window_ref, "show_profile"):
                window_ref.show_profile(hex_pk)
                return True
        return False

    @staticmethod
    def _mention_name(hex_pk, window_ref):
        name = None
        try:
            if window_ref:
                prof = window_ref.db.get_profile(hex_pk)
                if prof:
                    name = prof.get("display_name") or prof.get("name")
                else:
                    # Profile not cached yet — fetch it so the mention's name/pic
                    # resolves once the kind-0 arrives (TTL-cached, deduped).
                    window_ref.client.fetch_profile(hex_pk)
        except Exception:
            pass
        return name or hex_pk[:8]

    @staticmethod
    def _add_link(box, url, label=None):
        disp = label if label else (url[:47] + "..." if len(url) > 50 else url)
        markup = f'<a href="{GLib.markup_escape_text(url)}">{GLib.markup_escape_text(disp)}</a>'
        lbl = Gtk.Label(label=markup, xalign=0, wrap=True, use_markup=True)
        lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        lbl.set_ellipsize(Pango.EllipsizeMode.END)
        box.append(lbl)

    @staticmethod
    def _add_link_card(box, url, meta, window_ref):
        """link-enrichment-v1 §7 slice E: known-service link -> LinkCard in
        the feed (icon + title + service label; the card itself decides
        nothing beyond the classify() result it is handed).

        The tap is ScrollGate-gated like every other feed activation
        (issues #18/#22): while the touch-scroll glide cools down a press is
        a swipe, so the injected predicate swallows the click. Local import:
        link_card imports this module lazily (renderer is heavy) — a
        top-level import here would be a cycle (articles_page precedent).
        """
        from .ui.link_card import LinkCard

        card = LinkCard(
            url,
            None,
            window_ref,
            activation_gate=lambda: ContentRenderer._activation_gated(window_ref),
        )
        box.append(card)

    @staticmethod
    def _image_press(_gesture, _n_press, x, y, window_ref):
        # IMGZOOM: deliberately does NOT claim on press (unlike the video
        # frame). Images are large and common: claiming would deny the
        # sequence to GtkScrolledWindow's touch-scroll gesture, so swipes
        # starting on an image would stop scrolling the feed (issue #22
        # class regression). The release handler claims instead — a real
        # tap still denies the card's open-thread gesture, while a swipe
        # lets the scroll gesture win and this click gets cancelled.
        gate = getattr(window_ref, "scroll_gate", None)
        if gate is not None:
            gate.note_press(x, y)

    @staticmethod
    def _image_release(ctrl, _n_press, x, y, window_ref, urls, index, author_pk):
        if ContentRenderer._open_image_viewer(
            window_ref, urls, index, author_pk, x, y
        ):
            # Claim the sequence only when the viewer actually opened, so
            # the enclosing PostWidget's open-thread click is DENIED for
            # this tap (GTK4 cooperative sequence-state check). Guarded
            # releases (swipe/cooldown) leave the card gesture untouched.
            ctrl.set_state(Gtk.EventSequenceState.CLAIMED)

    @staticmethod
    def _open_image_viewer(window_ref, urls, index, author_pk=None, x=None, y=None):
        """IMGZOOM: open the fullscreen image viewer for one post's gallery.

        Guards mirror video activation (issues #18/#22): a release that
        travelled far is a swipe, not a tap; a release during a touch-scroll
        glide is swallowed (desktop wheel scrolls must not block clicks).
        The stage lives on the window (main.py wiring); no stage (tests,
        dialogs) or an already-open viewer is a no-op. Returns True only
        when the viewer opened (the caller claims the gesture on True).
        """
        gate = getattr(window_ref, "scroll_gate", None) if window_ref else None
        if gate is not None:
            if x is not None and gate.swipe_since_press(x, y):
                return False
            if gate.in_cooldown() and gate.last_scroll_was_touch:
                return False
        stage = getattr(window_ref, "image_stage", None) if window_ref else None
        if stage is None or stage.is_open():
            return False
        stage.enter(urls, index, author_pk)
        return True

    @staticmethod
    def _add_image(box, url, window_ref, author_pk=None, gallery=None, index=0):
        img_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        img_box.set_halign(Gtk.Align.FILL)
        img_box.set_hexpand(True)
        img_box.set_size_request(-1, 200)

        spinner = Gtk.Spinner()
        spinner.start()
        spinner.set_halign(Gtk.Align.CENTER)
        spinner.set_valign(Gtk.Align.CENTER)
        spinner.set_vexpand(True)
        img_box.append(spinner)
        box.append(img_box)

        ImageLoader.load_image_into_widget(
            url, img_box, spinner, window_ref, author_pk=author_pk
        )

        # IMGZOOM: tap opens the fullscreen viewer (same claim pattern as
        # the video frame). Swipe/cooldown guards live in _open_image_viewer
        # so Tier-1 tests can exercise them without GTK.
        urls = gallery if gallery else [url]
        click_ctrl = Gtk.GestureClick()
        click_ctrl.connect("pressed", ContentRenderer._image_press, window_ref)
        click_ctrl.connect(
            "released",
            ContentRenderer._image_release,
            window_ref,
            urls,
            index,
            author_pk,
        )
        img_box.add_controller(click_ctrl)

    @staticmethod
    def _add_nostr_card(box, url, window, post_widget_ref=None):
        try:
            parts = url.split(":")
            if len(parts) < 2:
                return

            bech32_str = parts[1]
            # Only event references render as quote cards here; profile references
            # are rendered inline as @mentions in render().
            if "nevent" not in url and "note" not in url:
                return

            hex_id = ContentRenderer._extract_hex_id(bech32_str)
            if not hex_id:
                return

            # Honor the nevent relay hint (NIP-19 TLV type 1) when fetching.
            relays = []
            if "nevent" in url:
                decoded = nostr_utils.decode_nevent_full(bech32_str)
                if decoded:
                    relays = decoded[1]

            ContentRenderer._build_quote_card(
                box,
                window,
                post_widget_ref,
                match_key=("id", hex_id),
                fetch_filter={"ids": [hex_id], "limit": 1},
                click_target=("thread", hex_id),
                relays=relays,
            )
        except Exception as e:
            print(f"[Renderer] Card Render Error: {e}")

    @staticmethod
    def _add_naddr_card(box, url, window, post_widget_ref=None):
        """Render a quote card for a NIP-19 naddr (addressable event coordinate).
        Resolves by kind:pubkey:d-tag — the 'a'-tag coordinate — not event id."""
        try:
            parts = url.split(":")
            if len(parts) < 2:
                return
            bech32_str = parts[1]
            decoded = nostr_utils.decode_naddr(bech32_str)
            if not decoded:
                return
            kind, pubkey, d_tag, relays = decoded
            if not pubkey or not kind:
                return
            coordinate = f"{kind}:{pubkey}:{d_tag}"

            ContentRenderer._build_quote_card(
                box,
                window,
                post_widget_ref,
                match_key=("a", coordinate),
                fetch_filter={
                    "kinds": [kind],
                    "authors": [pubkey],
                    "#d": [d_tag],
                    "limit": 1,
                },
                click_target=("a", coordinate),
                relays=relays,
            )
        except Exception as e:
            print(f"[Renderer] Naddr Card Render Error: {e}")

    @staticmethod
    def _add_invoice_card(box, invoice_str, decoded, window_ref, post_widget_ref=None):
        """Inline payable card for a pasted BOLT-11 invoice (GNOSTR-BOLT11).

        Display-only by contract: the card holds no wallet access at all —
        its single payment path opens from an explicit confirm tap on the
        card and confirms again in InvoiceConfirmDialog before the shipped
        NWC backend (NWCBackend.pay_invoice) is ever called. See
        ui/invoice_card.py and the hard-rule source pins in
        tests/test_bolt11_card.py.
        """
        from .ui.invoice_card import InvoiceCard  # lazy: the widget module imports gi

        try:
            card = InvoiceCard(window_ref, invoice_str, decoded)
        except Exception as e:  # one bad card must not kill the whole post
            print(f"[Renderer] invoice card error: {e}")
            return
        box.append(card)
        if post_widget_ref is not None:
            if not hasattr(post_widget_ref, "invoice_cards"):
                post_widget_ref.invoice_cards = []
            post_widget_ref.invoice_cards.append(card)

    @staticmethod
    def _build_quote_card(
        box, window, post_widget_ref, match_key, fetch_filter, click_target, relays=None
    ):
        """Shared quote-card builder for note/nevent (by event id) and naddr
        (by coordinate). Creates the frame, checks the DB, fetches if missing,
        registers the pending card for population on arrival, and wires the click."""
        match_type, match_val = match_key
        event = None
        if match_type == "id":
            event = window.db.get_event_by_id(match_val)
        elif match_type == "a":
            kind, pk, d = match_val.split(":", 2)
            event = window.db.get_event_by_a(int(kind), pk, d)

        quote_frame = Gtk.Frame(css_classes=["quote-card"])
        quote_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=6,
            margin_top=8,
            margin_bottom=8,
            margin_start=8,
            margin_end=8,
        )
        quote_frame.set_child(quote_box)

        if event:
            ContentRenderer._build_quote_content(quote_box, event, window)
        else:
            lbl = Gtk.Label(label="Loading Quoted Event...", css_classes=["dim-label"])
            quote_box.append(lbl)
            window.client.request_once(f"quote_{match_val[:8]}", fetch_filter)

            if post_widget_ref:
                if not hasattr(post_widget_ref, "quote_widgets"):
                    post_widget_ref.quote_widgets = []
                post_widget_ref.quote_widgets.append((match_key, quote_box))

        wrapper_btn = Gtk.Button(css_classes=["flat", "quote-wrapper"])
        wrapper_btn.set_child(quote_frame)
        wrapper_btn.connect(
            "clicked",
            lambda b: ContentRenderer._on_quote_clicked(
                window, click_target, match_val
            ),
        )
        box.append(wrapper_btn)

    @staticmethod
    def _on_quote_clicked(window, click_target, match_val):
        """Open a quote card's target. ('thread', id) opens the thread view;
        ('a', coordinate) resolves the addressable event then opens it."""
        # Touch-activation cooldown (slice 2): the wrapper is a Gtk.Button, so
        # there is no gesture device — key off the touch-origin scroll stamp.
        if ContentRenderer._activation_gated(window):
            print("[scroll-gate] swallowed quote-card activation")
            return
        try:
            if click_target[0] == "thread":
                window.show_thread(match_val, "Unknown", "Loading...")
                return
            # addressable coordinate -> resolve to an event id, then open
            kind, pk, d = match_val.split(":", 2)
            event = window.db.get_event_by_a(int(kind), pk, d)
            if event:
                if int(kind) == gnostr_longform.KIND_ARTICLE:
                    # NIPW1123-P1-C1 reader, reused for every 30023 handoff
                    # (naddr card click and nlog blog card alike).
                    card = gnostr_longform.parse_article_event(event)
                    if card:
                        window.show_article_reader(card)
                        return
                window.show_thread(event["id"], event["pubkey"], event["content"])
            else:
                window.client.request_once(
                    f"quote_{match_val[:8]}",
                    {"kinds": [int(kind)], "authors": [pk], "#d": [d], "limit": 1},
                )
                window.add_toast(Adw.Toast(title="Loading article..."))
        except Exception as e:
            print(f"[Renderer] Quote click error: {e}")

    @staticmethod
    def _add_nlogpost_card(box, raw, d_tag, title, window, post_widget_ref):
        """NLOG-BLOGPOST: render an ``nlogpost:<d>:<title>`` reference.

        The reference carries no author pubkey (nlog self-references), so the
        coordinate is resolved against the NOTE's author. Local hit renders
        the blog card immediately; a miss keeps the raw reference text visible
        (graceful degradation) while a one-shot REQ fetches the article — the
        main.py quote-fill loop swaps the card in when it arrives.
        """
        author_pk = getattr(post_widget_ref, "pubkey", None) if post_widget_ref else None
        if not author_pk or not window or not getattr(window, "db", None):
            ContentRenderer._add_text(box, raw)
            return
        event = window.db.get_event_by_a(gnostr_longform.KIND_ARTICLE, author_pk, d_tag)
        if event:
            ContentRenderer._append_article_card(box, event, window)
            return
        holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        ContentRenderer._add_text(holder, raw)
        box.append(holder)
        coordinate = f"{gnostr_longform.KIND_ARTICLE}:{author_pk}:{d_tag}"
        try:
            window.client.request_once(
                f"quote_a_{d_tag[:8]}",
                {
                    "kinds": [gnostr_longform.KIND_ARTICLE],
                    "authors": [author_pk],
                    "#d": [d_tag],
                    "limit": 1,
                },
            )
            if not hasattr(post_widget_ref, "quote_widgets"):
                post_widget_ref.quote_widgets = []
            post_widget_ref.quote_widgets.append((("article", coordinate), holder))
        except Exception as e:
            print(f"[Renderer] nlogpost fetch error: {e}")

    @staticmethod
    def _append_article_card(box, event, window):
        """NLOG-BLOGPOST: rich blog-post card for a kind-30023 event; a tap
        opens the NIPW1123-P1-C1 long-form reader. Unparseable events fall
        back to the generic quote content so nothing renders blank."""
        card = gnostr_longform.parse_article_event(event)
        if card is None:
            ContentRenderer._build_quote_content(box, event, window)
            return
        frame = Gtk.Frame(css_classes=["card"], margin_top=8, margin_bottom=8)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        frame.set_child(content)
        ContentRenderer._build_article_quote_content(content, event, window)
        btn = Gtk.Button(css_classes=["flat"])
        btn.set_child(frame)
        btn.connect("clicked", lambda b: window.show_article_reader(card))
        box.append(btn)

    @staticmethod
    def _build_article_quote_content(container, event, window):
        """Author line + title + summary preview for a 30023 card (the
        generic quote dump truncates markdown mid-syntax)."""
        pubkey = event["pubkey"]
        prof = window.db.get_profile(pubkey) if getattr(window, "db", None) else None
        name = pubkey[:8]
        if prof:
            name = prof.get("display_name") or prof.get("name") or name
        h_box = Gtk.Box(spacing=6)
        av = Adw.Avatar(size=24, show_initials=True, text=name)
        if prof and prof.get("picture"):
            ImageLoader.load_avatars(prof["picture"], lambda t: av.set_custom_image(t))
        h_box.append(av)
        lbl_name = Gtk.Label(label=name, css_classes=["heading", "caption-heading"])
        h_box.append(lbl_name)
        container.append(h_box)

        card = gnostr_longform.parse_article_event(event)
        title = (card.title if card and card.title else "") or _("Untitled article")
        lbl_title = Gtk.Label(label=title, xalign=0)
        lbl_title.add_css_class("heading")
        lbl_title.set_ellipsize(Pango.EllipsizeMode.END)
        lbl_title.set_lines(2)
        container.append(lbl_title)

        preview = (card.summary if card else "") or ""
        if not preview and card and card.markdown:
            preview = " ".join(card.markdown.split())
        preview = preview[:140]
        if preview:
            lbl_prev = Gtk.Label(label=preview, xalign=0)
            lbl_prev.add_css_class("dim-label")
            lbl_prev.set_wrap(True)
            lbl_prev.set_ellipsize(Pango.EllipsizeMode.END)
            lbl_prev.set_lines(3)
            container.append(lbl_prev)

    @staticmethod
    def _build_quote_content(container, event, window):
        pubkey = event["pubkey"]
        prof = window.db.get_profile(pubkey)
        name = pubkey[:8]
        if prof:
            name = prof.get("display_name") or prof.get("name") or name

        h_box = Gtk.Box(spacing=6)
        av = Adw.Avatar(size=24, show_initials=True, text=name)
        if prof and prof.get("picture"):
            picture_url = prof["picture"]
            if ContentRenderer.is_video_url(picture_url):
                h_box.append(av)
                av_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
                av_container.set_size_request(24, 24)
                av_container.set_halign(Gtk.Align.CENTER)
                VideoLoader.load_and_play(picture_url, av_container, None)
                h_box.append(av_container)
            else:
                h_box.append(av)
                ImageLoader.load_avatars(
                    prof["picture"], lambda t: av.set_custom_image(t)
                )
        else:
            h_box.append(av)

        lbl_name = Gtk.Label(label=name, css_classes=["heading", "caption-heading"])
        h_box.append(lbl_name)
        container.append(h_box)

        content = event.get("content", "")
        if len(content) > 140:
            content = content[:140] + "..."
        lbl_content = Gtk.Label(label=content, wrap=True, xalign=0, max_width_chars=40)
        lbl_content.set_ellipsize(Pango.EllipsizeMode.END)
        container.append(lbl_content)

    @staticmethod
    def _extract_hex_id(bech32_str):
        try:
            hrp, data = nostr_utils.bech32_decode(bech32_str)
            if not data:
                return None
            acc = 0
            bits = 0
            ret = []
            maxv = 255
            max_acc = (1 << 12) - 1
            for value in data:
                if value < 0 or (value >> 5):
                    return None
                acc = ((acc << 5) | value) & max_acc
                bits += 5
                while bits >= 8:
                    bits -= 8
                    ret.append((acc >> bits) & maxv)
            raw_bytes = bytes(ret)
            if hrp in ["note", "npub"]:
                return raw_bytes.hex()
            if hrp in ["nevent", "nprofile"]:
                i = 0
                while i < len(raw_bytes):
                    if i + 2 > len(raw_bytes):
                        break
                    t = raw_bytes[i]
                    tlv_len = raw_bytes[i + 1]
                    if i + 2 + tlv_len > len(raw_bytes):
                        break
                    if t == 0 and tlv_len == 32:
                        return raw_bytes[i + 2 : i + 2 + tlv_len].hex()
                    i += 2 + tlv_len
        except Exception:
            pass
        return None


def _launch_ext(win, s):
    try:
        Gtk.UriLauncher(uri=f"https://njump.me/{s}").launch(win, None, None)
    except Exception:
        pass


def _is_youtube(url):
    # Video URL shapes ONLY. A bare "youtube.com/" substring also matches
    # channel (@handle), playlist and search pages — yt-dlp treats those as
    # multi-video playlists (--no-playlist does not stop a channel crawl),
    # so a link-only note could trigger a mass download. Device bug
    # 2026-12-29: a bot note's "@url:`...@24h.hotnews-1`" channel link was
    # handed to yt-dlp verbatim.
    return bool(
        re.search(
            r"(?:youtube\.com/(?:watch\?|shorts/|live/|embed/)|youtu\.be/)", url
        )
    )


# YT-THUMB: poster URL for the YouTube video card placeholder. hqdefault
# ALWAYS exists for a valid video id; maxresdefault frequently 404s on
# older/unlisted videos, so it is never requested. Returns None when no
# video id can be extracted (playlist/channel/unknown shapes) — the card
# then keeps its plain play-icon placeholder.
_YT_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def _youtube_thumb_url(url):
    """Extract the video id from a YouTube URL and return the hqdefault
    poster URL, or None. Covers watch?v=, youtu.be/, shorts/, live/ and
    embed/ — the same shapes _is_youtube() matches."""
    try:
        parsed = urlparse(url)
        host = (parsed.netloc or "").lower().split(":")[0]
        vid = None
        if host.endswith("youtu.be"):
            vid = parsed.path.strip("/").split("/")[0]
        elif host.endswith("youtube.com"):
            parts = [p for p in parsed.path.split("/") if p]
            if len(parts) > 1 and parts[0] in ("shorts", "live", "embed"):
                vid = parts[1]
            elif parts and parts[0] == "watch":
                vid = parse_qs(parsed.query).get("v", [None])[0]
        if not vid or not _YT_VIDEO_ID_RE.match(vid):
            return None
        return "https://i.ytimg.com/vi/%s/hqdefault.jpg" % vid
    except Exception:
        return None


# Muxed YouTube files live in the app cache dir; keep a small LRU set so
# re-watching a video is instant without letting the cache grow unbounded.
_YT_KEEP = 8


def _youtube_cache_dir():
    return os.path.join(GLib.get_user_cache_dir(), "gnostr", "yt")


def _media_url_allowed(url):
    """MEDIA-PIPELINE-INJECTION: scheme/content gate for untrusted media URLs.

    kind-0 ``picture`` (and any post/video URL field) is attacker-controlled
    content. Only these may reach the playbin3 builder:

    * ``http://`` / ``https://`` carrying no whitespace and no ``!`` — those
      characters are Gst.parse_launch pipeline-link syntax, so a URL with
      them is an injection attempt, not a media URI.
    * ``file://`` whose realpath sits inside the YouTube cache dir — the only
      legitimate local files are the muxed downloads ``_youtube_download``
      writes there. Anything else (e.g. ``file:///etc/...``) is rejected, so
      a kind-0 picture can never turn the player into a local file reader.

    Defence-in-depth: the builder itself creates playbin3 via
    ``ElementFactory.make`` + ``set_property("uri", ...)`` (data, never
    parsed pipeline syntax), so even a URL that slipped past this gate could
    not inject pipeline elements.
    """
    if not url or not isinstance(url, str):
        return False
    if any(ch.isspace() for ch in url) or "!" in url:
        return False
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    scheme = (parsed.scheme or "").lower()
    if scheme in ("http", "https"):
        return True
    if scheme != "file" or not parsed.path:
        return False
    try:
        real = os.path.realpath(parsed.path)
        cache = os.path.realpath(_youtube_cache_dir())
        return os.path.commonpath([cache, real]) == cache
    except Exception:
        return False


def _last_stderr_line(stderr):
    """VID-CODEC: short human reason from yt-dlp stderr (last non-empty line)."""
    if not stderr:
        return ""
    lines = [ln.strip() for ln in str(stderr).splitlines() if ln.strip()]
    return lines[-1][:120] if lines else ""


def _youtube_download(url):
    """Mux a YouTube video locally with yt-dlp.

    VID-CODEC: returns ``(local_uri, failure_reason)`` — exactly one is
    non-None. The reason is a short human string (timeout / yt-dlp
    stderr last line) surfaced as a toast at the play site; the old
    silent print-and-None left phone users with no diagnosis.

    YouTube retired combined A/V progressive streams (Oct 2026): the old
    `best[ext=mp4]` selector resolves a URL that 403s at fetch time, and the
    remaining HLS muxed variants reach PLAYING but die in tsdemux on this
    GStreamer build (Apple's HLS plays fine — the failure is YouTube-specific).
    yt-dlp's DASH pair muxed to a local file by the bundled ffmpeg is the only
    path verified end-to-end on the Librem 5 (PLAYING, sustained).
    """
    try:
        out_dir = _youtube_cache_dir()
        os.makedirs(out_dir, exist_ok=True)
        # Belt-and-braces: tokens can arrive wrapped in bot markup or
        # backticks (see _is_youtube); hand yt-dlp only the bare URL.
        m = re.search(r"https?://\S+", url)
        url = m.group(0).rstrip("`'\"") if m else url
        # VID-COOKIES: user-configurable Netscape cookies file — only when
        # the setting is set AND the file exists (cookies_args owns that
        # gate). The PATH is all that ever reaches argv; contents are
        # never read, logged, or surfaced.
        cookies = yt_cookies.cookies_args()
        base = [
            "yt-dlp",
            "--no-warnings",
            "--no-progress",
            "--no-playlist",
            "-f",
            # VID-CODEC: ranked from the runtime codec probe (video_policy),
            # not a hardcoded height cap — the old selector resolved AV1
            # 720p that Cortex-A53 has no hardware decode for.
            video_policy.selector(),
            "-o",
            os.path.join(out_dir, "%(id)s.%(ext)s"),
        ]
        # VID-PROXY-MEDIA: yt-dlp speaks the curl dialect — socks5h when
        # remote DNS is on (default) so .onion hostnames go to tor verbatim.
        # Read at call time: a Settings toggle applies to the next download.
        # Onion hosts only: clearnet media (YouTube) is blocked or throttled
        # from tor exits, so proxying it breaks playback for zero gain.
        proxy_args = []
        if proxy_settings.host_is_onion(url):
            dl_proxy = proxy_env.socks_dl_url()
            if dl_proxy:
                proxy_args = ["--proxy", dl_proxy]
        cmd = base + cookies + proxy_args
        cmd.append(url)
        # VID-SABR: cookieless variant for the one-shot auto-retry below.
        cmd_nocookies = base + proxy_args + [url]

        def _attempt(argv):
            """One yt-dlp run -> (ok, reason, stderr, returncode).

            reason is pre-set only for non-CalledProcessError failures
            (timeout, unexpected exception); marker-based classification
            happens at the call site so the retry rule can see raw stderr.
            """
            try:
                subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=300,
                    check=True,
                )
            except subprocess.TimeoutExpired:
                return False, "yt-dlp timed out after 300s", "", None
            except subprocess.CalledProcessError as exc:
                return False, None, getattr(exc, "stderr", "") or "", exc.returncode
            except Exception as exc:
                return False, str(exc) or exc.__class__.__name__, "", None
            return True, None, "", 0

        ok, reason, stderr, returncode = _attempt(cmd)
        # VID-SABR: YouTube serves logged-in Premium sessions a SABR-only
        # player response yt-dlp cannot extract, so cookies that trip the
        # SABR/bot wall are worse than none (anonymous works on the same
        # IP). Retry ONCE cookieless, exactly on marker failures — never
        # on timeouts or non-marker failures, never more than once.
        if (
            not ok
            and reason is None
            and cookies
            and (
                yt_cookies.is_sabr_error(stderr)
                or yt_cookies.is_bot_check_error(stderr)
            )
        ):
            ok, reason, stderr, returncode = _attempt(cmd_nocookies)
        if not ok:
            if reason is None:
                # VID-COOKIES: actionable reason — the bot-check wall is
                # solvable via the Settings cookies file, not a dead end.
                if yt_cookies.is_bot_check_error(stderr):
                    reason = yt_cookies.BOT_CHECK_REASON
                elif yt_cookies.is_sabr_error(stderr):
                    # VID-SABR: cookies were in play on the first attempt
                    # (even if the cookieless retry produced this stderr)
                    # — point at the setting; otherwise it is a session
                    # restriction with nothing to clear.
                    reason = (
                        yt_cookies.SABR_COOKIES_REASON
                        if cookies
                        else yt_cookies.SABR_SESSION_REASON
                    )
                else:
                    reason = _last_stderr_line(stderr) or f"yt-dlp exited {returncode}"
            # VID-CODEC: keep the console line, but now the reason also
            # travels back to the play site as a toast (was silent).
            print(f"Failed to download YouTube video: {reason}")
            return None, reason
        files = sorted(
            (
                os.path.join(out_dir, f)
                for f in os.listdir(out_dir)
                if not f.endswith((".part", ".ytdl"))
            ),
            key=os.path.getmtime,
            reverse=True,
        )
        for stale in files[_YT_KEEP:]:
            try:
                os.remove(stale)
            except OSError:
                pass
        if not files:
            return None, "yt-dlp produced no media file"
        return Gio.File.new_for_path(files[0]).get_uri(), None
    except Exception as e:
        # Setup/cleanup failures (cache dir, listdir) — rare, but the
        # reason still travels to the play site instead of vanishing.
        print(f"Failed to download YouTube video: {e}")
        return None, str(e) or e.__class__.__name__


# IMGZOOM: fullscreen viewer texture cap (mirrors GNOSTR_VIDEO_CAP for video
# frames): the viewer shows full-res up to this cap so phones never hold a
# 4000px texture; 0x0 disables the cap. Parsed at call time so tests can
# monkeypatch the env without a module reload.
def _parse_image_view_cap():
    try:
        w, h = os.environ.get("GNOSTR_IMAGE_VIEW_CAP", "").lower().split("x", 1)
        return max(0, int(w)), max(0, int(h))
    except Exception:
        return 2048, 2048


# link-enrichment-v1 §6.2: thumb-class network budget. The 10 s timeout and
# the 512 KB response cap are THUMB-CLASS ONLY — a 512 KB cap on inline
# photos would reject legitimate full-size images, so avatars/banners/
# inline images keep the plain uncapped path (decision recorded on the
# GNOSTR-LFLINKS-D card).
_THUMB_TIMEOUT_S = 10
_THUMB_MAX_BYTES = 512 * 1024


def _thumb_get(url):
    """Thumb-class network GET (spec §6.2 step 3): shared SOCKS5-aware
    opener (proxy_opener.proxy_opener(), Tor honored), 10 s timeout, 512 KB
    response cap — returns None when the response is larger (abort; never
    download megabytes for a 120x68 slot)."""
    req = urllib.request.Request(url)  # UA forced by the opener
    opener = proxy_opener.proxy_opener()
    with opener.open(req, timeout=_THUMB_TIMEOUT_S) as r:
        data = r.read(_THUMB_MAX_BYTES + 1)
    return data if len(data) <= _THUMB_MAX_BYTES else None


class ImageLoader:
    _executor = concurrent.futures.ThreadPoolExecutor(max_workers=6)
    _cache = OrderedDict()  # bounded LRU: evicts oldest beyond _CACHE_MAX
    _cache_lock = threading.Lock()
    _ongoing = {}
    _ongoing_lock = threading.Lock()
    _CACHE_MAX = 64  # keep texture memory bounded on mobile
    _thumb_disk_cache = None  # None=uninit, False=disabled, else ThumbCache
    MAX_WIDTH = (
        800  # max inline image dimension (main.py detect_display_metrics may override)
    )

    @staticmethod
    def load_avatars(url, callback):
        ImageLoader._request_image(url, callback, size=(64, 64))

    @staticmethod
    def load_thumb(url, callback):
        """Thumb-class load (link-enrichment-v1 §6.2): mem LRU -> disk tier
        -> capped network GET, all on the shared 6-worker pool (no new
        pool, single-flight unchanged). callback(texture-or-None) runs on
        the main thread; None means the caller keeps its placeholder —
        deliberately NO image-missing icon here (that swap belongs to
        load_image_into_widget's inline contract; a link card degrades
        silently per spec §6.2 step 4)."""
        ImageLoader._request_image(url, callback, thumb=True)

    @staticmethod
    def _thumb_disk():
        """Shared ThumbCache for the disk tier, or None when the cache dir
        is unusable (then thumbs are network-only — still correct, just
        not warm across restarts). Tests inject
        ImageLoader._thumb_disk_cache = ThumbCache(tmpdir)."""
        if ImageLoader._thumb_disk_cache is None:
            try:
                from .util.thumb_cache import ThumbCache

                ImageLoader._thumb_disk_cache = ThumbCache()
            except Exception:
                ImageLoader._thumb_disk_cache = False
        return ImageLoader._thumb_disk_cache or None

    @staticmethod
    def load_full_image(url, callback, author_pk=None):
        """IMGZOOM: request the viewer-size texture (GNOSTR_IMAGE_VIEW_CAP
        cap) — a separate cache entry from the inline cap so opening the
        fullscreen viewer never serves the capped inline texture."""
        ImageLoader._request_image(url, callback, author_pk=author_pk, full=True)

    @staticmethod
    def _cache_key(url, full=False):
        # IMGZOOM: the cap-class part of the key — inline (capped) and viewer
        # (view-cap) textures for one URL must not shadow each other.
        return (url, "full" if full else "cap")

    @staticmethod
    def _full_target_size(pix):
        w, h = pix.get_width(), pix.get_height()
        cap_w, cap_h = _parse_image_view_cap()
        if not cap_w or not cap_h:
            return w, h
        scale = min(cap_w / w, cap_h / h, 1.0)
        return max(1, int(w * scale)), max(1, int(h * scale))

    @staticmethod
    def load_image_into_widget(
        url,
        container,
        spinner,
        window_ref=None,
        max_height=None,
        author_pk=None,
        width_hint=None,
    ):
        def on_ready(texture):
            # NIPW-P1-FIX Bug B: this callback can fire MORE THAN ONCE for
            # the same container (first fetch fails -> image-missing icon;
            # Blossom recovery re-fires -> Picture). Gtk.Box.append
            # asserts the child has no parent, so a blind second append
            # burst 'gtk_box_append: child == NULL' CRITICALs. Clearing
            # every existing child (spinner OR previously shown widget)
            # before appending makes on_ready idempotent — the recovery
            # replaces the failure icon instead of stacking on it.
            child = container.get_first_child()
            while child is not None:
                container.remove(child)
                child = container.get_first_child()

            if texture:
                width = texture.get_width()
                height = texture.get_height()
                ratio = width / height if height > 0 else 1.0

                available_width = 600
                if width_hint:
                    # AW-G13: explicit column width from the caller (the
                    # article reader passes its clamp column). Wins over
                    # the window_ref heuristic; callers that pass nothing
                    # keep the previous behavior untouched.
                    available_width = width_hint
                elif window_ref:
                    win_w = window_ref.get_width()
                    if win_w < 650:
                        available_width = win_w - 40
                    else:
                        available_width = 600

                req_height = int(available_width / ratio)
                if max_height:
                    # Banner-style slot: cap the height and cover-crop so a
                    # tall portrait banner can't eat the whole screen.
                    req_height = min(req_height, max_height)
                container.set_size_request(-1, req_height)

                p = Gtk.Picture.new_for_paintable(texture)
                p.set_can_shrink(True)
                p.set_content_fit(
                    Gtk.ContentFit.COVER if max_height else Gtk.ContentFit.CONTAIN
                )
                p.set_halign(Gtk.Align.FILL)

                container.append(p)
            else:
                container.append(Gtk.Image.new_from_icon_name("image-missing-symbolic"))

        ImageLoader._request_image(url, on_ready, size=None, author_pk=author_pk)

    @staticmethod
    def _request_image(
        url, callback, size=None, author_pk=None, full=False, thumb=False
    ):
        if not url:
            callback(None)
            return

        key = ImageLoader._cache_key(url, full)
        with ImageLoader._cache_lock:
            if key in ImageLoader._cache:
                callback(ImageLoader._cache[key])
                return

        if thumb:
            # Negative cache (spec §6.1): a URL that failed this session is
            # not retried — scrolling must not re-hit broken thumbnails.
            _cache = ImageLoader._thumb_disk()
            if _cache is not None and _cache.is_negative(url):
                callback(None)
                return

        with ImageLoader._ongoing_lock:
            if key in ImageLoader._ongoing:
                ImageLoader._ongoing[key].append((callback, size))
                return
            else:
                ImageLoader._ongoing[key] = [(callback, size)]

        ImageLoader._executor.submit(
            ImageLoader._worker_fetch, url, size, author_pk, full, thumb
        )

    @staticmethod
    def _worker_fetch(url, size=None, author_pk=None, full=False, thumb=False):
        texture = None
        data = None
        # link-enrichment-v1 §6.2: the thumb class adds the disk tier +
        # negative cache + response cap; every other image class keeps the
        # plain network path untouched.
        cache = ImageLoader._thumb_disk() if thumb else None
        try:
            if url.startswith("http"):
                if thumb:
                    if cache is not None:
                        path = cache.path_for(url)
                        if os.path.exists(path):
                            # Disk hit: decode on this worker thread
                            # (new_from_filename, spec §6.2 step 2 — 1-3 ms
                            # for an mqdefault jpg on aarch64).
                            texture = Gdk.Texture.new_from_filename(path)
                            if texture is None:
                                cache.discard(url)  # corrupt file: refetch
                        if texture is None:
                            data = cache.fetch(url, _thumb_get)
                    elif texture is None:
                        try:
                            data = _thumb_get(url)
                        except Exception:
                            data = None
                else:
                    req = urllib.request.Request(url)  # UA forced by the opener
                    # Media routes through the shared SOCKS5 opener when the
                    # proxy is on (spec gnostr-tor-onion-support-v1 §3 T7: an
                    # unrouted image fetch leaks the user IP to every image
                    # host). Disabled (default) = plain direct opener.
                    opener = proxy_opener.proxy_opener()
                    with opener.open(req, timeout=15) as r:
                        data = r.read()
        except Exception:
            data = None
        if not data and author_pk:
            # NIPW-P1: dead content-addressed link -> try the author's
            # Blossom servers (NIP-B7/BUD-03). resolve_blob verifies the
            # blob's sha256 against the hash in the URL before returning
            # it, so wrong bytes can never be decoded here. Runs on this
            # worker thread only — the GLib main loop is never blocked.
            _alt, data = media_resolver.resolve_blob(url, author_pk)
        if data:
            try:
                loader = GdkPixbuf.PixbufLoader()
                loader.write(data)
                loader.close()
                pix = loader.get_pixbuf()
                if pix:
                    # Downscale before texture creation — never hold full-res
                    # textures on mobile. size=(w,h) fits within box; None caps to MAX_WIDTH.
                    # IMGZOOM: full=True (fullscreen viewer) uses the view cap
                    # instead of the inline cap — same philosophy as
                    # _MAX_VIDEO_WIDTH/HEIGHT for video frames.
                    if full:
                        nw, nh = ImageLoader._full_target_size(pix)
                    else:
                        nw, nh = ImageLoader._target_size(pix, size)
                    if nw < pix.get_width() or nh < pix.get_height():
                        pix = pix.scale_simple(nw, nh, GdkPixbuf.InterpType.BILINEAR)
                    texture = Gdk.Texture.new_for_pixbuf(pix)
            except Exception:
                texture = None
            if texture is None and cache is not None:
                # Bytes arrived but are not a decodable image: same
                # session-dead as a failed GET (spec §6.2 step 4).
                cache.mark_negative(url)
        GLib.idle_add(
            ImageLoader._notify_main_thread,
            ImageLoader._cache_key(url, full),
            texture,
        )

    @staticmethod
    def _target_size(pix, size=None):
        w, h = pix.get_width(), pix.get_height()
        if size and size[0] and size[1]:
            scale = min(size[0] / w, size[1] / h, 1.0)
        else:
            scale = min(ImageLoader.MAX_WIDTH / w, 1.0)
        return max(1, int(w * scale)), max(1, int(h * scale))

    @staticmethod
    def _notify_main_thread(key, texture):
        if texture:
            with ImageLoader._cache_lock:
                ImageLoader._cache[key] = texture
                ImageLoader._cache.move_to_end(key)
                while len(ImageLoader._cache) > ImageLoader._CACHE_MAX:
                    ImageLoader._cache.popitem(last=False)

        with ImageLoader._ongoing_lock:
            callbacks = ImageLoader._ongoing.pop(key, [])

        for cb, size in callbacks:
            cb(texture)
        return False


def _pause_for_viewport(video):
    """VID-2: pause a playing player and remember it was user-playing, so the
    viewport scan can resume it when it scrolls back into view. No-op when the
    widget is already paused (a user pause must not be resumed later)."""
    pipeline = getattr(video, "_pipeline", None)
    if pipeline is not None and getattr(video, "_is_playing", False):
        pipeline.set_state(Gst.State.PAUSED)
        video._is_playing = False
        video._offscreen_paused = True
        _video_state_changed(video)


def _resume_if_viewport_paused(video):
    """VID-2 counterpart: resume ONLY players we paused for visibility — never
    one the user paused deliberately."""
    pipeline = getattr(video, "_pipeline", None)
    if pipeline is not None and getattr(video, "_offscreen_paused", False):
        pipeline.set_state(Gst.State.PLAYING)
        video._is_playing = True
        video._offscreen_paused = False
        _video_state_changed(video)


def _video_state_changed(video):
    """VID-S2: tell the window its staged player's playing state may have
    changed, so MainWindow._sync_video_idle_inhibit can hold/release the
    IDLE inhibit. The callback is attached by VideoPlayer.stage_enter and
    cleared by stage_exit — unstaged players pay one getattr and move on."""
    cb = getattr(video, "_video_state_cb", None)
    if cb is not None:
        try:
            cb()
        except Exception:
            pass


# --------------------------------------------------------------- VID-FLX1-NV12
# Video tier machinery. "cpu" is the historical capped chain (decode ->
# videoconvert -> videoscale -> sink: every frame copied and color-converted
# in software). "nv12" is the direct chain for FLX1-class devices: the V4L2
# stateful decoder outputs NV12 in system memory and gtk4paintablesink
# uploads it to GL as-is (no videoconvert, no videoscale). "dmabuf"
# (VID-FLX1-DMABUF) is the zero-copy chain: the decoder exports NV12 as DRM
# PRIME dmabufs (capture-io-mode=dmabuf) and the GL sink imports them via
# EGLImage — frames never touch system memory. GNOSTR_VIDEO_TIER forces a
# tier for on-device A/B measurement; otherwise the video_probe gate
# decides. A runtime caps-negotiation failure floors auto-selection one
# tier down (dmabuf -> nv12 -> cpu), so a device that cannot sustain a
# tier at runtime never rebuilds it.

_TIER_ORDER = ("dmabuf", "nv12", "cpu")
_tier_floor = None  # set by _downgrade_tier after a runtime negotiation failure


def _next_tier_down(tier):
    """dmabuf -> nv12 -> cpu -> None (cpu is terminal — nothing below it)."""
    try:
        i = _TIER_ORDER.index(tier)
    except ValueError:
        return None
    return _TIER_ORDER[i + 1] if i + 1 < len(_TIER_ORDER) else None


def _downgrade_tier(tier):
    """Record a runtime negotiation failure at `tier`: future auto-selection
    never builds above the tier below the one that just failed. Returns the
    tier to rebuild at, or None when there is nothing below."""
    global _tier_floor
    nxt = _next_tier_down(tier)
    if nxt is not None:
        idx = _TIER_ORDER.index(nxt)
        # The floor only ever moves down the order (toward cpu).
        if _tier_floor is None or _TIER_ORDER.index(_tier_floor) < idx:
            _tier_floor = nxt
    return nxt


def _is_negotiation_error(err):
    """True when a bus error is a caps-negotiation failure. Matched on the
    stable GStreamer error text ("Failed to negotiate caps" from
    decodebin3/playbin3, "not-negotiated" from sink negotiation) — the
    domain/code enum members are inconsistently exposed across PyGObject
    builds, the message strings are not."""
    try:
        text = (err.message or "").lower()
    except Exception:
        return False
    return "negotiat" in text


def _select_video_tier():
    """Which video tier this pipeline uses: "dmabuf" (zero-copy), "nv12"
    (direct, system memory), or "cpu" (capped videoconvert chain).
    GNOSTR_VIDEO_TIER=cpu|nv12|dmabuf forces a tier for on-device A/B
    measurement without a rebuild — the PERF line's tier stays measured from
    negotiated caps, so the log always reflects what ran. The env override
    always wins (explicit operator choice); auto-selection respects the
    runtime floor set by _downgrade_tier."""
    forced = os.environ.get("GNOSTR_VIDEO_TIER", "").strip().lower()
    if forced in _TIER_ORDER:
        return forced
    if video_probe.dmabuf_tier_available():
        auto = "dmabuf"
    elif video_probe.nv12_tier_available():
        auto = "nv12"
    else:
        auto = "cpu"
    if _tier_floor is not None and _TIER_ORDER.index(auto) < _TIER_ORDER.index(
        _tier_floor
    ):
        return _tier_floor
    return auto


def _caps_framerateless(caps):
    """True when negotiated caps carry framerate 0/1 (or no framerate field).

    GIF/animated-image decoders (gifdec) negotiate framerate=(fraction)0/1 —
    "unknown". Such streams can also carry zero-duration frames (GIF frames
    with delay 0), which is what trips videorate (see _install_fps_cap_guard).
    """
    if caps is None or caps.is_any() or caps.is_empty():
        return False
    for i in range(caps.get_size()):
        st = caps.get_structure(i)
        if st is None or not st.has_field("framerate"):
            return True
        ok, num, _den = st.get_fraction("framerate")
        if not ok or num == 0:
            return True
    return False


def _install_fps_cap_guard(sink_bin, vr, ghost, next_el):
    """Remove the fps-cap videorate when the source turns out framerate-less.

    videorate in drop-only mode cannot compute an output duration for a
    zero-duration buffer when the framerate is 0/1 (unknown): it hits an
    internal g_assert (gst_video_rate_push_buffer:
    GST_BUFFER_DURATION (outbuf) != 0) and g_abort()s the whole process —
    not a catchable GStreamer error. GIF frames with delay 0 produce exactly
    that (caps framerate 0/1, buffer duration 0). Upstream fixed only the
    *invalid*-duration variant (gstreamer#2886, commit 6b5dab38d6db,
    backported via MR !9829); the zero-duration variant still aborts on
    current GStreamer (verified on 1.26.11), so this app-side bypass stays
    regardless of runtime version. Caps negotiate during PAUSED — before any
    buffer flows — so rewiring at notify::caps time precedes the assert path:
    the ghost is retargeted straight to the next element and videorate is
    dropped from the bin (set_target replays the stored CAPS event to the
    new target, so no manual event push is needed).
    """

    def _on_caps(pad, pspec):
        caps = pad.get_current_caps()
        if not _caps_framerateless(caps):
            return
        if vr.get_parent() is None:
            return  # already bypassed
        try:
            next_sink = next_el.get_static_pad("sink")
            vr.get_static_pad("src").unlink(next_sink)
            ghost.set_target(next_sink)
            sink_bin.remove(vr)
            _vlog("🎬 [Video] framerate-less source: fps_cap videorate bypassed")
        except Exception as exc:
            _vlog(f"🎬 [Video] fps_cap guard rewire failed: {exc}")

    vr.get_static_pad("sink").connect("notify::caps", _on_caps)


def _build_nv12_sink_bin(sink_el, dmabuf=False):
    """Direct sink bin: capsfilter -> gtk4paintablesink. Exactly the card
    chain — no videorate, no videoconvert, no videoscale (GTK scales
    GPU-side at paint). dmabuf=False: system-memory NV12 (nv12 tier).
    dmabuf=True: video/x-raw(memory:DMABuf),format=NV12 — the decoder must
    export dmabufs (capture-io-mode=dmabuf) and the sink must import them;
    a runtime negotiation failure is caught by the fallback chain. Returns
    None if the bin cannot be built so the caller falls back to the capped
    cpu chain."""
    try:
        sink_bin = Gst.Bin.new()
        cap = Gst.ElementFactory.make(
            "capsfilter", "dmabuf_direct" if dmabuf else "nv12_direct"
        )
        if cap is None:
            return None
        cap.set_property(
            "caps",
            Gst.Caps.from_string(
                "video/x-raw(memory:DMABuf),format=NV12"
                if dmabuf
                else "video/x-raw,format=NV12"
            ),
        )
        chain = [cap, sink_el]
        for el in chain:
            sink_bin.add(el)
        for a, b in zip(chain, chain[1:]):
            a.link(b)
        ghost = Gst.GhostPad.new("sink", chain[0].get_static_pad("sink"))
        if ghost is None or not sink_bin.add_pad(ghost):
            return None
        return sink_bin
    except Exception:
        return None


def _apply_decoder_io_mode(pipeline, nick="mmap"):
    """Wire capture-io-mode=<nick> onto the hardware decoder as playbin3
    creates it. playbin3 has NO decoder-props property (verified absent on
    GStreamer 1.26 — the earlier structure-based version silently no-opped,
    every FLX1 run logged driver-default); its real configuration hook is
    the element-setup signal, fired for every internal element at creation
    time while the element is still configurable. The enum value is READ
    live from the driver's capture-io-mode nick table (mmap for the nv12
    tier, dmabuf for the zero-copy tier). Returns the enum value wired, or
    None when the driver's enum has no readable nick — then the driver
    default stands, never a guessed number."""
    io_val = video_probe.capture_io_mode_value(video_probe.NV12_TIER_DECODER, nick)
    if io_val is None:
        return None

    def on_element_setup(_playbin, element):
        try:
            factory = element.get_factory()
            if factory is None or factory.get_name() != video_probe.NV12_TIER_DECODER:
                return
            element.set_property("capture-io-mode", io_val)
        except Exception:
            pass  # property rejected — driver default stands for that element

    try:
        pipeline.connect("element-setup", on_element_setup)
    except Exception:
        return None
    return io_val


_MEDIA_BUILD_MIN_GAP_MS = 200.0
_media_build_state = {"last": -_MEDIA_BUILD_MIN_GAP_MS}


def _schedule_media_build(url, container, spinner, window_ref, original_url=None,
                          author_pk=None):
    """VID-DECODE-UX: stagger playbin3 builds. Each build costs ~100-300 ms
    of main-thread time on the FLX1; a burst of card renders blocked the GLib
    loop for 881-1625 ms (main-loop lag probe, 2026-11-13 log) — that block
    IS the perceived stutter, not decode (fps_dropped=0). A spinner is already
    up, so a <=200 ms stagger is invisible while the burst stall is not."""
    def _run():
        if container.get_parent() is None:
            return False  # card scrolled away / re-rendered while queued
        _media_build_state["last"] = GLib.get_monotonic_time() / 1000.0
        VideoPlayer.load_and_play(
            url, container, spinner, window_ref, original_url,
            autoplay=True, author_pk=author_pk,
        )
        return False

    now = GLib.get_monotonic_time() / 1000.0
    wait = _MEDIA_BUILD_MIN_GAP_MS - (now - _media_build_state["last"])
    if wait <= 0:
        _run()
    else:
        GLib.timeout_add(int(wait), _run)


class VideoLoader:
    @staticmethod
    def load_and_play(url, container, spinner, window_ref=None, autoplay=False,
                      author_pk=None):
        VideoPlayer.load_and_play(
            url, container, spinner, window_ref, autoplay=autoplay,
            author_pk=author_pk,
        )


class VideoPlayer:
    _cache = OrderedDict()  # bounded LRU of live players
    _lock = threading.Lock()
    _executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    _pending = set()  # in-flight futures; drain_for_test() waits on these
    _pending_lock = threading.Lock()
    _CACHE_MAX = 6  # tear down decoders once they scroll far out of view
    # VID-CODEC: main-thread callback receiving a short failure reason when
    # a YouTube download/mux fails (installed by MainWindow to raise a
    # toast). None = no reporter (tests, headless).
    _error_reporter = None

    @staticmethod
    def set_error_reporter(fn):
        """Install the failure-reason callback (VID-CODEC toast path)."""
        VideoPlayer._error_reporter = fn

    @staticmethod
    def _submit(fn, *args):
        """Tracked executor submit so tests can await in-flight work."""
        fut = VideoPlayer._executor.submit(fn, *args)
        with VideoPlayer._pending_lock:
            VideoPlayer._pending.add(fut)

        def _done(f):
            with VideoPlayer._pending_lock:
                VideoPlayer._pending.discard(f)

        fut.add_done_callback(_done)
        return fut

    @staticmethod
    def load_and_play(
        url, container, spinner, window_ref=None, original_url=None, autoplay=False,
        author_pk=None
    ):
        # NIPW-P1-FIX (Bug B twin, video path): _blossom_swap and the tier
        # retries re-deliver through THIS same on_ready closure. Track what
        # this closure last appended so a second delivery removes it before
        # appending — Gtk refuses to parent an already-parented child
        # (gtk_box_append Gtk-CRITICAL burst in the FLX1 2026-11 log).
        delivered = []

        def on_ready(video):
            # VID-1: a gated player (real video, autoplay tap) keeps the
            # spinner + percent label visible until the buffer threshold is
            # reached; the bus handler removes them when PLAYING starts.
            gated = video is not None and getattr(video, "_buffer_gate", False)
            if spinner and not gated and spinner.get_parent() == container:
                container.remove(spinner)

            prev = delivered[0] if delivered else None
            if prev is not None and prev.get_parent() == container:
                container.remove(prev)
            delivered.clear()

            if video:
                req_w, req_h = container.get_size_request()
                if req_w > 0 and req_h > 0:
                    video.set_size_request(req_w, req_h)
                else:
                    video.set_size_request(-1, 200)
                video.set_halign(Gtk.Align.FILL)
                video.set_valign(Gtk.Align.FILL)

                if video.get_parent() is not None:
                    video.get_parent().remove(video)
                container.append(video)
                delivered.append(video)
                VideoPlayer._start_position_timer(container, video)
                # VID-S1: a pipeline now exists — reveal the expand button,
                # and honour an expand tap that arrived before delivery.
                expand = getattr(container, "_expand_btn", None)
                if expand is not None:
                    expand.set_visible(True)
                if getattr(container, "_pending_stage_enter", False):
                    container._pending_stage_enter = False
                    VideoPlayer.stage_enter(window_ref, container)
                if autoplay and hasattr(video, "_pipeline"):
                    if gated:
                        VideoPlayer._attach_buffer_label(container, video, spinner)
                    else:
                        video._pipeline.set_state(Gst.State.PLAYING)
                        video._is_playing = True
                        _video_state_changed(video)  # VID-S2: staged autoplay

            else:
                # video-x-generic-symbolic: video-symbolic is absent from
                # the GNOME runtime (GNOSTR-ICON pass 2026-12,
                # tests/runtime-icons-51.txt) and rendered a broken glyph.
                icon = Gtk.Image.new_from_icon_name("video-x-generic-symbolic")
                container.append(icon)
                delivered.append(icon)

        VideoPlayer._fetch_player(
            url, on_ready, original_url=original_url, autoplay=autoplay,
            author_pk=author_pk,
        )

    @staticmethod
    def _fetch_player(url, callback, original_url=None, autoplay=False,
                      author_pk=None):
        with VideoPlayer._lock:
            if url in VideoPlayer._cache:
                cached_video = VideoPlayer._cache[url]
                # If the cached pipeline was evicted (set NULL, _pipeline=None),
                # the widget is dead/blank — treat it as a miss so a fresh
                # pipeline + widget are built (fixes blank video after navigating
                # away and back). Drop the dead entry and fall through to rebuild.
                if getattr(cached_video, "_pipeline", None) is None:
                    del VideoPlayer._cache[url]
                else:
                    if original_url and hasattr(cached_video, "_original_url"):
                        cached_video._original_url = original_url
                    VideoPlayer._cache.move_to_end(url)  # LRU touch
                    callback(cached_video)
                    return

        if _is_youtube(url):
            # YouTube has no stream playbin3 can consume directly on this
            # runtime (see _youtube_download): mux locally off the main
            # thread, then build the pipeline from the file on the main loop.
            VideoPlayer._submit(
                VideoPlayer._prepare_youtube, url, callback, original_url, autoplay
            )
            return
        VideoPlayer._build_async(
            url, callback, original_url, autoplay, None, None, author_pk
        )

    @staticmethod
    def _prepare_youtube(url, callback, original_url, autoplay):
        """Worker-thread step: download+mux, then hand off to the main loop."""
        local_uri, reason = _youtube_download(url)
        if local_uri is None:
            # VID-CODEC: surface the short reason (timeout / yt-dlp stderr
            # last line) on the main loop before the None callback — the
            # failure used to be invisible to the user.
            reporter = VideoPlayer._error_reporter
            if reporter is not None:
                GLib.idle_add(reporter, reason or "download failed")
            GLib.idle_add(callback, None)
            return
        # VID-FLX1-FREEZE: submit straight to the executor (thread-safe);
        # no idle_add hop needed since the build left the main loop.
        VideoPlayer._build_async(
            local_uri,
            callback,
            original_url or url,
            autoplay,
            url,
        )

    @staticmethod
    def _fallback_rebuild(pipeline, media_url):
        """Runtime tier fallback (VID-FLX1-DMABUF): a direct tier failed caps
        negotiation at runtime. Floor the tier (future pipelines skip the
        broken one), tear this pipeline down, and rebuild the same URL one
        tier down via force_tier — dmabuf -> nv12 -> cpu, cpu is terminal.
        Returns True when a rebuild was scheduled."""
        tier = getattr(pipeline, "_video_tier", "cpu")
        nxt = _downgrade_tier(tier)
        print(
            f"🎬[PERF] tier={tier} negotiation failed — "
            + (f"rebuilding at tier={nxt}" if nxt else "no tier below, giving up")
        )
        if nxt is None:
            return False
        try:
            video_probe.stop_sampler(pipeline, media_url)
        except Exception:
            pass
        try:
            pipeline.set_state(Gst.State.NULL)
        except Exception:
            pass
        args = getattr(pipeline, "_tier_rebuild", None)
        if args is None:
            return False
        url, callback, original_url, autoplay, cache_key = args[:5]
        author_pk = args[5] if len(args) > 5 else None
        blossom_tried = args[6] if len(args) > 6 else False
        VideoPlayer._build_async(
            url,
            callback,
            original_url,
            autoplay,
            cache_key,
            nxt,
            author_pk,
            blossom_tried,
        )
        return True

    @staticmethod
    def _blossom_eligible(media_url, author_pk, blossom_tried):
        """Cheap main-thread pre-check for the NIPW-P1 recovery path: only
        content-addressed URLs with a known author, feature ON, and no
        recovery already attempted for this load."""
        return bool(
            not blossom_tried
            and author_pk
            and media_resolver.content_hash(media_url)
            and media_resolver.enabled()
        )

    @staticmethod
    def _blossom_recovery(pipeline, url, callback, original_url, autoplay,
                          cache_key, author_pk):
        """Worker thread (NIPW-P1): resolve a dead content-addressed URL
        via the author's Blossom servers (NIP-B7/BUD-03). On a hash-verified
        hit, rebuild the pipeline on the main loop with the recovered URL;
        on any failure keep the existing broken-media UX (never wrong
        bytes). blossom_tried=True on the rebuild so a second failure does
        not loop."""
        alt = media_resolver.resolve(url, author_pk)
        if not alt:
            return
        GLib.idle_add(
            VideoPlayer._blossom_swap,
            pipeline, alt, callback, original_url or url, autoplay,
            cache_key, author_pk,
        )

    @staticmethod
    def _blossom_swap(pipeline, alt_url, callback, original_url, autoplay,
                      cache_key, author_pk):
        """Main-thread half of the recovery: tear the dead pipeline down and
        build a fresh one at the verified Blossom URL (cached under the
        original URL so later loads skip the dead host entirely)."""
        try:
            video_probe.stop_sampler(pipeline, original_url)
        except Exception:
            pass
        try:
            pipeline.set_state(Gst.State.NULL)
        except Exception:
            pass
        old = getattr(pipeline, "_video", None)
        if old is not None and old.get_parent() is not None:
            old.get_parent().remove(old)
        VideoPlayer._build_async(
            alt_url, callback, original_url, autoplay,
            cache_key or original_url, None, author_pk, True,
        )
        return False

    @staticmethod
    def _build_and_deliver(
        url,
        callback,
        original_url=None,
        autoplay=False,
        cache_key=None,
        force_tier=None,
        author_pk=None,
        blossom_tried=False,
    ):
        """Synchronous build + deliver. Production paths dispatch through
        _build_async (VID-FLX1-FREEZE); this inline form stays available
        for tests and any caller that must complete before returning."""
        try:
            built = VideoPlayer._build_pipeline(url, force_tier)
        except Exception as e:
            _vlog(f"🎬 [Video] Pipeline failed: {e}")
            built = None
        VideoPlayer._deliver(
            built, url, callback, original_url, autoplay, cache_key,
            author_pk, blossom_tried,
        )

    @staticmethod
    def _build_async(
        url,
        callback,
        original_url=None,
        autoplay=False,
        cache_key=None,
        force_tier=None,
        author_pk=None,
        blossom_tried=False,
    ):
        # VID-FLX1-FREEZE: the whole build used to run on the main loop
        # (every call site reached this via GLib.idle_add). parse_launch +
        # sink-bin construction + tier probe + decoder io-mode blocked the
        # GLib loop for 4-10 s per burst on the FLX1; phoc's freeze
        # detector then disconnected the ping-silent client
        # ("Lost connection to Wayland compositor"). The build now runs on
        # the shared executor; only widget creation, bus wiring and the
        # PAUSED handoff return to the main loop via _deliver.
        VideoPlayer._submit(
            VideoPlayer._build_worker,
            url, callback, original_url, autoplay, cache_key, force_tier,
            author_pk, blossom_tried,
        )

    @staticmethod
    def _build_worker(url, callback, original_url, autoplay, cache_key,
                      force_tier, author_pk, blossom_tried):
        """Executor-thread half: build the pipeline, then hand the finished
        pipeline to the main loop for widget + bus + PAUSED."""
        try:
            built = VideoPlayer._build_pipeline(url, force_tier)
        except Exception as e:
            _vlog(f"🎬 [Video] Pipeline failed: {e}")
            built = None
        GLib.idle_add(
            VideoPlayer._deliver, built, url, callback, original_url,
            autoplay, cache_key, author_pk, blossom_tried,
        )

    @staticmethod
    def _build_pipeline(url, force_tier):
        """Executor-thread half of the build: everything up to setting the
        video-sink. GStreamer objects are thread-safe; nothing here touches
        GTK widgets. Returns (pipeline, sink, tier)."""
        pipeline = None
        try:
            _vlog(f"🎬 [Video] Building pipeline for: {url[:80]}...")
            # Issue #18: log (once per session) whether HW decoders are
            # registered in this sandbox; decodebin3 picks them by rank and
            # falls back to software automatically when absent/unsupported.
            hw_decode_report()

            # VID-PROXY-MEDIA: (re-)apply the SOCKS env right before the
            # pipeline is built. GLib pins the default proxy resolver as a
            # per-process singleton, so this binds the env resolver for
            # every media socket (souphttpsrc, HLS, ...) when Tor was ON at
            # startup; a mid-session OFF→ON toggle cannot re-bind and is
            # detected below (restart required). Proxy OFF clears the vars
            # = direct egress, no relaunch needed.
            proxy_env.apply_proxy_env()
            if proxy_env.socks_env_url() is not None:
                try:
                    # PyGObject does not expose get_type() on resolver
                    # instances (AttributeError, proven in-sandbox); the
                    # Python class name mirrors the C type name. Inside the
                    # flatpak the default resolver is GProxyResolverPortal
                    # (flatpak injects GIO_USE_PROXY_RESOLVER=portal) unless
                    # the environment module was pinned first (in-app probe
                    # verified: apply before first lookup rebinds it).
                    _res = type(Gio.ProxyResolver.get_default()).__name__
                except Exception:
                    _res = "GEnvironmentProxyResolver"
                if _res != "GEnvironmentProxyResolver":
                    _vlog(
                        "🎬 [Video] WARN: Tor ON but GIO resolver is "
                        f"{_res}, not the environment module — media may "
                        "bypass the proxy. Restart gnostr after enabling Tor."
                    )

            # MEDIA-PIPELINE-INJECTION: gate the (untrusted) URL BEFORE any
            # pipeline work — only http(s) and file:// inside the YouTube
            # cache dir pass. A rejected URL raises into the existing
            # video-error path (build fails -> callback(None) -> error UI).
            if not _media_url_allowed(url):
                _vlog(
                    f"🎬 [Video] FAIL: media URL rejected by scheme gate: "
                    f"{url[:80]}"
                )
                raise ValueError("Media URL rejected: scheme not allowed")

            # MEDIA-PIPELINE-INJECTION: never Gst.parse_launch a URL string —
            # parse_launch treats '!' as element-link syntax, so an
            # attacker-controlled kind-0 picture URI could inject arbitrary
            # pipeline elements (filesink writes, local file reads, ...).
            # Build playbin3 from the factory and set the URI as a property:
            # the value is data, never parsed as pipeline syntax.
            pipeline = Gst.ElementFactory.make("playbin3", None)

            if not pipeline:
                _vlog("🎬 [Video] FAIL: could not create playbin3 element")
                raise RuntimeError("playbin3 creation returned None")
            pipeline.set_property("uri", url)

            _vlog("🎬 [Video] Pipeline created OK")

            # VID-1: prefill a few seconds before playback. playbin3 forwards
            # buffer-size/buffer-duration to the buffering queue behind the
            # source; the download flag turns on progressive download-ahead
            # (downloadbuffer) so the stream runs ahead of the sink instead of
            # starving it on a jittery Librem 5 Wi-Fi link. Guarded: older
            # playbin3 builds or the test-suite mock may reject these.
            try:
                pipeline.set_property("buffer-duration", _BUFFER_TARGET_NS)
                pipeline.set_property("buffer-size", _BUFFER_TARGET_BYTES)
                pipeline.set_property(
                    "flags", int(pipeline.get_property("flags")) | _PLAY_FLAG_DOWNLOAD
                )
            except Exception as _buf_exc:
                _vlog(f"🎬 [Video] buffer props not applied: {_buf_exc}")

            # Use gtk4paintablesink — GStreamer renders frames to a Gdk.Paintable
            # natively in C with proper frame-dropping. No per-frame Python
            # conversion (fixes stutter on non-GIF video).
            sink = Gst.ElementFactory.make("gtk4paintablesink", "sink")
            if not sink:
                _vlog("🎬 [Video] FAIL: could not create gtk4paintablesink element")
                raise RuntimeError("gtk4paintablesink creation failed")

            # NOTE: sink runs with the DEFAULT sync/async (True). A previous
            # speculative sync=False/async=False made video play at high speed —
            # removing the clock lets the sink render frames as fast as the
            # decoder produces them, instead of pacing to real time. Reverted.
            # The felt "freeze/resume" is NOT frame drops (QOS=0, 0 evictions,
            # 0 EOS, 0 codec errors in the capture) — do not disable clock sync
            # to chase it; measure the real stall source first.

            # Task 10: cap delivered frame size. Wrap the sink in a bin that
            # converts the decoder's output to RGBA and scales it down to at
            # most _MAX_VIDEO_WIDTH x _MAX_VIDEO_HEIGHT before delivery, so the
            # per-frame paint/upload cost drops. Fall back to a direct sink if
            # the bin can't build so video always works.
            #
            # Order is measured, not guessed (pass 3, Librem 5): the bin is
            # videorate -> videoconvert(n-threads) -> videoscale -> capsfilter.
            # A capsfilter with a w/h range BEFORE the converter makes
            # decodebin3 autoplug an NV12 videoscale upstream — that path is
            # pathological on this runtime (38 s per 10 s clip vs 10.4 s for
            # convert-then-scale). videoconvert cannot scale, so the explicit
            # videoscale + exact caps live after it, inside the bin, where
            # autoplug cannot reach. The caps carry no `format` below the
            # converter's RGBA output for the same reason: format adaptation
            # must stay deterministic regardless of autoplug's choices.
            video_sink = sink
            # VID-FLX1-NV12 / VID-FLX1-DMABUF: tier choice happens once per
            # pipeline. dmabuf = zero-copy direct chain (hardware decoder
            # exports dmabufs -> memory:DMABuf NV12 capsfilter -> sink);
            # nv12 = the system-memory direct chain; cpu = the capped chain
            # below, unchanged, and the fallback whenever a direct bin cannot
            # be built. force_tier is set by the runtime fallback rebuild
            # (caps negotiation failed at a higher tier); otherwise auto.
            tier = force_tier or _select_video_tier()
            if tier in ("nv12", "dmabuf"):
                direct_bin = _build_nv12_sink_bin(sink, dmabuf=(tier == "dmabuf"))
                if direct_bin is not None:
                    video_sink = direct_bin
                    io_nick = "dmabuf" if tier == "dmabuf" else "mmap"
                    io_val = _apply_decoder_io_mode(pipeline, io_nick)
                    print(
                        f"🎬[PERF] tier={tier} selected "
                        f"decoder={video_probe.NV12_TIER_DECODER} "
                        f"capture-io-mode={io_nick}="
                        + (str(io_val) if io_val is not None else "driver-default")
                    )
                else:
                    tier = "cpu"
            if tier == "cpu" and _MAX_VIDEO_WIDTH and _MAX_VIDEO_HEIGHT:
                try:
                    capfilter = Gst.ElementFactory.make("capsfilter", "mobile_res_cap")
                    fps_clause = (
                        f",framerate=(fraction)[0/1,{_MAX_VIDEO_FPS}/1]"
                        if _MAX_VIDEO_FPS
                        else ""
                    )
                    capfilter.set_property(
                        "caps",
                        Gst.Caps.from_string(
                            f"video/x-raw,format=RGBA,"
                            f"width=(int)[1,{_MAX_VIDEO_WIDTH}],"
                            f"height=(int)[1,{_MAX_VIDEO_HEIGHT}]{fps_clause}"
                        ),
                    )
                    conv = Gst.ElementFactory.make("videoconvert", "res_fmt_conv")
                    # n-threads: the stock single-thread converter is the
                    # measured bottleneck; slice-parallel conversion measured
                    # ~2x on the Librem 5's 4x A53 (pass 3).
                    if _MAX_CONVERT_THREADS:
                        try:
                            conv.set_property("n-threads", _MAX_CONVERT_THREADS)
                        except Exception:
                            pass  # older GStreamer without the property
                    sink_bin = Gst.Bin.new()
                    # videoscale AFTER videoconvert (pass 3, measured): NV12
                    # videoscale is pathological on this runtime (38 s per 10 s
                    # clip vs 10.4 s for convert-then-scale), so convert the
                    # decoder's NV12 to RGBA first (n-threads) and scale the
                    # RGBA frames down to the cap.
                    scale = Gst.ElementFactory.make("videoscale", "mobile_scale")
                    chain = [conv, scale, capfilter, sink]
                    # videorate FIRST: drop surplus frames before the CPU
                    # videoconvert (the measured bottleneck). drop-only so
                    # sub-cap sources are never frame-duplicated.
                    # VID-VIDEORATE-ABORT: URL-classed GIFs skip the cap at
                    # build time — GIF frame timing is delay-driven (the
                    # decoder negotiates framerate 0/1) and a 30fps cap is
                    # meaningless there; belt-and-braces on the caps-time
                    # guard installed below.
                    vr = None
                    if _MAX_VIDEO_FPS and not url.lower().endswith(".gif"):
                        vr = Gst.ElementFactory.make("videorate", "fps_cap")
                        vr.set_property("max-rate", _MAX_VIDEO_FPS)
                        vr.set_property("drop-only", True)
                        vr.set_property("skip-to-first", True)
                        chain.insert(0, vr)
                    for el in chain:
                        sink_bin.add(el)
                    for a, b in zip(chain, chain[1:]):
                        a.link(b)
                    ghost = Gst.GhostPad.new("sink", chain[0].get_static_pad("sink"))
                    sink_bin.add_pad(ghost)
                    if vr is not None:
                        # Non-GIF sources can still negotiate framerate 0/1
                        # (VID-VIDEORATE-ABORT): drop videorate at caps time.
                        _install_fps_cap_guard(sink_bin, vr, ghost, conv)
                    video_sink = sink_bin
                    _vlog(
                        f"🎬 [Video] video-sink capped "
                        f"≤{_MAX_VIDEO_WIDTH}x{_MAX_VIDEO_HEIGHT}"
                        f"{f' @{_MAX_VIDEO_FPS}fps' if _MAX_VIDEO_FPS else ''}"
                        f" +fmtconv"
                        f"{f' x{_MAX_CONVERT_THREADS}' if _MAX_CONVERT_THREADS else ''}"
                        f" +scale-after"
                    )
                except Exception:
                    video_sink = sink  # keep video working

            # VID-FLX1-DMABUF: remember the tier this pipeline was built at
            # (the PERF tier label stays measured from caps; this is only the
            # fallback-chain's starting point).
            pipeline._video_tier = tier
            pipeline.set_property("video-sink", video_sink)
            _vlog("🎬 [Video] gtk4paintablesink created and set as video-sink OK")
            return (pipeline, sink, tier)
        except Exception:
            if pipeline is not None:
                try:
                    pipeline.set_state(Gst.State.NULL)
                except Exception:
                    pass
            raise

    @staticmethod
    def _deliver(built, url, callback, original_url, autoplay, cache_key,
                 author_pk, blossom_tried):
        """Main-loop half: widget, bus wiring, PAUSED, cache insert and the
        delivery callback. `built` is None when the executor build failed."""
        if built is None:
            callback(None)
            return False
        video = None
        try:
            pipeline, sink, tier = built
            # The build args the bus handler needs for a tier-down rebuild
            # (VID-FLX1-DMABUF) or Blossom recovery (NIPW-P1).
            pipeline._tier_rebuild = (
                url, callback, original_url, autoplay, cache_key, author_pk,
                blossom_tried,
            )
            # Create a Gtk.Picture and bind the sink's paintable directly — no
            # manual frame loop, no per-frame texture churn. On the direct
            # tiers (nv12, dmabuf) prefer Gtk.GraphicsOffload (GTK 4.20+): it
            # hosts the paintable on a GL-native surface so NV12 frames never
            # round-trip through the widget tree's CPU path. Falls back to
            # Gtk.Picture everywhere else.
            picture = None
            if tier in ("nv12", "dmabuf"):
                offload_cls = getattr(Gtk, "GraphicsOffload", None)
                if offload_cls is not None:
                    try:
                        picture = offload_cls()
                        picture.set_can_shrink(True)
                    except Exception:
                        picture = None
            if picture is None:
                picture = Gtk.Picture()
                picture.set_can_shrink(True)
            picture._gnostr_video_widget = True
            paintable = sink.get_property("paintable")
            if paintable:
                picture.set_paintable(paintable)
            _vlog(
                f"🎬 [Video] {type(picture).__name__} bound to "
                "gtk4paintablesink paintable"
            )

            # Bus for error/EOS handling
            bus = pipeline.get_bus()
            bus.add_signal_watch()

            def on_bus_message(bus, msg, p=pipeline, media_url=url):
                # Gst.MessageType is a flags enum — use bitwise AND to check
                t = msg.type
                if t == Gst.MessageType.ERROR:
                    try:
                        err, debug = msg.parse_error()
                        _vlog(f"🎬 [Media Codec Error] {media_url}\n  -> {err.message}")
                        # VID-FLX1-DMABUF: a caps-negotiation failure on a
                        # direct tier means this runtime cannot feed that
                        # memory/format combo to the sink — rebuild one tier
                        # down (dmabuf -> nv12 -> cpu).
                        handled = False
                        if _is_negotiation_error(err) and getattr(
                            p, "_video_tier", "cpu"
                        ) in ("dmabuf", "nv12"):
                            handled = VideoPlayer._fallback_rebuild(p, media_url)
                        if not handled and VideoPlayer._blossom_eligible(
                            media_url, author_pk, blossom_tried
                        ):
                            # NIPW-P1: dead content-addressed link — try the
                            # author's Blossom servers (NIP-B7/BUD-03) off
                            # the main thread; on a verified hit the pipeline
                            # is rebuilt with the recovered URL.
                            VideoPlayer._submit(
                                VideoPlayer._blossom_recovery,
                                p, media_url, callback, original_url,
                                autoplay, cache_key, author_pk,
                            )
                    except Exception:
                        _vlog(f"🎬 [Media] Bus message: {t}")
                elif t == Gst.MessageType.EOS:
                    _vlog(f"🎬 [Media] EOS — looping {media_url[:50]}...")
                    p.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH, 0)
                elif t == Gst.MessageType.WARNING:
                    try:
                        err, debug = msg.parse_warning()
                        _vlog(f"🎬 [Media Warning] {media_url}\n  -> {err.message}")
                    except Exception:
                        _vlog(f"🎬 [Media] Bus message: {t}")
                elif t & _BUFFERING_MSG_BIT:
                    # VID-1: BUFFERING carries the fill percent toward the
                    # prefill target. Drive the spinner/percent overlay and the
                    # threshold-gated play from here (see _on_buffering).
                    try:
                        # Real PyGObject gst_message_parse_buffering() has ONE
                        # out-arg and returns a bare int (verified on 1.26.1);
                        # some bindings surface (int, time_left). Handle both.
                        _b = msg.parse_buffering()
                        _pct = int(_b[0] if isinstance(_b, (tuple, list)) else _b)
                    except Exception:
                        _pct = 100
                    _v = getattr(p, "_video", None)
                    if _v is not None:
                        VideoPlayer._on_buffering(_v, _pct, media_url)
                elif t & _ASYNC_DONE_MSG_BIT:
                    # Preroll complete. A gated player with no buffering
                    # pressure (local file / fast link never emitted BUFFERING
                    # below threshold) starts now; otherwise _on_buffering owns
                    # the start once the threshold is hit.
                    _vlog(f"🎬 [Media] ASYNC_DONE (preroll) {media_url[:40]}")
                    _v = getattr(p, "_video", None)
                    if _v is not None and getattr(_v, "_buffer_gate", False):
                        _p = getattr(_v, "_buffer_pct", -1)
                        if _p < 0 or _p >= _BUFFER_PLAY_PCT:
                            VideoPlayer._start_gated_play(_v, media_url)
                elif t & Gst.MessageType.STATE_CHANGED:
                    old, new, pending = msg.parse_state_changed()
                    if pending == Gst.State.VOID_PENDING:
                        _elapsed = ""
                        try:
                            _elapsed = (
                                f"{(time.monotonic() - p._t0) * 1000:.0f}ms"
                                if hasattr(p, "_t0")
                                else ""
                            )
                        except Exception:
                            _elapsed = ""
                        _vlog(
                            f"🎬 [Media] State changed: {old} → {new} "
                            f"{_elapsed} {media_url[:40]}"
                        )
                        # VID-PROBE: CPU measurement window = the pipeline's
                        # own PLAYING span. start/stop are idempotent; stop
                        # logs the 🎬[PERF] tier/cpu line. Filtered to the
                        # pipeline itself so child-element state chatter
                        # can't open or close windows spuriously.
                        try:
                            if msg.src == p:
                                if new == Gst.State.PLAYING:
                                    video_probe.start_sampler(p, media_url)
                                elif old == Gst.State.PLAYING:
                                    video_probe.stop_sampler(p, media_url)
                        except Exception:
                            pass
                        # Task 10: report decoder + negotiated video caps once per
                        # pipeline. Deferred ~600ms after the first PAUSED/PLAYING
                        # so caps have time to negotiate — with lazy-load autoplay
                        # the state-change races ahead of negotiation, so querying
                        # inline returned caps=None for most videos (measurement
                        # regression). The timeout keeps the measurement non-blocking.
                        if new in (Gst.State.PAUSED, Gst.State.PLAYING) and not getattr(
                            p, "_caps_reported", False
                        ):
                            p._caps_reported = True
                            GLib.timeout_add(
                                600,
                                lambda pp=p, u=media_url: (
                                    VideoPlayer._inspect_pipeline(pp, u) or False
                                ),
                            )
                        # VID-DECODE-UX: arm the "no video pad" grace window once,
                        # measured from the first real PLAYING. If no video pad has
                        # negotiated caps by the deadline, _overlay_after_grace
                        # replaces the black frame with a label (audio keeps
                        # playing). Scheduled here (not at build time) so the clock
                        # starts when playback actually begins — gated autoplay
                        # reaches PLAYING later via the buffer gate.
                        if new == Gst.State.PLAYING and not getattr(
                            p, "_overlay_check_scheduled", False
                        ):
                            p._overlay_check_scheduled = True
                            GLib.timeout_add(
                                _OVERLAY_GRACE_MS,
                                lambda pp=p, u=media_url: (
                                    VideoPlayer._overlay_after_grace(pp, u)
                                ),
                            )
                else:
                    # Only surface the real dropped-frame signal (QOS, (1<<24)).
                    # LATENCY (1<<19), SEGMENT_DONE, PROGRESS, CLOCK_UPDATE are benign
                    # pipeline noise that flooded the log (hundreds of lines) and
                    # masked the QOS signal. Use numeric bitmasks — enum names like
                    # QOS/LATENCY/CLOCK_UPDATE are inconsistently present across
                    # Flatpak GStreamer bindings, so getattr() can silently return 0.
                    _qos_bit = 1 << 24  # GST_MESSAGE_QOS
                    if t & _qos_bit:
                        # QOS is the real dropped-frame signal: gtk4paintablesink
                        # reports when it drops / late-processes frames. Aggregate
                        # per-pipeline so we can attribute stutter to a specific URL
                        # (correlate with measured caps at eviction). parse_qos is
                        # best-effort; never let it break the bus handler.
                        try:
                            _q = msg.parse_qos()
                            _prop = float(_q[5]) if len(_q) > 5 else 1.0
                            _drops = int(_q[7]) if len(_q) > 7 else 0
                        except Exception:
                            _prop, _drops = 1.0, 0
                        p._qos_events = getattr(p, "_qos_events", 0) + 1
                        p._qos_dropped = getattr(p, "_qos_dropped", 0) + _drops
                        p._qos_prop_min = min(getattr(p, "_qos_prop_min", 1.0), _prop)

            bus.connect("message", on_bus_message)
            _vlog("🎬 [Video] Bus watcher connected")

            # Start in paused state
            pipeline.set_state(Gst.State.PAUSED)
            _vlog("🎬 [Video] Pipeline set to PAUSED")

            video = picture
            video._pipeline = pipeline
            video._sink = sink
            video._is_playing = False
            video._is_muted = False
            video._original_url = original_url or url
            pipeline._t0 = time.monotonic()  # Task 10 perf: build-start timestamp
            pipeline._caps_reported = False  # inspect once at first preroll
            # VID-1: threshold-gated autoplay. Real videos (not GIFs) wait for
            # the buffer to reach _BUFFER_PLAY_PCT before PLAYING so playback
            # doesn't starve from frame 0; GIFs stay on the old preroll+loop UX.
            video._buffer_gate = bool(autoplay) and not url.lower().endswith(".gif")
            video._buffer_pct = -1  # -1 = no BUFFERING message seen yet
            video._buffer_hits = 0  # BUFFERING messages observed (perf line)
            video._auto_paused = False  # VID-1: PAUSED by drain, not by user
            pipeline._video = video  # bus handler drives the gate via this

            # Play at full volume; users control loudness at the system level.
            pipeline.set_property("volume", 1.0)

            _vlog("🎬 [Video] Player setup complete — waiting for play")

        except Exception as e:
            _vlog(f"🎬 [Video] Pipeline failed: {e}")
            video = None

        if video:
            with VideoPlayer._lock:
                VideoPlayer._cache[cache_key or url] = video
                VideoPlayer._cache.move_to_end(cache_key or url)
                # Tear down oldest players so decoders don't accumulate on mobile.
                # The evicted widget is scrolled out of view; it will re-create if revisited.
                # VID-S2: the loop body lives in _evict_overflow_locked (extracted
                # verbatim) so tier-2 harnesses can exercise the real eviction
                # path with real pipelines.
                VideoPlayer._evict_overflow_locked()

        callback(video)
        return False  # one-shot GLib.idle_add source

    @staticmethod
    def _evict_overflow_locked():
        """VID-S2: the LRU cache-overflow eviction loop, extracted verbatim
        from _deliver (same behavior, same VID-S1 pin semantics — staged
        players are skipped; if everything left is staged nothing is
        evicted). Extraction lets tier-2 harnesses drive the REAL eviction
        path with real pipelines. Caller MUST hold VideoPlayer._lock — this
        must not re-acquire the non-reentrant lock.
        """
        while len(VideoPlayer._cache) > VideoPlayer._CACHE_MAX:
            old_url = VideoPlayer._pick_eviction_victim()
            if old_url is None:
                break  # every remaining player is expanded — never evict
            old_video = VideoPlayer._cache.pop(old_url)
            _vlog(
                f"🎬[PERF] evicting player: {old_url[:60]} "
                f"(cache={len(VideoPlayer._cache)}/{VideoPlayer._CACHE_MAX})\n"
            )
            try:
                p = getattr(old_video, "_pipeline", None)
                if p:
                    # VID-PROBE: evicting mid-playback is a playback
                    # stop — close the CPU window before teardown so
                    # its 🎬[PERF] line still gets logged.
                    video_probe.stop_sampler(p, old_url)
                    # Task 10: per-pipeline QOS summary before teardown.
                    # qos_events = dropped-frame reports; qos_dropped = sum of
                    # buffers dropped-late; qos_prop_min = worst 1.0→0 quality
                    # ratio (1.0 = perfect, lower = worse stutter).
                    _ev = getattr(p, "_qos_events", 0)
                    _dp = getattr(p, "_qos_dropped", 0)
                    _pm = getattr(p, "_qos_prop_min", 1.0)
                    _caps = getattr(p, "_measured_caps", "n/a")
                    _vlog(
                        f"🎬[PERF-QOS] {old_url[:55]} events={_ev} "
                        f"dropped_late={_dp} worst_prop={_pm:.2f} "
                        f"caps={_caps[:40]}"
                    )
                    p.set_state(Gst.State.NULL)  # release decoder + buffers
                # Mark the widget dead so a later cache-hit/start rebuilds
                # fresh instead of toggling a NULL'd pipeline (blank video
                # after navigating away and back). The cache entry is popped
                # below, but the widget may still be in a feed.
                old_video._pipeline = None
                # VID-DECODE-UX: drop any unsupported-format overlay with
                # the torn-down pipeline so a rebuild starts clean.
                VideoPlayer._clear_overlay(old_video)
            except Exception:
                pass

    @staticmethod
    def drain_for_test(timeout=10.0):
        """Test hook: block until queued executor builds (and their inline
        delivery) have completed. Production never calls this — the
        build/deliver split is async by design (VID-FLX1-FREEZE)."""
        deadline = time.monotonic() + timeout
        while True:
            with VideoPlayer._pending_lock:
                futs = list(VideoPlayer._pending)
            if not futs:
                return
            for f in futs:
                f.result(timeout=max(0.1, deadline - time.monotonic()))

    @staticmethod
    def scan_viewport(scrolled):
        """VID-2: viewport-aware pause/resume sweep.

        For each live player, test whether its widget intersects the
        scrolledwindow's visible rect (translate_coordinates + widget height);
        pause playing players that left the view (remembering they were
        user-playing) and resume only the ones this sweep paused when they come
        back. An unmapped/offscreen widget returns None from
        translate_coordinates and counts as not visible.
        """
        if scrolled is None:
            return
        try:
            vp_h = scrolled.get_height()
        except Exception:
            return
        with VideoPlayer._lock:
            players = list(VideoPlayer._cache.values())
        for video in players:
            if getattr(video, "_pipeline", None) is None:
                continue  # dead widget (evicted pipeline)
            if getattr(video, "_staged", False):
                continue  # VID-S1: expanded in the VideoStage — never sweep
            try:
                pos = video.translate_coordinates(scrolled, 0, 0)
                if pos is None:
                    visible = False
                else:
                    y = pos[1]
                    h = video.get_height()
                    visible = (y < vp_h) and (y + h > 0)
            except Exception:
                continue  # widget state in flux — skip this sweep
            if visible:
                _resume_if_viewport_paused(video)
            else:
                _pause_for_viewport(video)

    @staticmethod
    def pause_all_playing():
        """VID-2: pause every playing player (feed page unmapped — navigating
        to another page/tab). Remembers user-playing state so the next
        viewport scan resumes them when the page maps back."""
        with VideoPlayer._lock:
            players = list(VideoPlayer._cache.values())
        for video in players:
            if getattr(video, "_staged", False):
                continue  # VID-S1: expanded in the VideoStage — never sweep
            _pause_for_viewport(video)

    # ------------------------------------------------------------- VID-S1
    # VideoStage (in-app expand overlay) pin helpers. The pin flag
    # (_staged) exempts the expanded player from the viewport sweep,
    # pause_all_playing, and LRU eviction; stage_exit clears it in a
    # finally so a raise inside exit can never leak the pin.

    @staticmethod
    def _cache_key_for(video):
        """Reverse lookup: the cache key whose value is this widget."""
        with VideoPlayer._lock:
            for key, cached in VideoPlayer._cache.items():
                if cached is video:
                    return key
        return None

    @staticmethod
    def _pick_eviction_victim():
        """First (LRU) cache key whose player is not staged in the
        VideoStage; None when every entry is pinned (VID-S1). The caller
        holds _lock — this must not re-acquire the non-reentrant lock."""
        for key, video in VideoPlayer._cache.items():
            if not getattr(video, "_staged", False):
                return key
        return None

    @staticmethod
    def stage_enter(window_ref, video_area):
        """Expand video_area's card into the window's VideoStage.

        Pins the player (_staged) and LRU-touches it so the expanded
        pipeline cannot be evicted or swept while the user watches it.
        Reparent only — the pipeline is never touched.

        VID-S2: attaches the window's idle-inhibit sync as the player's
        state callback (play/pause transitions route through it) and syncs
        once immediately — expanding an already-playing video must start
        holding the IDLE inhibit right away.
        """
        stage = getattr(window_ref, "video_stage", None)
        if stage is None or stage.is_staged():
            return False
        video_box = video_area.get_parent()
        if video_box is None:
            return False
        video = VideoPlayer._find_video(video_area)
        sync = getattr(window_ref, "_sync_video_idle_inhibit", None)
        if video is not None and getattr(video, "_pipeline", None) is not None:
            video._staged = True
            if sync is not None:
                video._video_state_cb = sync
            key = VideoPlayer._cache_key_for(video)
            if key is not None:
                with VideoPlayer._lock:
                    VideoPlayer._cache.move_to_end(key)
        entered = stage.enter(video_box)
        if sync is not None:
            try:
                sync()
            except Exception:
                pass
        return entered

    @staticmethod
    def stage_exit(window_ref):
        """Return the staged card to its card and unpin the player.

        VID-S2: the state callback is cleared in the same finally that
        clears _staged, and the window re-syncs its idle inhibit — exiting
        a staged-fullscreen video must release the inhibit and let the
        screen blank normally again. (VideoStage.exit un-fullscreens.)
        """
        stage = getattr(window_ref, "video_stage", None)
        if stage is None or not stage.is_staged():
            return False
        video = stage.staged_video()
        sync = getattr(window_ref, "_sync_video_idle_inhibit", None)
        try:
            return stage.exit()
        finally:
            if video is not None:
                video._staged = False
                if getattr(video, "_video_state_cb", None) is not None:
                    video._video_state_cb = None
            if sync is not None:
                try:
                    sync()
                except Exception:
                    pass

    @staticmethod
    def is_staged_container(video_area):
        """True if the video inside this card container is currently staged.

        VID-S3: the card's frame-tap handlers consult this before claiming
        the click sequence — while staged, taps belong to the stage chrome
        (single-tap reveal) and the stage's swipe-down gesture must be free
        to claim the sequence.
        """
        video = VideoPlayer._find_video(video_area)
        return bool(video is not None and getattr(video, "_staged", False))

    @staticmethod
    def stage_toggle_play(window_ref):
        """VID-S3: the stage chrome's play/pause button toggles the staged
        player through the exact toggle_play path the card's frame tap used
        (lazy-start semantics unchanged; chrome button + pin stay intact).
        """
        stage = getattr(window_ref, "video_stage", None)
        if stage is None:
            return False
        video = stage.staged_video()
        if video is None:
            return False
        video_area = video.get_parent()
        if video_area is None:
            return False
        VideoPlayer.toggle_play(video_area)
        return True

    @staticmethod
    def _inspect_pipeline(pipeline, url):
        """Task 10 perf diagnostic (measure-first). Reports the negotiated video
        caps (resolution / framerate) — the key measurement — then the decoder
        element(s). Caps are queried and printed first so the report survives even
        if the decoder walk fails; the walk is best-effort and never blocks."""
        caps_str = "none"
        try:
            sink = pipeline.get_property("video-sink")
            if sink:
                pad = None
                if hasattr(sink, "get_by_name"):
                    # video-sink may be the Task 10 capsfilter bin — descend to the
                    # real gtk4paintablesink (named "sink") for its delivered caps.
                    real = sink.get_by_name("sink")
                    pad = real.get_static_pad("sink") if real else None
                if pad is None:
                    pad = sink.get_static_pad("sink")
                caps = pad.get_current_caps() if pad else None
                caps_str = caps.to_string() if caps else "none"
        except Exception:
            caps_str = "query-error"

        # Stash for the eviction QOS summary — correlate measured resolution with
        # the stutter this pipeline accumulated.
        try:
            pipeline._measured_caps = caps_str
        except Exception:
            pass

        # VID-DECODE-UX: a real video pad has negotiated caps → remember it so the
        # grace-window overlay never fires for a stream that DID produce video and
        # only lost its pad later (mid-stream codec error). Sticky for the pipeline.
        if caps_str not in ("none", "query-error"):
            _v = getattr(pipeline, "_video", None)
            if _v is not None:
                try:
                    _v._video_pad_seen = True
                except Exception:
                    pass

        decoders = []
        try:

            def _walk(bin_, depth=0):
                for el in bin_.iterate_elements():
                    # Match on the FACTORY name, not the instance name: the
                    # GNOME 50 `va` plugin registers elements like vah264dec
                    # whose instance names contain none of the old keywords.
                    factory = el.get_factory()
                    name = (factory.get_name() if factory else el.get_name()).lower()
                    if any(
                        k in name
                        for k in (
                            "decoder",
                            "v4l2",
                            "vaapi",
                            "avdec",
                            "vah26",
                            "vavp",
                            "omx",
                            "mfx",
                            "d3d",
                            "nvdec",
                        )
                    ):
                        decoders.append(name)
                    if isinstance(el, Gst.Bin):
                        _walk(el, depth + 1)

            _walk(pipeline)
        except Exception:
            pass

        print(
            f"🎬[PERF] {url[:60]} decoders={decoders or ['auto']} "
            f"video_caps={caps_str}"
        )

        if caps_str in ("none", "query-error") and getattr(
            pipeline, "_video_tier", "cpu"
        ) in ("dmabuf", "nv12"):
            # Silent-stall safety net: a direct tier can fail caps
            # negotiation WITHOUT a bus error (FLX1 dmabuf tier, 2026-11-13:
            # pad stays caps=None while PLAYING, black rectangle, no error
            # message — the bus-driven fallback never fires). Re-check after
            # a preroll grace window; rebuild one tier down if still starved.
            def _recheck(p=pipeline, u=url):
                try:
                    if p.get_state(0)[1] != Gst.State.PLAYING:
                        return False  # paused (viewport gate) — not a stall
                    sink = p.get_property("video-sink")
                    real = (
                        sink.get_by_name("sink")
                        if sink is not None and hasattr(sink, "get_by_name")
                        else sink
                    )
                    pad = real.get_static_pad("sink") if real else None
                    if pad is not None and pad.get_current_caps() is None:
                        print(
                            "🎬[PERF] silent stall — PLAYING with no video "
                            "caps; treating as negotiation failure"
                        )
                        VideoPlayer._fallback_rebuild(p, u)
                except Exception:
                    pass
                return False

            GLib.timeout_add(3000, _recheck)

    @staticmethod
    def _find_video(video_container):
        """Find the video widget (Gtk.Picture, or the nv12 tier's
        Gtk.GraphicsOffload — tagged at build time) in the container."""
        for child in video_container:
            if getattr(child, "_gnostr_video_widget", False):
                return child
            if isinstance(child, Gtk.Picture):
                return child
        return None

    # ------------------------------------------------------- VID-DECODE-UX
    # A playbin3 that reaches PLAYING with audio but no decodable video (no
    # video decoder for the codec, or dead/404 media that yields an audio-only
    # stream) left the user staring at a black box with sound. Detect the
    # missing video pad and replace the black paintable area with a plain,
    # translatable label — audio is left running for users who want it.

    @staticmethod
    def _video_stream_present(pipeline):
        """True only when the video branch is delivering negotiated caps.

        Walks playbin3's video-sink the same way _inspect_pipeline does (descend
        to the real gtk4paintablesink named 'sink', read its sink pad's current
        caps). An unlinked pad — which is exactly what decodebin3 leaves when no
        video decoder matched, or what an audio-only 404 stream produces — has no
        current caps, so this returns False. A working video reports real caps,
        matching the proven `video_caps=<resolution>` vs `video_caps=none` split
        in the [PERF] logs."""
        try:
            sink = pipeline.get_property("video-sink")
            if not sink:
                return False
            real = sink.get_by_name("sink") if hasattr(sink, "get_by_name") else None
            pad = real.get_static_pad("sink") if real else sink.get_static_pad("sink")
            if pad is None:
                return False
            return pad.get_current_caps() is not None
        except Exception:
            return False

    @staticmethod
    def _overlay_after_grace(pipeline, media_url=""):
        """Grace-window deadline callback (returns False → single-shot).

        If a video pad has appeared (or appears now), do nothing. Otherwise the
        stream produced no video → show the unsupported-format label."""
        try:
            video = getattr(pipeline, "_video", None)
            if video is None or getattr(video, "_pipeline", None) is None:
                return False  # widget gone / evicted — nothing to overlay on
            if getattr(video, "_video_pad_seen", False):
                return False  # a real pad showed up earlier (600ms inspect)
            if VideoPlayer._video_stream_present(pipeline):
                video._video_pad_seen = True
                return False
            VideoPlayer._show_unsupported_overlay(video)
            _vlog(
                f"🎬[PERF] no video pad within {_OVERLAY_GRACE_MS}ms → "
                f"unsupported overlay {media_url[:55]}"
            )
        except Exception:
            pass
        return False

    @staticmethod
    def _show_unsupported_overlay(video):
        """Hide the black paintable area and center a translatable label over
        it. Idempotent — never stacks a second label."""
        if getattr(video, "_overlay_shown", False):
            return
        container = video.get_parent()
        if container is None:
            return
        try:
            label = Gtk.Label(label=_("This video can't be played on this device"))
            label.add_css_class("video-unsupported")
            label.set_halign(Gtk.Align.CENTER)
            label.set_valign(Gtk.Align.CENTER)
            label.set_wrap(True)  # narrow phone screens (360px) must not clip
            label.set_max_width_chars(24)
            label.set_vexpand(True)
            video.set_visible(False)  # drop the black frame out of the layout
            container.append(label)
            video._overlay_shown = True
            video._overlay_label = label
            video._overlay_container = container
        except Exception:
            pass

    @staticmethod
    def _clear_overlay(video):
        """Remove the unsupported-format label and make the video widget visible
        again — teardown / rebuild path so a stale overlay never lingers."""
        label = getattr(video, "_overlay_label", None)
        if label is not None:
            parent = label.get_parent()
            if parent is not None:
                parent.remove(label)
        try:
            video.set_visible(True)
        except Exception:
            pass
        video._overlay_shown = False
        video._overlay_label = None
        video._overlay_container = None

    # ------------------------------------------------------------------ VID-1
    # Buffering UX: spinner+percent while the prefill queue fills, play only
    # once _BUFFER_PLAY_PCT is reached, and pause-and-resume (instead of
    # stuttering black frames) when a mid-playback stream drains.

    @staticmethod
    def _on_buffering(video, pct, media_url=""):
        """Handle a GST BUFFERING message: percent is fill toward the target."""
        try:
            pct = int(pct)
        except Exception:
            pct = 100
        video._buffer_pct = pct
        video._buffer_hits = getattr(video, "_buffer_hits", 0) + 1
        pipeline = getattr(video, "_pipeline", None)
        if pipeline is None:
            return
        if pct >= _BUFFER_PLAY_PCT:
            if getattr(video, "_buffer_gate", False):
                VideoPlayer._start_gated_play(video, media_url)
            elif getattr(video, "_auto_paused", False):
                # Drain recovered: resume smoothly where it stalled.
                video._auto_paused = False
                video._is_playing = True
                pipeline.set_state(Gst.State.PLAYING)
                VideoPlayer._set_buffering_ui(video, False)
                _vlog(f"🎬[PERF-BUF] resume pct={pct} {media_url[:50]}")
                _video_state_changed(video)
            else:
                VideoPlayer._set_buffering_ui(video, False)
        else:
            # pct == -1 means "unknown" — never treat it as a drain.
            if (
                pct >= 0
                and video._is_playing
                and not getattr(video, "_buffer_gate", False)
            ):
                # Mid-playback drain: park in PAUSED (sink keeps last frame)
                # instead of starving → black-frame stutter.
                video._auto_paused = True
                video._is_playing = False
                pipeline.set_state(Gst.State.PAUSED)
                _vlog(f"🎬[PERF-BUF] drain pause pct={pct} {media_url[:50]}")
                _video_state_changed(video)
            VideoPlayer._set_buffering_ui(video, True, pct if pct >= 0 else None)

    @staticmethod
    def _start_gated_play(video, media_url=""):
        """Release the VID-1 gate: start PLAYING and log time-to-first-frame."""
        pipeline = getattr(video, "_pipeline", None)
        if pipeline is None:
            return
        video._buffer_gate = False
        video._auto_paused = False
        video._is_playing = True
        pipeline.set_state(Gst.State.PLAYING)
        VideoPlayer._clear_buffering_ui(video)
        _video_state_changed(video)
        try:
            _ttf = (time.monotonic() - pipeline._t0) * 1000
            _vlog(
                f"🎬[PERF-TTF] {media_url[:55]} ttf={_ttf:.0f}ms "
                f"buffer_hits={getattr(video, '_buffer_hits', 0)} "
                f"pct={getattr(video, '_buffer_pct', -1)}"
            )
        except Exception:
            pass

    @staticmethod
    def _attach_buffer_label(container, video, spinner=None):
        """Initial buffering: percent label beside the pre-existing spinner."""
        try:
            label = Gtk.Label(label="Buffering 0%")
            label.add_css_class("dim-label")
            label.set_halign(Gtk.Align.CENTER)
            label.set_valign(Gtk.Align.CENTER)
            label.set_vexpand(True)
            container.append(label)
            video._buffer_label = label
            video._buffer_container = container
            video._buffer_spinner = spinner
        except Exception:
            pass

    @staticmethod
    def _set_buffering_ui(video, active, pct=None):
        """Show/hide the buffering row over a playing video (drain UX)."""
        container = getattr(video, "_buffer_container", None) or video.get_parent()
        if container is None:
            return
        if active:
            # During the initial gate the spinner+percent label already exists
            # (attached by on_ready) — update it instead of stacking a row.
            _lbl = getattr(video, "_buffer_label", None)
            if _lbl is not None and getattr(video, "_buffer_gate", False):
                try:
                    if pct is not None:
                        _lbl.set_text(f"Buffering {pct}%")
                except Exception:
                    pass
                return
            row = getattr(video, "_buffer_row", None)
            if row is None:
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                row.set_halign(Gtk.Align.CENTER)
                sp = Gtk.Spinner()
                sp.start()
                label = Gtk.Label(label="Buffering…")
                label.add_css_class("dim-label")
                row.append(sp)
                row.append(label)
                video._buffer_row = row
                video._buffer_row_label = label
                try:
                    container.insert(0, row)  # above the video frame
                except Exception:
                    container.append(row)
            if pct is not None:
                try:
                    video._buffer_row_label.set_text(f"Buffering {pct}%")
                except Exception:
                    pass
        else:
            VideoPlayer._clear_buffering_ui(video)

    @staticmethod
    def _clear_buffering_ui(video):
        """Remove every buffering affordance (initial spinner+label, drain row)."""
        try:
            spinner = getattr(video, "_buffer_spinner", None)
            cont = getattr(video, "_buffer_container", None)
            if (
                spinner is not None
                and cont is not None
                and spinner.get_parent() == cont
            ):
                cont.remove(spinner)
            label = getattr(video, "_buffer_label", None)
            if label is not None and cont is not None and label.get_parent() == cont:
                cont.remove(label)
            row = getattr(video, "_buffer_row", None)
            parent = row.get_parent() if row is not None else None
            if row is not None and parent is not None:
                parent.remove(row)
        except Exception:
            pass

    @staticmethod
    def toggle_play(video_container):
        video = VideoPlayer._find_video(video_container)
        if not video or getattr(video, "_pipeline", None) is None:
            _vlog("🎬 [Video] toggle_play: no live pipeline found")
            return
        pipeline = video._pipeline
        # VID-1: a deliberate tap during the prefill gate means "play now" —
        # drop the gate and its spinner instead of waiting for the threshold.
        if getattr(video, "_buffer_gate", False):
            video._buffer_gate = False
            VideoPlayer._clear_buffering_ui(video)
        video._is_playing = not video._is_playing
        _vlog(f"🎬 [Video] toggle_play: {'PLAYING' if video._is_playing else 'PAUSED'}")
        if video._is_playing:
            ret = pipeline.set_state(Gst.State.PLAYING)
            _vlog(f"🎬 [Video] set_state(PLAYING) returned: {ret}")
        else:
            ret = pipeline.set_state(Gst.State.PAUSED)
            _vlog(f"🎬 [Video] set_state(PAUSED) returned: {ret}")
        _video_state_changed(video)  # VID-S2: staged toggle re-syncs inhibit

    @staticmethod
    def toggle_mute(video_container, mute_button):
        video = VideoPlayer._find_video(video_container)
        if not video or not hasattr(video, "_pipeline"):
            _vlog("🎬 [Video] toggle_mute: no video or pipeline found")
            return
        pipeline = video._pipeline
        video._is_muted = not video._is_muted
        _vlog(f"🎬 [Video] toggle_mute: {'MUTED' if video._is_muted else 'UNMUTED'}")
        pipeline.set_property("volume", 0.0 if video._is_muted else 1.0)
        mute_button.set_icon_name(
            "audio-volume-muted-symbolic"
            if video._is_muted
            else "audio-volume-high-symbolic"
        )

    @staticmethod
    def seek_to(video_container, percent):
        video = VideoPlayer._find_video(video_container)
        if not video or not hasattr(video, "_pipeline"):
            return
        pipe = video._pipeline
        dur = (
            video._duration_ns
            if hasattr(video, "_duration_ns") and video._duration_ns > 0
            else 0
        )
        if dur > 0:
            ns = int(dur * percent / 100.0)
            pipe.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH, ns)

    @staticmethod
    def _start_position_timer(video_container, video):
        """Start a GLib timeout to update position/seek bar every 500ms.

        VID-S3: the row reference is saved on the video (``_position_row``)
        and re-located lazily — the stage parks the row into its bottom
        chrome while staged (and restores it on exit), so a child-index
        scan of the card would miss it mid-stage. The timer follows the
        widget, wherever it currently lives.
        """

        def _locate_row():
            # The position row is video_box's child[1] (child[0] is
            # video_area) in the card; GIFs have no row at all.
            video_box = video_container.get_parent()
            if not video_box:
                return None
            children = list(video_box)
            if len(children) < 3:
                return None
            pos_row = children[1]
            if not isinstance(pos_row, Gtk.Box):
                return None
            if not any(isinstance(c, Gtk.Scale) for c in pos_row):
                return None  # GIF expand-only row: not a seek row
            return pos_row

        # VID-S3: keep a row the stage already parked (enter can run before
        # this timer starts); only locate lazily when nothing is saved yet.
        if getattr(video, "_position_row", None) is None:
            video._position_row = _locate_row()

        def update():
            pipe = video._pipeline
            if not pipe:
                # Pipeline was torn down by LRU eviction
                # (_evict_overflow_locked sets _pipeline=None). Returning
                # True here kept the 500 ms source firing forever against a
                # dead widget (phone battery drain). A revisit drops the
                # dead cache entry in _fetch_player and builds a FRESH
                # widget whose on_ready starts its own timer, so this one
                # must stop: False removes the GLib source.
                return False
            # Find position scale and label (VID-S3: follow the saved row
            # so a staged, parked row keeps ticking).
            pos_row = getattr(video, "_position_row", None)
            if pos_row is None:
                pos_row = _locate_row()
                video._position_row = pos_row
            position_scale = None
            position_label = None
            if pos_row is not None:
                for c in pos_row:
                    if isinstance(c, Gtk.Scale):
                        position_scale = c
                    elif isinstance(c, Gtk.Label):
                        position_label = c
            if not position_scale:
                return True

            state = pipe.get_state(0)
            if state[1] != Gst.State.PLAYING:
                return True

            # Query duration
            dur_result = pipe.query_duration(Gst.Format.TIME)
            if dur_result[0]:
                dur_ns = dur_result[1]
                video._duration_ns = dur_ns
            else:
                dur_ns = video._duration_ns if hasattr(video, "_duration_ns") else 0

            # Query position
            pos_result = pipe.query_position(Gst.Format.TIME)
            if pos_result[0]:
                pos_ns = pos_result[1]
                if dur_ns > 0:
                    pct = pos_ns * 100.0 / dur_ns
                    # Quiet update: suppress the value-changed seek handler
                    # (see _seek_on_drag) and skip no-op writes so the tick
                    # stays damage-free.
                    if abs(position_scale.get_value() - pct) >= 0.01:
                        position_scale._quiet = True
                        position_scale.set_value(pct)
                        position_scale._quiet = False
                    position_scale.set_sensitive(True)
                    # Update label
                    pos_sec = pos_ns // 1000000000
                    dur_sec = dur_ns // 1000000000
                    pos_min, pos_s = divmod(pos_sec, 60)
                    dur_min, dur_s = divmod(dur_sec, 60)
                    if position_label:
                        txt = f"{pos_min}:{pos_s:02d} / {dur_min}:{dur_s:02d}"
                        # gtk_label_set_text queues resize+redraw even for
                        # identical text — only write on actual change so the
                        # 500 ms tick is damage-free within the same second.
                        if position_label.get_text() != txt:
                            position_label.set_text(txt)
            return True

        GLib.timeout_add(500, update)
