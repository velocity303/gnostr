"""VID-DECODE-UX: the unsupported-format overlay when no video pad exists.

Blade17 logged several posts with `video_caps=none` from the decoder-selected
handler: decodebin3 found no video decoder (or the media was a dead 404 that
yields an audio-only stream), audio kept playing, and the user saw a BLACK BOX
with sound. This test pins the two ends of the fix:

  * a pipeline that produces AUDIO ONLY (video sink has no negotiated caps) ->
    the black paintable area is hidden and a translatable label is parented in
    its place;
  * a pipeline that produces VIDEO (real caps on the sink pad) -> no overlay,
    the working path is never regressed.

No real GStreamer media is loaded — we drive the pure detection seam
(_overlay_after_grace / _video_stream_present / _show_unsupported_overlay /
_clear_overlay) with a fake pipeline + fake widgets, mirroring the mock-gi
pattern in test_video_buffering.py. Gtk/Gst are the conftest Mock stand-ins.
"""

import sys
from unittest.mock import MagicMock

import gnostr.renderer  # noqa: E402  (import order matters, see below)
from gnostr.renderer import VideoPlayer  # noqa: E402


def _mock_gtk():
    """The conftest Mock Gtk module (renderer's `Gtk` name points at it)."""
    return sys.modules["gi.repository.Gtk"]


def _make_pipeline(*, with_video):
    """A fake playbin3 whose video-sink pad does (or does not) carry caps.

    The pad-walk mirrors _inspect_pipeline / _video_stream_present:
    get_property('video-sink') -> sink bin -> get_by_name('sink') -> real
    gtk4paintablesink -> get_static_pad('sink') -> get_current_caps().
    An audio-only / no-decoder stream leaves that pad with NO current caps.
    """
    pad = MagicMock(name="sink-pad")
    pad.get_current_caps.return_value = MagicMock(name="caps") if with_video else None

    real_sink = MagicMock(name="paintablesink")
    real_sink.get_static_pad.return_value = pad

    sink_bin = MagicMock(name="video-sink-bin")
    sink_bin.get_by_name.return_value = real_sink

    pipeline = MagicMock(name="playbin3")
    pipeline.get_property.return_value = sink_bin
    return pipeline


def _make_video(pipeline):
    """A fake Gtk.Picture bound to `pipeline`, in a container (its parent).

    Every guard flag _overlay_after_grace / _show_unsupported_overlay reads via
    getattr is preset EXPLICITLY — a bare MagicMock auto-creates attributes and
    bool(MagicMock()) is truthy, which would make `_overlay_shown`/`_video_pad_seen`
    look already-set and short-circuit the very behaviour we are testing.
    """
    container = MagicMock(name="video-area")
    video = MagicMock(name="video-widget")
    video.get_parent.return_value = container
    video._pipeline = pipeline  # non-None: the widget is live
    video._video_pad_seen = False  # no video pad observed yet
    video._overlay_shown = False  # no overlay shown yet
    video._overlay_label = None
    pipeline._video = video
    return video, container


def _install_fake_label(monkeypatch, captured):
    """Replace mock Gtk.Label so a show call produces the tracked `captured`."""

    def _fake_label(**kwargs):
        captured["kwargs"] = kwargs
        return captured["label"]

    monkeypatch.setattr(_mock_gtk(), "Label", _fake_label)


def test_audio_only_stream_parents_the_overlay_label(monkeypatch):
    """Audio pad only (video sink has no caps) -> overlay label parented, black
    frame hidden, audio left untouched."""
    pipeline = _make_pipeline(with_video=False)
    video, container = _make_video(pipeline)

    label = MagicMock(name="overlay-label")
    captured = {"label": label}
    _install_fake_label(monkeypatch, captured)

    # Returns False (single-shot): the grace timeout must not repeat.
    assert (
        VideoPlayer._overlay_after_grace(pipeline, "https://dead.example/v.mp4")
        is False
    )

    # The label was parented into the video container (not the picture itself).
    assert container.append.called, "overlay label was never parented"
    assert container.append.call_args[0][0] is label, "appended widget is not the label"
    # It carries the brand CSS class and is centred + wrapped for phones.
    label.add_css_class.assert_called_once_with("video-unsupported")
    label.set_halign.assert_called_once()
    label.set_wrap.assert_called_once_with(True)
    # The translatable string is passed through `_()` unchanged (identity here).
    assert captured["kwargs"] == {"label": "This video can't be played on this device"}
    # The black paintable area is dropped out of the layout.
    video.set_visible.assert_called_once_with(False)


def test_both_pads_produce_no_overlay(monkeypatch):
    """A real video pad with negotiated caps -> NO overlay; working path intact."""
    pipeline = _make_pipeline(with_video=True)
    video, container = _make_video(pipeline)

    label = MagicMock(name="overlay-label")
    _install_fake_label(monkeypatch, {"label": label})

    assert (
        VideoPlayer._overlay_after_grace(pipeline, "https://ok.example/v.mp4") is False
    )

    # No label built, nothing appended, video stays visible.
    assert not container.append.called, "overlay shown for a working video"
    video.set_visible.assert_not_called()
    # The sticky marker now records that video was present.
    assert video._video_pad_seen is True


def test_sticky_seen_never_regresses_working_path(monkeypatch):
    """Caps gone at the deadline but a pad appeared earlier (600ms inspect) ->
    no overlay. This is the never-regress guarantee for a stream that DID show
    video and only lost it mid-stream."""
    pipeline = _make_pipeline(with_video=False)
    video, container = _make_video(pipeline)
    video._video_pad_seen = True  # _inspect_pipeline marked it when caps landed

    label = MagicMock(name="overlay-label")
    _install_fake_label(monkeypatch, {"label": label})

    assert (
        VideoPlayer._overlay_after_grace(pipeline, "https://flaky.example/v.mp4")
        is False
    )
    assert not container.append.called, "overlay fired despite an earlier video pad"
    video.set_visible.assert_not_called()


def test_evicted_widget_is_not_overlaid():
    """If the widget was torn down (pipeline evicted, _pipeline None) between
    PLAYING and the deadline, the grace check is a safe no-op."""
    pipeline = _make_pipeline(with_video=False)
    video, container = _make_video(pipeline)
    video._pipeline = None  # cache-eviction already NULL'd it

    assert (
        VideoPlayer._overlay_after_grace(pipeline, "https://gone.example/v.mp4")
        is False
    )
    assert not container.append.called


def test_clear_overlay_removes_the_label_and_shows_video_again(monkeypatch):
    """Teardown path: after an overlay is shown, clearing removes the label from
    its parent, makes the picture visible again, and resets the flags so a
    rebuild never leaves a stale overlay."""
    pipeline = _make_pipeline(with_video=False)
    video, container = _make_video(pipeline)

    label = MagicMock(name="overlay-label")
    label.get_parent.return_value = container
    _install_fake_label(monkeypatch, {"label": label})

    VideoPlayer._overlay_after_grace(pipeline, "https://dead.example/v.mp4")
    assert container.append.called

    # Simulate the real parenting so clear can find + remove it.
    video._overlay_label = label
    video._overlay_shown = True

    VideoPlayer._clear_overlay(video)

    container.remove.assert_called_once_with(label)
    video.set_visible.assert_called_with(True)
    assert video._overlay_shown is False
    assert video._overlay_label is None
