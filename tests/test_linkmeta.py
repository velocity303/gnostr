"""LinkMeta recognizer tests (LFLINKS slice A, spec link-enrichment-v1 §3).

GTK-free tier, same contract as test_markup.py / test_article_blocks.py:
pure functions, no display needed. Covers every §0 + §3.2 vector, the §3
host table, §3.1 YouTube shape discipline (video-shape-only — the
channel-link device bug must not return), host case-insensitivity, the
fuzz list (never raises), and the perf vector (1000 URLs < 5 ms).
"""

import os
import sys
import time

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
)

from gnostr.util.linkmeta import LinkMeta, classify, youtube_thumb, youtube_video_id

VID = "dQw4w9WgXcQ"

# -- §0 handoff vectors -------------------------------------------------------


def test_spec0_watch():
    assert youtube_video_id("https://www.youtube.com/watch?v=%s" % VID) == VID


def test_spec0_youtu_be_with_t():
    assert youtube_video_id("https://youtu.be/%s?t=42" % VID) == VID


def test_spec0_playlist_rejected():
    assert youtube_video_id("https://www.youtube.com/playlist?list=PL123") is None


def test_spec0_handle_rejected():
    assert youtube_video_id("https://www.youtube.com/@cnn") is None


def test_spec0_thumb_mqdefault():
    assert youtube_thumb(VID) == "https://i.ytimg.com/vi/%s/mqdefault.jpg" % VID


def test_spec0_spotify():
    assert classify("https://open.spotify.com/episode/x").service == "spotify"


def test_spec0_generic():
    assert classify("https://example.com/x").service == "generic"


# -- §3.1 YouTube accepted / rejected shapes ----------------------------------

YT_ID_CASES = [
    # accepted shapes
    ("https://www.youtube.com/watch?v=%s" % VID, VID),
    ("https://youtube.com/watch?v=%s&t=42" % VID, VID),  # other params ignored
    ("https://www.youtube.com/watch?v=%s&list=PL123" % VID, VID),
    ("https://www.youtube.com/watch?v=%s#frag" % VID, VID),
    ("https://youtu.be/%s" % VID, VID),
    ("https://youtu.be/%s?t=42" % VID, VID),
    ("https://www.youtube.com/shorts/%s" % VID, VID),
    ("https://www.youtube.com/live/%s" % VID, VID),
    ("https://www.youtube.com/embed/%s" % VID, VID),
    # rejected: non-video shapes (device-bug discipline, §3.1)
    ("https://www.youtube.com/playlist?list=PL123", None),
    ("https://www.youtube.com/@cnn", None),
    ("https://www.youtube.com/channel/UCabcdefghijk", None),
    ("https://www.youtube.com/c/somechannel", None),
    ("https://www.youtube.com/user/someuser", None),
    ("https://www.youtube.com/feed/subscriptions", None),
    ("https://www.youtube.com/", None),
    # rejected: malformed ids (charset / length)
    ("https://www.youtube.com/watch", None),  # watch without v=
    ("https://www.youtube.com/watch?v=", None),
    ("https://www.youtube.com/watch?v=short", None),  # 5 chars
    ("https://www.youtube.com/watch?v=%sx" % VID, None),  # 12 chars
    ("https://www.youtube.com/watch?v=dQw4w9WgXc!", None),  # bad charset
    ("https://youtu.be/", None),
    ("https://youtu.be/notanid", None),  # 7 chars
    ("https://youtu.be/%s%%2Fx" % VID, None),  # traversal junk
    ("https://www.youtube.com/shorts/@@bad", None),
    # rejected: not a YouTube host
    ("https://example.com/watch?v=%s" % VID, None),
    ("https://notyoutube.com/%s" % VID, None),
]


def test_youtube_id_shapes():
    for url, expected in YT_ID_CASES:
        got = youtube_video_id(url)
        assert got == expected, "youtube_video_id(%r) -> %r, want %r" % (
            url,
            got,
            expected,
        )


def test_youtube_thumb_validates_id():
    # id is regex-validated before the URL is ever built — no junk fetches
    assert youtube_thumb("../../etc/passwd") is None
    assert youtube_thumb("short") is None
    assert youtube_thumb("dQw4w9WgXc!") is None
    assert youtube_thumb(None) is None


def test_youtube_thumb_hq_tier(monkeypatch):
    assert (
        youtube_thumb(VID, tier="hq") == "https://i.ytimg.com/vi/%s/hqdefault.jpg" % VID
    )
    monkeypatch.setenv("GNOSTR_YT_THUMB_TIER", "hq")
    assert youtube_thumb(VID) == "https://i.ytimg.com/vi/%s/hqdefault.jpg" % VID
    # explicit tier wins over env
    assert (
        youtube_thumb(VID, tier="mq") == "https://i.ytimg.com/vi/%s/mqdefault.jpg" % VID
    )


# -- §3 host table -------------------------------------------------------------

