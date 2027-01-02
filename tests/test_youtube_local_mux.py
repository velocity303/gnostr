"""
YouTube playback via local mux (Oct 2026 regression).

YouTube retired combined A/V progressive streams: `best[ext=mp4]` resolves a
URL that 403s at fetch time, and the remaining HLS muxed variants die in
tsdemux on the Flatpak GStreamer build. The fix: at play time, yt-dlp muxes
the DASH pair to a local file off the main thread, then playbin3 plays the
file:// URI. These tests pin the dispatch logic (no main-thread yt-dlp run,
file:// handoff, failure path) without touching the network.
"""

import os
from unittest.mock import MagicMock, Mock, patch

import pytest


@pytest.fixture(scope="function", autouse=True)
def _reset_video_player_state():
    import sys

    import gnostr.renderer as r
    import gnostr.video_policy as vp

    r.VideoPlayer._cache.clear()
    r.VideoPlayer._error_reporter = None  # VID-CODEC toast path
    vp.reset()
    yield
    r.VideoPlayer._cache.clear()
    r.VideoPlayer._error_reporter = None
    vp.reset()


def test_is_youtube():
    from gnostr.renderer import _is_youtube

    assert _is_youtube("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert _is_youtube("https://youtu.be/dQw4w9WgXcQ")
    assert _is_youtube("https://www.youtube.com/shorts/dQw4w9WgXcQ")
    assert _is_youtube("https://www.youtube.com/live/dQw4w9WgXcQ")
    assert _is_youtube("https://www.youtube.com/embed/dQw4w9WgXcQ")
    assert not _is_youtube("https://vimeo.com/12345")
    assert not _is_youtube("https://example.com/clip.mp4")
    # Regression (2026-12-29): channel/playlist/search pages are NOT videos —
    # yt-dlp would crawl them as multi-video playlists.
    assert not _is_youtube("https://www.youtube.com/@24h.hotnews-1")
    assert not _is_youtube("https://www.youtube.com/playlist?list=PL123")
    assert not _is_youtube("https://www.youtube.com/results?search_query=x")
    assert not _is_youtube("`https://www.youtube.com/@chan`")


def test_youtube_download_returns_newest_file_uri(tmp_path):
    import gnostr.renderer as r

    old = tmp_path / "old.mp4"
    old.write_bytes(b"x")
    os.utime(old, (0, 0))
    new = tmp_path / "new.webm"
    new.write_bytes(b"yy")
    (tmp_path / "partial.part").write_bytes(b"z")

    with (
        patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)),
        patch.object(r.subprocess, "run") as run,
    ):
        uri, reason = r._youtube_download("https://youtu.be/x")
    assert uri is not None
    assert reason is None
    assert uri.startswith("file://")
    assert uri.endswith("new.webm")
    assert run.call_args.args[0][:2] == ["yt-dlp", "--no-warnings"]
    assert "timeout" in run.call_args.kwargs


def test_youtube_download_swallows_failures(tmp_path):
    """VID-CODEC: failures still return no URI, but now carry a reason."""
    import gnostr.renderer as r

    with (
        patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)),
        patch.object(
            r.subprocess, "run", side_effect=OSError("yt-dlp not found")
        ),
    ):
        uri, reason = r._youtube_download("https://youtu.be/x")
    assert uri is None
    assert reason == "yt-dlp not found"


def test_youtube_download_reason_from_stderr_last_line(tmp_path):
    """VID-CODEC: CalledProcessError reason = last non-empty stderr line."""
    import subprocess

    import gnostr.renderer as r

    err = subprocess.CalledProcessError(
        1, ["yt-dlp"], stderr="WARNING: first\nERROR: unable to download video\n"
    )
    with (
        patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)),
        patch.object(r.subprocess, "run", side_effect=err),
    ):
        uri, reason = r._youtube_download("https://youtu.be/x")
    assert uri is None
    assert reason == "ERROR: unable to download video"


def test_youtube_download_reason_timeout(tmp_path):
    """VID-CODEC: the 300 s subprocess timeout gets an explicit reason."""
    import subprocess

    import gnostr.renderer as r

    with (
        patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)),
        patch.object(
            r.subprocess, "run", side_effect=subprocess.TimeoutExpired("yt-dlp", 300)
        ),
    ):
        uri, reason = r._youtube_download("https://youtu.be/x")
    assert uri is None
    assert "timed out" in reason


def test_youtube_download_uses_policy_selector(tmp_path):
    """VID-CODEC: the -f chain comes from video_policy, not a hardcoded cap."""
    import gnostr.renderer as r

    with (
        patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)),
        patch.object(r.subprocess, "run") as run,
        patch.object(r.video_policy, "selector", return_value="SENTINEL-FMT"),
    ):
        r._youtube_download("https://youtu.be/x")
    cmd = run.call_args.args[0]
    assert cmd[cmd.index("-f") + 1] == "SENTINEL-FMT"


def test_fetch_player_youtube_dispatches_off_main_thread():
    """A YouTube URL must go to the executor, never build a pipeline inline."""
    import gnostr.renderer as r

    submitted = []
    with (
        patch.object(
            r.VideoPlayer,
            "_submit",  # VID-FLX1-FREEZE: tracked executor dispatch
            side_effect=lambda fn, *a: submitted.append((fn, a)),
        ),
        patch.object(r.Gst, "ElementFactory") as factory,
    ):
        r.VideoPlayer._fetch_player(
            "https://youtu.be/abc", Mock(), original_url=None, autoplay=True
        )
    assert len(submitted) == 1
    fn, args = submitted[0]
    assert fn is r.VideoPlayer._prepare_youtube
    assert args[0] == "https://youtu.be/abc"
    # MEDIA-PIPELINE-INJECTION: no pipeline (parse_launch OR factory build)
    # may be created inline on the dispatch path.
    factory.make.assert_not_called()


