"""
VID-COOKIES: user-configurable yt-dlp cookies file + bot-check toast.

YouTube's "Sign in to confirm you're not a bot" wall is solvable with a
Netscape-format cookies file passed to yt-dlp as ``--cookies <path>``.
These tests pin:
  1. command construction — the flag appears ONLY when the setting is set
     AND the file exists (both ways),
  2. bot-check stderr -> the specific actionable reason on the toast path,
  3. kv-store persistence of the path across an app restart,
  4. the settings row wiring (Network & privacy page, FileChooserNative).

No network, no real yt-dlp; cookie CONTENTS are never read by any code
path under test (only the path travels).
"""

import subprocess
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _reset_yt_cookies():
    import gnostr.yt_cookies as yc

    yc.init(None, None)
    yield
    yc.init(None, None)


def _fake_kv():
    store = {}
    return store, (lambda k, d=None: store.get(k, d)), (lambda k, v: store.__setitem__(k, v))


# -- 1. cookies_args gate ----------------------------------------------------


def test_cookies_args_present_when_set_and_file_exists(tmp_path):
    import gnostr.yt_cookies as yc

    f = tmp_path / "cookies.txt"
    f.write_text("# Netscape HTTP Cookie File\n")
    store, g, s = _fake_kv()
    yc.init(g, s)
    yc.set_path(str(f))
    assert yc.get_path() == str(f)
    assert yc.cookies_args() == ["--cookies", str(f)]


def test_cookies_args_absent_when_unset(tmp_path):
    import gnostr.yt_cookies as yc

    store, g, s = _fake_kv()
    yc.init(g, s)
    assert yc.get_path() is None
    assert yc.cookies_args() == []


def test_cookies_args_absent_when_file_missing(tmp_path):
    """Stale path (file deleted/moved) must not hard-fail yt-dlp."""
    import gnostr.yt_cookies as yc

    store, g, s = _fake_kv()
    yc.init(g, s)
    yc.set_path(str(tmp_path / "gone.txt"))
    assert yc.get_path() == str(tmp_path / "gone.txt")
    assert yc.cookies_args() == []


def test_set_path_empty_clears():
    import gnostr.yt_cookies as yc

    store, g, s = _fake_kv()
    yc.init(g, s)
    yc.set_path("/tmp/cookies.txt")
    assert yc.get_path() == "/tmp/cookies.txt"
    assert yc.set_path("") is True
    assert yc.get_path() is None
    assert yc.cookies_args() == []


def test_accessors_degrade_without_init():
    import gnostr.yt_cookies as yc

    assert yc.get_path() is None
    assert yc.set_path("/tmp/x") is False
    assert yc.cookies_args() == []


# -- 2. renderer command construction (both ways) ----------------------------


def test_download_command_includes_cookies_flag(tmp_path):
    import gnostr.renderer as r
    import gnostr.yt_cookies as yc

    f = tmp_path / "cookies.txt"
    f.write_text("# Netscape HTTP Cookie File\n")
    store, g, s = _fake_kv()
    yc.init(g, s)
    yc.set_path(str(f))
    with (
        patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)),
        patch.object(r.subprocess, "run") as run,
    ):
        uri, reason = r._youtube_download("https://youtu.be/x")
    cmd = run.call_args.args[0]
    assert "--cookies" in cmd
    assert cmd[cmd.index("--cookies") + 1] == str(f)
    assert uri is not None and reason is None


def test_download_command_omits_cookies_flag_when_unset(tmp_path):
    import gnostr.renderer as r

    with (
        patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)),
        patch.object(r.subprocess, "run") as run,
    ):
        r._youtube_download("https://youtu.be/x")
    assert "--cookies" not in run.call_args.args[0]


def test_download_command_omits_cookies_flag_when_file_missing(tmp_path):
    import gnostr.renderer as r
    import gnostr.yt_cookies as yc

    store, g, s = _fake_kv()
    yc.init(g, s)
    yc.set_path(str(tmp_path / "gone.txt"))
    with (
        patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)),
        patch.object(r.subprocess, "run") as run,
    ):
        r._youtube_download("https://youtu.be/x")
    assert "--cookies" not in run.call_args.args[0]


# -- 3. bot-check stderr -> actionable reason ---------------------------------


