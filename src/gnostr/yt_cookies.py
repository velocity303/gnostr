"""VID-COOKIES: user-configurable yt-dlp cookies file.

YouTube's "Sign in to confirm you're not a bot" wall (seen on e.g.
iDbyYGrswtg) is solvable with a Netscape-format cookies file exported from
a browser and passed to yt-dlp as ``--cookies <path>``. This module owns
the setting: the PATH lives in the client_state kv store (key
``yt-cookies-path``) — never the cookie contents. The renderer asks for
``cookies_args()`` at download time; the flag is added only when the
setting is set AND the file exists on disk (a stale path must not make
yt-dlp hard-fail).

Same wiring posture as video_policy: ``init(kv_get, kv_set)`` from
MainWindow at startup; module-level accessors never raise, so a headless
or pre-init import is safe.
"""

import os

KV_KEY = "yt-cookies-path"

# The toast shown when yt-dlp hits YouTube's bot-check wall. Points the
# user at the setting that solves it (Settings → Network & privacy page).
BOT_CHECK_REASON = (
    "YouTube blocked the request (bot check). "
    "Set a cookies file in Settings → Network & privacy."
)

# stderr markers that mean "bot check wall", lowercased for case-insensitive
# matching. yt-dlp wording: "Sign in to confirm you're not a bot".
_BOT_CHECK_MARKERS = ("sign in to confirm",)

# VID-SABR: YouTube serves logged-in Premium sessions a SABR-only player
# response that yt-dlp (2026.12.12) cannot extract — every format is
# skipped and the download dies. Anonymous requests on the same IP
# succeed, so cookies that fail with these markers are WORSE than no
# cookies: the renderer auto-retries once cookieless. Lowercased for
# case-insensitive matching (mirrors _BOT_CHECK_MARKERS).
SABR_MARKERS = (
    "forcing sabr streaming",
    "n challenge solving failed",
    "no player url available",
)

# Toast copy for the SABR failure modes (feeds the (uri, reason) toast
# plumbing in renderer._youtube_download). SABR_COOKIES_REASON points at
# the setting that caused it; SABR_SESSION_REASON is the no-cookies
# variant where there is nothing to clear.
SABR_COOKIES_REASON = (
    "YouTube is blocking this account's session — try clearing the "
    "YouTube cookies file in Settings."
)
SABR_SESSION_REASON = (
    "YouTube is restricting this video for this session — try again later."
)

_kv_get = None
_kv_set = None


def init(kv_get=None, kv_set=None):
    """Wire the kv store (MainWindow startup). Never raises."""
    global _kv_get, _kv_set
    _kv_get = kv_get
    _kv_set = kv_set


def get_path():
    """Configured cookies file path, or None when unset/cleared."""
    if _kv_get is None:
        return None
    try:
        raw = _kv_get(KV_KEY)
    except Exception:
        return None
    return raw or None


def set_path(path):
    """Persist the cookies file path ('' clears). Returns True on success."""
    if _kv_set is None:
        return False
    try:
        _kv_set(KV_KEY, path or "")
        return True
    except Exception:
        return False


def cookies_args():
    """yt-dlp argv fragment: --cookies only when set AND the file exists.

    A configured-but-missing path yields no args (yt-dlp would exit
    non-zero on a missing cookies file; better to fall through to the
    generic failure path than hard-fail on our own stale setting).
    """
    path = get_path()
    if path and os.path.isfile(path):
        return ["--cookies", path]
    return []


def is_bot_check_error(text):
    """True when yt-dlp stderr carries the bot-check wall wording."""
    if not text:
        return False
    lowered = text.lower()
    return any(m in lowered for m in _BOT_CHECK_MARKERS)


def is_sabr_error(text):
    """True when yt-dlp stderr carries a SABR-only player-response marker.

    VID-SABR: these mean YouTube forced SABR streaming for the session the
    cookies belong to — the download cannot succeed with those cookies on
    this yt-dlp, and anonymous access works, so callers should drop the
    cookies and retry once.
    """
    if not text:
        return False
    lowered = text.lower()
    return any(m in lowered for m in SABR_MARKERS)
