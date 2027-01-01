"""
VID-SABR: SABR-aware failure copy + cookieless auto-retry in _youtube_download.

YouTube serves logged-in Premium sessions a SABR-only player response that
yt-dlp (2026.12.12) cannot extract — every format is skipped and the
download dies ("Requested format is not available" / "No player URL
available"). Anonymous requests on the SAME device/IP succeed, so cookies
that fail with SABR markers are worse than no cookies. These tests pin:
  1. marker detection for all three SABR stderr markers (case-insensitive),
  2. cookies + SABR failure -> ONE cookieless retry; retry success returns
     the URI and the retry argv carries no --cookies,
  3. cookies + SABR failure -> retry also fails -> SABR_COOKIES_REASON,
  4. no cookies + SABR -> no retry, SABR_SESSION_REASON,
  5. bot-check failure without cookies -> no retry, existing BOT_CHECK_REASON,
  6. non-marker failure -> exactly one attempt, existing last-stderr-line
     behavior; timeouts are never retried.

No network, no real yt-dlp. Cookie CONTENTS and the cookie path are never
logged or surfaced by the code under test.
"""

import subprocess
from unittest.mock import MagicMock, patch

import pytest

SABR_STDERR = (
    "Detected YouTube Premium subscription\n"
    "WARNING: n challenge solving failed: Miscoin failed to solve\n"
    "WARNING: Some web client https formats have been skipped as they are "
    "missing a URL. YouTube is forcing SABR streaming for this client.\n"
    "ERROR: Unable to download webpage\n"
)

BOT_STDERR = (
    "ERROR: [youtube] iDbyYGrswtg: Sign in to confirm you're not "
    "a bot. Use --cookies to pass cookies to yt-dlp.\n"
)


@pytest.fixture(autouse=True)
def _reset_yt_cookies():
    import gnostr.yt_cookies as yc

    yc.init(None, None)
    yield
    yc.init(None, None)


def _fake_kv():
    store = {}
    return (
        store,
        (lambda k, d=None: store.get(k, d)),
        (lambda k, v: store.__setitem__(k, v)),
    )


def _err(stderr, rc=1):
    return subprocess.CalledProcessError(rc, ["yt-dlp"], stderr=stderr)


def _with_cookies(tmp_path):
    """Set a cookies file (exists) in the kv store; return its path."""
    import gnostr.yt_cookies as yc

    f = tmp_path / "cookies.txt"
    f.write_text("# Netscape HTTP Cookie File\n")
    store, g, s = _fake_kv()
    yc.init(g, s)
    yc.set_path(str(f))
    return str(f)


def _media_file(tmp_path):
    """A downloaded media file so the success path has something to pick."""
    f = tmp_path / "video.mp4"
    f.write_bytes(b"\x00fake-media")
    return str(f)


# -- 1. marker detection -------------------------------------------------------


def test_sabr_marker_detection_all_three():
    import gnostr.yt_cookies as yc

    assert yc.is_sabr_error("YouTube is forcing SABR streaming for this client.")
    assert yc.is_sabr_error("WARNING: n challenge solving failed: Miscoin failed")
    assert yc.is_sabr_error("ERROR: No player URL available")
    # case-insensitive, both directions
    assert yc.is_sabr_error("FORCING SABR STREAMING")
    assert yc.is_sabr_error("no player url available".upper())
    # full realistic stderr blob matches
    assert yc.is_sabr_error(SABR_STDERR)


def test_sabr_marker_negative():
    import gnostr.yt_cookies as yc

    assert not yc.is_sabr_error("ERROR: unavailable videos are hidden")
    assert not yc.is_sabr_error(BOT_STDERR)  # bot-check is NOT a SABR marker
    assert not yc.is_sabr_error("")
    assert not yc.is_sabr_error(None)


# -- 2. cookies + SABR -> one cookieless retry ---------------------------------