def test_bot_check_stderr_yields_actionable_reason(tmp_path):
    import gnostr.renderer as r
    import gnostr.yt_cookies as yc

    err = subprocess.CalledProcessError(
        1,
        ["yt-dlp"],
        stderr=(
            "ERROR: [youtube] iDbyYGrswtg: Sign in to confirm you're not "
            "a bot. Use --cookies to pass cookies to yt-dlp.\n"
        ),
    )
    with (
        patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)),
        patch.object(r.subprocess, "run", side_effect=err),
    ):
        uri, reason = r._youtube_download("https://youtu.be/iDbyYGrswtg")
    assert uri is None
    assert reason == yc.BOT_CHECK_REASON
    assert "bot check" in reason
    assert "Settings" in reason


def test_bot_check_marker_case_insensitive():
    import gnostr.yt_cookies as yc

    assert yc.is_bot_check_error("SIGN IN TO CONFIRM you're not a bot")
    assert yc.is_bot_check_error("sign in to confirm you're not a bot")
    assert not yc.is_bot_check_error("ERROR: unavailable videos are hidden")
    assert not yc.is_bot_check_error("")
    assert not yc.is_bot_check_error(None)


def test_non_bot_check_stderr_keeps_last_line_reason(tmp_path):
    """Regression: the VID-CODEC last-line behavior is untouched for
    ordinary failures."""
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


# -- 4. kv-store persistence across restart -----------------------------------


def _patch_glib_dirs(monkeypatch, tmp_path):
    from gi.repository import GLib

    monkeypatch.setattr(
        GLib, "get_user_data_dir", lambda: str(tmp_path / "data"), raising=False
    )


def test_cookies_path_persists_across_restart(tmp_path, monkeypatch):
    """Acceptance 3: the path survives an app restart (fresh Database on
    the same db file), and the renderer picks it up after re-init."""
    import gnostr.renderer as r
    import gnostr.yt_cookies as yc
    from gnostr.database import Database

    _patch_glib_dirs(monkeypatch, tmp_path)
    f = tmp_path / "cookies.txt"
    f.write_text("# Netscape HTTP Cookie File\n")

    db1 = Database()
    yc.init(kv_get=db1._kv_get, kv_set=db1._kv_set)
    assert yc.set_path(str(f)) is True

    # --- "restart": new Database instance, re-init from scratch ---
    yc.init(None, None)
    db2 = Database()
    yc.init(kv_get=db2._kv_get, kv_set=db2._kv_set)
    assert yc.get_path() == str(f)

    # and the download command carries the flag again
    with (
        patch.object(r, "_youtube_cache_dir", return_value=str(tmp_path)),
        patch.object(r.subprocess, "run") as run,
    ):
        r._youtube_download("https://youtu.be/x")
    cmd = run.call_args.args[0]
    assert cmd[cmd.index("--cookies") + 1] == str(f)

    # clear persists too
    assert yc.set_path("") is True
    yc.init(None, None)
    db3 = Database()
    yc.init(kv_get=db3._kv_get, kv_set=db3._kv_set)
    assert yc.get_path() is None


# -- 5. settings row wiring (source-level guards) -----------------------------


def test_settings_row_wired_on_network_page():
    """Acceptance 1 (UI side): the Network & privacy page builds the
    YouTube cookies group with a FileChooserNative picker (portal — the
    flatpak sandbox needs the grant, a typed path would be invisible)."""
    import gnostr.dialogs as d
    import inspect

    src = inspect.getsource(d)
    assert "self._build_youtube_group(self.network_page)" in src
    assert "def _build_youtube_group(self, page):" in src
    # picker is FileChooserNative (portal), not a typed entry: the choose
    # handler must build Gtk.FileChooserNative.new(...)
    chooser_src = src.split("def _on_yt_cookies_choose")[1].split(
        "def _on_yt_cookies_chooser"
    )[0]
    assert "Gtk.FileChooserNative.new(" in chooser_src
    # only the path is persisted — never contents
    assert "yt_cookies.set_path(path)" in src


def test_main_wires_kv_store():
    """yt_cookies.init must be wired from MainWindow (same kv store as
    video_policy), or the setting would never persist in production."""
    import inspect

    import gnostr.main as m

    src = inspect.getsource(m)
    assert "yt_cookies.init(kv_get=self.db._kv_get, kv_set=self.db._kv_set)" in src