def test_prepare_youtube_builds_from_local_file():
    """After muxing, the pipeline is built from the file:// URI and cached
    under the original watch URL so a second play tap hits the cache."""
    import gnostr.renderer as r

    idle_calls = []
    with (
        patch.object(r, "_youtube_download", return_value=("file:///tmp/x.webm", None)),
        patch.object(
            r.VideoPlayer,
            "_build_async",
            side_effect=lambda *a: idle_calls.append((None, a)),
        ),
    ):
        r.VideoPlayer._prepare_youtube(
            "https://youtu.be/abc", Mock(), None, True
        )
    assert len(idle_calls) == 1
    fn, args = idle_calls[0]
    assert args[0] == "file:///tmp/x.webm"  # pipeline built from local file
    assert args[2] == "https://youtu.be/abc"  # original_url for the link-out
    assert args[4] == "https://youtu.be/abc"  # cache_key = watch URL


def test_prepare_youtube_failure_reports_none():
    """VID-CODEC: failure -> callback(None), and the reason reaches the
    installed error reporter (the toast path) before the callback."""
    import gnostr.renderer as r

    cb = Mock()
    reporter = Mock()
    r.VideoPlayer.set_error_reporter(reporter)
    with (
        patch.object(r, "_youtube_download", return_value=(None, "yt-dlp exited 1")),
        patch.object(
            r.GLib, "idle_add", side_effect=lambda fn, *a: fn(*a), create=True
        ),
    ):
        r.VideoPlayer._prepare_youtube("https://youtu.be/abc", cb, None, True)
    cb.assert_called_once_with(None)
    reporter.assert_called_once_with("yt-dlp exited 1")


def test_prepare_youtube_toast_path_on_subprocess_failure(tmp_path):
    """Card requirement: a monkeypatched yt-dlp subprocess failure surfaces
    the toast path end-to-end (OSError in subprocess.run -> reporter)."""
    import gnostr.renderer as r

    cb = Mock()
    reporter = Mock()
    r.VideoPlayer.set_error_reporter(reporter)
    with (
        patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)),
        patch.object(r.subprocess, "run", side_effect=OSError("download exploded")),
        patch.object(
            r.GLib, "idle_add", side_effect=lambda fn, *a: fn(*a), create=True
        ),
    ):
        r.VideoPlayer._prepare_youtube("https://youtu.be/abc", cb, None, True)
    cb.assert_called_once_with(None)
    reporter.assert_called_once_with("download exploded")


def test_prepare_youtube_failure_without_reporter_is_safe():
    """No reporter installed (headless/tests): failure must not raise."""
    import gnostr.renderer as r

    cb = Mock()
    with (
        patch.object(r, "_youtube_download", return_value=(None, "boom")),
        patch.object(
            r.GLib, "idle_add", side_effect=lambda fn, *a: fn(*a), create=True
        ),
    ):
        r.VideoPlayer._prepare_youtube("https://youtu.be/abc", cb, None, True)
    cb.assert_called_once_with(None)


def test_build_and_deliver_caches_under_cache_key(tmp_path):
    """A muxed file built with cache_key must be reachable via the watch URL."""
    import gnostr.renderer as r

    # Gst is a Mock in conftest; ElementFactory.make returns a Mock pipeline
    # so the builder runs to completion and writes the cache entry. The
    # MEDIA-PIPELINE-INJECTION gate only allows file:// inside the YouTube
    # cache dir, so point the cache dir at tmp_path for this build.
    cb = Mock()
    with patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)):
        r.VideoPlayer._build_and_deliver(
            f"file://{tmp_path}/x.webm",
            cb,
            original_url="https://youtu.be/abc",
            autoplay=True,
            cache_key="https://youtu.be/abc",
        )
    assert "https://youtu.be/abc" in r.VideoPlayer._cache


def test_youtube_download_no_proxy_for_clearnet(tmp_path):
    """Tor-exit block regression: clearnet media must never get --proxy.

    YouTube blocks/throttles tor exit IPs, so routing yt-dlp through the
    SOCKS proxy (proxy-enabled on) broke playback on the Librem 5.
    """
    import gnostr.renderer as r

    with (
        patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)),
        patch.object(r.subprocess, "run") as run,
        patch.object(
            r.proxy_env, "socks_dl_url", return_value="socks5h://127.0.0.1:9050"
        ),
    ):
        r._youtube_download("https://youtu.be/x")
    cmd = run.call_args.args[0]
    assert "--proxy" not in cmd


def test_youtube_download_proxies_onion_media(tmp_path):
    """VID-PROXY-MEDIA intent preserved: .onion media hosts keep socks5h."""
    import gnostr.renderer as r

    with (
        patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)),
        patch.object(r.subprocess, "run") as run,
        patch.object(
            r.proxy_env, "socks_dl_url", return_value="socks5h://127.0.0.1:9050"
        ),
    ):
        r._youtube_download("http://abcdefghij23456789.onion/clip.mp4")
    cmd = run.call_args.args[0]
    assert "--proxy" in cmd
    assert "socks5h://127.0.0.1:9050" in cmd