def test_cookies_sabr_failure_retries_cookieless_and_succeeds(tmp_path):
    import gnostr.renderer as r

    cookies_path = _with_cookies(tmp_path)
    _media_file(tmp_path)
    ok = MagicMock()
    with (
        patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)),
        patch.object(r.subprocess, "run", side_effect=[_err(SABR_STDERR), ok]) as run,
    ):
        uri, reason = r._youtube_download("https://youtu.be/x")
    assert uri is not None and reason is None
    assert run.call_count == 2
    first, second = run.call_args_list[0].args[0], run.call_args_list[1].args[0]
    assert "--cookies" in first
    assert first[first.index("--cookies") + 1] == cookies_path
    # the retry is the SAME command minus the cookies pair
    assert "--cookies" not in second
    assert second == [a for a in first if a != "--cookies" and a != cookies_path]


def test_cookies_bot_check_failure_retries_cookieless(tmp_path):
    """The retry rule fires on bot-check markers too (same wall, same fix)."""
    import gnostr.renderer as r

    _with_cookies(tmp_path)
    _media_file(tmp_path)
    ok = MagicMock()
    with (
        patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)),
        patch.object(r.subprocess, "run", side_effect=[_err(BOT_STDERR), ok]) as run,
    ):
        uri, reason = r._youtube_download("https://youtu.be/iDbyYGrswtg")
    assert uri is not None and reason is None
    assert run.call_count == 2
    assert "--cookies" not in run.call_args_list[1].args[0]


# -- 3. cookies + SABR -> retry also fails -> SABR_COOKIES_REASON --------------


def test_cookies_sabr_retry_also_fails_yields_sabr_cookies_reason(tmp_path):
    import gnostr.renderer as r
    import gnostr.yt_cookies as yc

    _with_cookies(tmp_path)
    with (
        patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)),
        patch.object(r.subprocess, "run", side_effect=_err(SABR_STDERR)) as run,
    ):
        uri, reason = r._youtube_download("https://youtu.be/x")
    assert uri is None
    assert reason == yc.SABR_COOKIES_REASON
    assert "Settings" in reason
    assert run.call_count == 2
    assert "--cookies" not in run.call_args_list[1].args[0]


# -- 4. no cookies + SABR -> no retry, SABR_SESSION_REASON ---------------------


def test_no_cookies_sabr_no_retry_session_reason(tmp_path):
    import gnostr.renderer as r
    import gnostr.yt_cookies as yc

    with (
        patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)),
        patch.object(r.subprocess, "run", side_effect=_err(SABR_STDERR)) as run,
    ):
        uri, reason = r._youtube_download("https://youtu.be/x")
    assert uri is None
    assert reason == yc.SABR_SESSION_REASON
    assert run.call_count == 1


# -- 5. bot-check without cookies -> no retry, existing reason -----------------


def test_bot_check_without_cookies_no_retry(tmp_path):
    import gnostr.renderer as r
    import gnostr.yt_cookies as yc

    with (
        patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)),
        patch.object(r.subprocess, "run", side_effect=_err(BOT_STDERR)) as run,
    ):
        uri, reason = r._youtube_download("https://youtu.be/iDbyYGrswtg")
    assert uri is None
    assert reason == yc.BOT_CHECK_REASON
    assert run.call_count == 1


# -- 6. non-marker failures: single attempt, existing behavior -----------------


def test_non_marker_failure_single_attempt_last_line(tmp_path):
    import gnostr.renderer as r

    _with_cookies(tmp_path)
    err = _err("WARNING: first\nERROR: unable to download video\n")
    with (
        patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)),
        patch.object(r.subprocess, "run", side_effect=err) as run,
    ):
        uri, reason = r._youtube_download("https://youtu.be/x")
    assert uri is None
    assert reason == "ERROR: unable to download video"
    assert run.call_count == 1


def test_timeout_not_retried(tmp_path):
    import gnostr.renderer as r

    _with_cookies(tmp_path)
    to = subprocess.TimeoutExpired(cmd=["yt-dlp"], timeout=300)
    with (
        patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)),
        patch.object(r.subprocess, "run", side_effect=to) as run,
    ):
        uri, reason = r._youtube_download("https://youtu.be/x")
    assert uri is None
    assert reason == "yt-dlp timed out after 300s"
    assert run.call_count == 1
