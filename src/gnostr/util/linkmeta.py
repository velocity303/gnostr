"""Service-link recognizer: URL -> LinkMeta (spec link-enrichment-v1 §3).

GTK-free by contract (same tier as blocks.py / markup.py): pure stdlib,
unit-testable without a display. Table-driven — parse the host once, one
dict lookup, at most one path regex per matched host family. The recognizer
runs inline in the feed hot path, so classify() is budget-tested at
<= 5 us/URL (tests/test_linkmeta.py perf vector).

YouTube id extraction inherits the video-shape-only discipline of
renderer._is_youtube (device bug 2026-12-29: channel/handle links must
never be treated as videos — a channel URL rendered as a video card is
the bug this module must not re-introduce). Rejected shapes fall through
to the generic tier, which the feed renders as a plain link: never a
broken card.
"""

import os
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

__all__ = ["LinkMeta", "classify", "youtube_video_id", "youtube_thumb"]

# Strict YouTube video id: exactly 11 chars of the URL-safe alphabet.
# Validated before ANY thumbnail URL is built — no junk/traversal fetches.
_YT_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")

# /shorts/<id>, /live/<id>, /embed/<id> (spec §3.1 accepted shapes).
_YT_PATH_RE = re.compile(r"^/(shorts|live|embed)/([^/?#]+)")

# Podcast enclosure / direct-audio extensions (spec §3 table, last row
# before the generic fallback). Checked on the path only — urlsplit has
# already separated any ?query, so signed enclosure URLs still match.
_AUDIO_EXT_RE = re.compile(r"\.(mp3|m4a|aac|ogg|opus|wav)\Z", re.IGNORECASE)

# Icon candidate tuples follow the icons.py doctrine: ordered candidates,
# probed against the active theme, last entry is the guaranteed-present
# fallback (image-x-generic-symbolic — never a missing icon). Every name
# here is verified present in the org.gnome.Platform runtime snapshot
# (tests/runtime-icons-51.txt); test_icons.py enforces this repo-wide.
_ICONS_VIDEO = (
    "video-x-generic-symbolic",
    "applications-multimedia-symbolic",
    "image-x-generic-symbolic",
)
_ICONS_AUDIO = (
    "audio-headphones-symbolic",
    "audio-x-generic-symbolic",
    "image-x-generic-symbolic",
)
_ICONS_PODCAST = (
    "multimedia-player-symbolic",
    "audio-x-generic-symbolic",
    "image-x-generic-symbolic",
)
_ICONS_CODE = (
    "utilities-terminal-symbolic",
    "text-x-generic-symbolic",
    "image-x-generic-symbolic",
)
_ICONS_LINK = (
    "insert-link-symbolic",
    "web-browser-symbolic",
    "image-x-generic-symbolic",
)

# host (lowercased, www. stripped) -> (service, kind, label, icons).
# One dict lookup per URL; bandcamp's wildcard subdomain family is
# handled separately right after the lookup.
_HOST_SERVICES = {
    "open.spotify.com": ("spotify", "audio", "Spotify", _ICONS_AUDIO),
    "podcasts.apple.com": (
        "apple_podcasts",
        "audio",
        "Apple Podcasts",
        _ICONS_PODCAST,
    ),
    "pocketcasts.com": ("pocketcasts", "audio", "Pocket Casts", _ICONS_PODCAST),
    "pc.app": ("pocketcasts", "audio", "Pocket Casts", _ICONS_PODCAST),
    "soundcloud.com": ("soundcloud", "audio", "SoundCloud", _ICONS_AUDIO),
    "github.com": ("github", "code", "GitHub", _ICONS_CODE),
}


@dataclass(frozen=True)
class LinkMeta:
    """Immutable classification of one http(s) URL (spec §3)."""

    service: str  # youtube|spotify|apple_podcasts|pocketcasts|soundcloud|
    # bandcamp|github|audio_file|generic
    kind: str  # 'video' | 'audio' | 'code' | 'web'
    label: str  # display name: 'YouTube', 'Spotify', ...
    icon_candidates: tuple  # themed-icon candidates (icons.py doctrine)
    canonical: str = None  # canonical URL when derivable, else None
    thumb_url: str = None  # deterministic thumbnail (YouTube only)


