"""VID-VIDEORATE-ABORT tier-1 pins: framerate-less sources must never flow
through the fps-cap videorate.

videorate in drop-only mode g_aborts the whole process
(gst_video_rate_push_buffer: GST_BUFFER_DURATION (outbuf) != 0) when a
zero-duration buffer arrives under a 0/1 (unknown) framerate — GIF frames
with delay 0 produce exactly that. The abort is not a catchable GStreamer
error, so the app must never let such a source reach videorate:
  1. build time: URL-classed GIFs skip the fps-cap element entirely;
  2. caps time: _install_fps_cap_guard drops videorate when the negotiated
     caps are framerate-less (covers non-.gif URLs that still negotiate 0/1).

The real abort can only be proven in a subprocess (tests/
test_videorate_framerateless_gtk_real.py); this file pins the decision
logic and the builder wiring under the mocked gi harness.
"""

from pathlib import Path

from gnostr.renderer import _caps_framerateless, _install_fps_cap_guard

SRC = Path(__file__).resolve().parent.parent / "src" / "gnostr" / "renderer.py"


# ---------------------------------------------------------------------------
# fake caps objects (conftest mocks gi, so no real Gst.Caps here)
# ---------------------------------------------------------------------------


class _Struct:
    """Mimics Gst.Structure framerate access."""

    def __init__(self, framerate=None):
        # framerate: None = field absent; (num, den) = fixed fraction
        self._fr = framerate

    def has_field(self, name):
        return name == "framerate" and self._fr is not None

    def get_fraction(self, name):
        if self._fr is None or name != "framerate":
            return (False, 0, 1)
        if not isinstance(self._fr, tuple):
            return (False, 0, 1)  # e.g. a framerate RANGE: unparseable
        return (True, self._fr[0], self._fr[1])


class _Caps:
    def __init__(self, structs, any_=False, empty=False):
        self._s = structs
        self._any = any_
        self._empty = empty

    def get_size(self):
        return len(self._s)

    def get_structure(self, i):
        return self._s[i]

    def is_any(self):
        return self._any

    def is_empty(self):
        return self._empty


def test_framerateless_none_caps_is_false():
    assert _caps_framerateless(None) is False


def test_framerateless_any_and_empty_are_false():
    assert _caps_framerateless(_Caps([], any_=True)) is False
    assert _caps_framerateless(_Caps([], empty=True)) is False


def test_framerateless_missing_field_is_true():
    assert _caps_framerateless(_Caps([_Struct(None)])) is True


def test_framerateless_zero_fraction_is_true():
    assert _caps_framerateless(_Caps([_Struct((0, 1))])) is True


def test_framerateless_known_fraction_is_false():
    assert _caps_framerateless(_Caps([_Struct((30, 1))])) is False
    assert _caps_framerateless(_Caps([_Struct((25, 2))])) is False


def test_framerateless_unparseable_fraction_is_true():
    # a framerate RANGE (or any non-fixed value) makes get_fraction fail;
    # treat it as framerate-less — videorate cannot plan against it either.
    assert _caps_framerateless(_Caps([_Struct("range")])) is True


def test_framerateless_any_structure_zero_is_true():
    caps = _Caps([_Struct((30, 1)), _Struct((0, 1))])
    assert _caps_framerateless(caps) is True


# ---------------------------------------------------------------------------
# guard behaviour with fake pads/elements
# ---------------------------------------------------------------------------


class _Pad:
    def __init__(self, caps=None):
        self.signals = []
        self.unlinked = []
        self._caps = caps

    def connect(self, signal, handler):
        self.signals.append((signal, handler))

    def get_current_caps(self):
        return self._caps

    def unlink(self, other):
        self.unlinked.append(other)


class _Element:
    def __init__(self, parent="bin"):
        self.pads = {"sink": _Pad(), "src": _Pad()}
        self._parent = parent

    def get_static_pad(self, name):
        return self.pads[name]

    def get_parent(self):
        return self._parent


class _Bin:
    def __init__(self):
        self.removed = []

    def remove(self, el):
        self.removed.append(el)


class _Ghost:
    def __init__(self):
        self.targets = []

    def set_target(self, pad):
        self.targets.append(pad)


def _install(caps):
    vr, nxt, ghost, sink_bin = _Element(), _Element(), _Ghost(), _Bin()
    _install_fps_cap_guard(sink_bin, vr, ghost, nxt)
    vr.pads["sink"]._caps = caps
    handlers = vr.pads["sink"].signals
    return vr, nxt, ghost, sink_bin, handlers


def test_guard_connects_notify_caps():
    _, _, _, _, handlers = _install(_Caps([_Struct((0, 1))]))
    assert handlers == [("notify::caps", handlers[0][1])]


def test_guard_bypasses_on_framerateless_caps():
    vr, nxt, ghost, sink_bin, handlers = _install(_Caps([_Struct((0, 1))]))
    handlers[0][1](vr.pads["sink"], None)
    assert vr.pads["src"].unlinked == [nxt.pads["sink"]]
    assert ghost.targets == [nxt.pads["sink"]]
    assert sink_bin.removed == [vr]


def test_guard_noop_on_known_framerate():
    vr, nxt, ghost, sink_bin, handlers = _install(_Caps([_Struct((30, 1))]))
    handlers[0][1](vr.pads["sink"], None)
    assert vr.pads["src"].unlinked == []
    assert ghost.targets == []
    assert sink_bin.removed == []


def test_guard_idempotent_after_bypass():
    vr, nxt, ghost, sink_bin, handlers = _install(_Caps([_Struct((0, 1))]))
    handlers[0][1](vr.pads["sink"], None)
    vr._parent = None  # videorate no longer in a bin
    handlers[0][1](vr.pads["sink"], None)
    assert sink_bin.removed == [vr]  # removed exactly once


# ---------------------------------------------------------------------------
# builder wiring source pins (the capped chain is built inline inside
# VideoPlayer._build_pipeline; mirror the house source-scan pin style)
# ---------------------------------------------------------------------------


def test_builder_skips_videorate_for_gif_urls():
    src = SRC.read_text()
    assert 'if _MAX_VIDEO_FPS and not url.lower().endswith(".gif"):' in src, (
        "capped-chain builder must not insert videorate for URL-classed GIFs "
        "(VID-VIDEORATE-ABORT: gifdec negotiates framerate 0/1 and videorate "
        "g_aborts on zero-duration frames)"
    )


def test_builder_installs_caps_time_guard():
    src = SRC.read_text()
    assert "_install_fps_cap_guard(sink_bin, vr, ghost, conv)" in src, (
        "non-GIF capped chains must install the framerate-less caps guard "
        "(belt-and-braces for sources that negotiate 0/1 without a .gif URL)"
    )