CLASSIFY_CASES = [
    # (url, service, kind)
    ("https://www.youtube.com/watch?v=%s" % VID, "youtube", "video"),
    ("https://youtu.be/%s" % VID, "youtube", "video"),
    ("https://open.spotify.com/episode/x", "spotify", "audio"),
    ("https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC", "spotify", "audio"),
    ("https://podcasts.apple.com/us/podcast/x/id123", "apple_podcasts", "audio"),
    ("https://pocketcasts.com/podcast/x", "pocketcasts", "audio"),
    ("https://pc.app/p/x", "pocketcasts", "audio"),
    ("https://soundcloud.com/artist/track", "soundcloud", "audio"),
    ("https://artist.bandcamp.com/album/x", "bandcamp", "audio"),
    ("https://bandcamp.com/tag/jazz", "bandcamp", "audio"),
    ("https://github.com/VelocityNet/gnostr", "github", "code"),
    ("https://cdn.example.org/show/ep01.mp3", "audio_file", "audio"),
    ("https://example.com/x", "generic", "web"),
]


def test_classify_table():
    for url, service, kind in CLASSIFY_CASES:
        meta = classify(url)
        assert meta is not None, url
        assert (meta.service, meta.kind) == (service, kind), url
        assert meta.label and meta.icon_candidates, url
        # icons.py doctrine: last candidate is the guaranteed fallback
        assert meta.icon_candidates[-1] == "image-x-generic-symbolic", url


def test_youtube_meta_canonical_and_thumb():
    meta = classify("https://youtu.be/%s?t=42" % VID)
    assert meta.canonical == "https://www.youtube.com/watch?v=%s" % VID
    assert meta.thumb_url == "https://i.ytimg.com/vi/%s/mqdefault.jpg" % VID
    # non-YouTube services carry no deterministic thumb
    assert classify("https://open.spotify.com/episode/x").thumb_url is None
    assert classify("https://example.com/x").thumb_url is None


def test_youtube_non_video_falls_back_to_generic():
    # §3.1: rejected shapes must never produce a (broken) video card;
    # they fall through to the generic tier (feed renders a plain link).
    for url in (
        "https://www.youtube.com/playlist?list=PL123",
        "https://www.youtube.com/@cnn",
        "https://www.youtube.com/channel/UCabcdefghijk",
    ):
        assert classify(url).service == "generic", url


# -- audio-file extension rule --------------------------------------------------


def test_audio_extensions_case_insensitive():
    for ext in (".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav"):
        assert classify("https://cdn.example.org/e%s" % ext).service == "audio_file"
        assert classify("https://cdn.example.org/e%s" % ext.upper()).service == (
            "audio_file"
        )
    # signed enclosure URL: query does not hide the extension
    assert classify("https://cdn.example.org/e.mp3?token=***").service == "audio_file"
    # non-audio extensions stay generic
    assert classify("https://cdn.example.org/e.mp4").service == "generic"
    assert classify("https://cdn.example.org/mp3").service == "generic"


def test_host_rule_wins_over_extension_rule():
    # spec §3 table order: host family first, extension rule after
    assert classify("https://soundcloud.com/a/b.mp3").service == "soundcloud"


# -- §3.2 host case-insensitivity -----------------------------------------------


def test_host_case_insensitivity():
    meta = classify("HTTPS://YOUTUBE.COM/watch?v=%s" % VID)
    assert meta is not None and meta.service == "youtube"
    assert classify("https://OPEN.Spotify.com/x").service == "spotify"
    assert classify("HTTPS://EXAMPLE.COM/x").service == "generic"
    assert youtube_video_id("HTTPS://WWW.YOUTU.BE/%s" % VID) == VID


# -- §3.2 fuzz list: never raises -------------------------------------------------

FUZZ = [
    "",
    "   ",
    "http://",
    "https://",
    "https://ex\u00e4mple.com/x",  # unicode host
    "https://example.com:8443/x",  # port
    "https://u:***@host/",  # userinfo
    "not a url",
    "nostr:npub17eqg6d9uthacuhe7ntnsxdzsmjweqnurt8dzltsj78aae9k4mqfqlvxf7e",
    "ftp://example.com/x",
    "mailto:nobody@example.com",
    "javascript:alert(1)",
    "https://[bad",  # invalid IPv6 literal -> urlsplit ValueError
    "http:///path",
    "https://example.com/x\r\nInjected: 1",
    "https://",
    "//example.com/x",
    None,
    123,
    b"https://example.com",
]


def test_fuzz_never_raises():
    for junk in FUZZ:
        result = classify(junk)
        assert result is None or isinstance(result, LinkMeta), repr(junk)
    for junk in FUZZ:
        youtube_video_id(junk)  # must not raise


def test_non_https_schemes_return_none():
    assert classify("nostr:npub1abc") is None
    assert classify("ftp://example.com/x.mp3") is None
    assert classify("//example.com/x") is None


# -- dataclass contract -----------------------------------------------------------


def test_linkmeta_is_frozen():
    meta = classify("https://example.com/x")
    import dataclasses

    with __import__("pytest").raises(dataclasses.FrozenInstanceError):
        meta.service = "tampered"


# -- §3.2 perf vector: 1000 mixed URLs < 5 ms (CI, desktop) ------------------------

_MIXED = [u for u, _, _ in CLASSIFY_CASES] + [
    "https://example.com/a/b/c?x=1&y=2",
    "https://www.youtube.com/@handle",
    "https://some.bandcamp.com/track/song",
    "https://pc.app/subscribe/1234",
]


def test_classify_perf_1000_urls_under_5ms():
    urls = [_MIXED[i % len(_MIXED)] for i in range(1000)]
    for u in urls:  # warm-up: first-touch import/regex caches off the clock
        classify(u)
    t0 = time.perf_counter()
    for u in urls:
        classify(u)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 5.0, "classify() over 1000 URLs took %.2f ms" % elapsed_ms