def _host_of(parts):
    """Lowercased hostname with the port and any userinfo stripped."""
    host = parts.hostname or ""
    if host.startswith("www."):
        host = host[4:]
    return host


def youtube_video_id(url):
    """Extract the 11-char video id, or None (spec §3.1).

    Accepted: watch?v=, youtu.be/<id>, /shorts/, /live/, /embed/ — each
    with strict [A-Za-z0-9_-]{11} validation. Rejected (None): playlist,
    @handle, /channel/, /c/, /user/, /feed/, malformed ids, watch
    without v=. Never raises on garbage input.
    """
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = _host_of(parts)
    path = parts.path or ""
    if host == "youtu.be":
        seg = path.lstrip("/").split("/", 1)[0]
        return seg if _YT_ID_RE.fullmatch(seg) else None
    if host != "youtube.com":
        return None
    if path == "/watch":
        qs = parse_qs(parts.query, keep_blank_values=True)
        vid = qs.get("v", [""])[0]
        return vid if _YT_ID_RE.fullmatch(vid) else None
    m = _YT_PATH_RE.match(path)
    if m is not None and _YT_ID_RE.fullmatch(m.group(2)):
        return m.group(2)
    return None


def youtube_thumb(video_id, tier=None):
    """Deterministic i.ytimg.com thumbnail URL (spec §3.1).

    Zero relay involvement: the URL is derived from the video id alone.
    Default tier 'mq' (mqdefault, 320x180 true 16:9); 'hq' behind
    GNOSTR_YT_THUMB_TIER=hq. Returns None for an invalid id — the id is
    regex-validated before the URL is ever built.
    """
    if not isinstance(video_id, str) or not _YT_ID_RE.fullmatch(video_id):
        return None
    if tier is None:
        tier = (os.environ.get("GNOSTR_YT_THUMB_TIER") or "mq").strip().lower()
    quality = "hqdefault" if tier == "hq" else "mqdefault"
    return "https://i.ytimg.com/vi/%s/%s.jpg" % (video_id, quality)


def classify(url):
    """Classify one URL into a LinkMeta, or None if not classifiable.

    Never raises on garbage input (fuzz vectors in tests/test_linkmeta.py).
    Non-http(s) schemes and unparseable URLs return None; every valid
    http(s) URL returns at least the generic tier (the feed renders
    service == 'generic' as a plain link — policy flip point, spec Q2).
    """
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https"):
        return None
    host = _host_of(parts)
    if not host:
        return None
    path = parts.path or ""

    if host in ("youtube.com", "youtu.be"):
        # Video-shape-only (§3.1): a non-video YouTube URL falls through
        # to generic, i.e. renders as a plain link — never a broken card.
        vid = youtube_video_id(url)
        if vid is not None:
            return LinkMeta(
                service="youtube",
                kind="video",
                label="YouTube",
                icon_candidates=_ICONS_VIDEO,
                canonical="https://www.youtube.com/watch?v=%s" % vid,
                thumb_url=youtube_thumb(vid),
            )
    elif host == "bandcamp.com" or host.endswith(".bandcamp.com"):
        return LinkMeta(
            service="bandcamp",
            kind="audio",
            label="Bandcamp",
            icon_candidates=_ICONS_AUDIO,
        )
    else:
        svc = _HOST_SERVICES.get(host)
        if svc is not None:
            return LinkMeta(
                service=svc[0], kind=svc[1], label=svc[2], icon_candidates=svc[3]
            )

    # Extension rule (any host): RSS podcast enclosures etc. In the feed
    # this is checked after is_image_url/is_video_url so existing
    # promotion wins (slice E); here it sits after the host table per the
    # spec §3 table order.
    if _AUDIO_EXT_RE.search(path):
        return LinkMeta(
            service="audio_file",
            kind="audio",
            label="Audio file",
            icon_candidates=_ICONS_AUDIO,
        )
    return LinkMeta(
        service="generic", kind="web", label="Link", icon_candidates=_ICONS_LINK
    )
