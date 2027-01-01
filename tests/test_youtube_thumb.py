"""YT-THUMB: YouTube thumbnail poster in the feed video card.

Tier-1 (pytest, mock-gi) guards for the poster feature:

  * _youtube_thumb_url id extraction — watch?v=, youtu.be/, shorts/,
    live/, embed/ shapes resolve to the hqdefault poster URL; channel /
    playlist / short-id / non-YouTube inputs return None (plain placeholder);
  * hqdefault ONLY — maxresdefault 404s on older/unlisted videos, so it is
    never requested anywhere in renderer.py (source guard);
  * the feed's YouTube branch hands poster_url to _add_video (recorder);
  * _add_video's poster path loads through ImageLoader.load_thumb — the
    thumb-class _thumb_get path (shared SOCKS/proxy opener, 10 s timeout,
    512 KB cap) on the worker pool, NEVER a synchronous main-thread fetch —
    and a None texture keeps the placeholder (silent degradation);
  * non-YouTube video links (.mp4) keep the plain placeholder: no poster
    kwarg reaches _add_video (no regression of the existing path).
"""

import html as _html
import os
import sys
from unittest.mock import Mock

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
)

from gnostr import renderer as renderer_mod  # noqa: E402
from gnostr.renderer import ContentRenderer  # noqa: E402

SRC_ROOT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src", "gnostr"
)


def _source():
    with open(os.path.join(SRC_ROOT, "renderer.py"), encoding="utf-8") as fh:
        return fh.read()


class FakeWindow:
    pass


class VideoRecorder:
    """Records _add_video positional + keyword args."""

    def __init__(self):
        self.calls = []

    def __call__(self, box, url, window_ref, *args, **kwargs):
        self.calls.append({"url": url, "args": args, "kwargs": kwargs})


def _patch_escape(monkeypatch):
    """GLib.markup_escape_text is a Mock under the conftest (house pattern,
    test_feed_link_card.py) — give render() a real escaper."""
    monkeypatch.setattr(
        renderer_mod.GLib,
        "markup_escape_text",
        lambda s: _html.escape(s, quote=False),
        raising=False,
    )


# --- id extraction vectors -------------------------------------------------


def test_thumb_url_positive_vectors():
    """Every _is_youtube shape yields the hqdefault poster URL."""
    f = renderer_mod._youtube_thumb_url
    cases = {
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "https://youtube.com/watch?v=dQw4w9WgXcQ&t=42": "dQw4w9WgXcQ",
        "https://m.youtube.com/watch?v=dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ?t=10": "dQw4w9WgXcQ",
        "https://www.youtube.com/shorts/dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "https://www.youtube.com/live/dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "https://www.youtube.com/embed/dQw4w9WgXcQ": "dQw4w9WgXcQ",
        # id alphabet includes - and _ (11 chars)
        "https://youtu.be/aa-bb_CCdde": "aa-bb_CCdde",
    }
    for url, vid in cases.items():
        assert f(url) == "https://i.ytimg.com/vi/%s/hqdefault.jpg" % vid, url


def test_thumb_url_negative_vectors():
    """No extractable id -> None (card keeps the plain play-icon placeholder).
    Channel/playlist shapes must NOT produce a poster — _is_youtube() does
    not match them either, but the helper stays safe if it is ever called
    with raw user text."""
    f = renderer_mod._youtube_thumb_url
    for url in (
        "https://www.youtube.com/@somechannel",
        "https://www.youtube.com/playlist?list=PL123",
        "https://www.youtube.com/watch?v=short",  # id too short
        "https://www.youtube.com/watch",  # no v= param
        "https://youtu.be/",  # empty id
        "https://example.com/watch?v=dQw4w9WgXcQ",  # wrong host
        "not a url at all",
        "",
    ):
        assert f(url) is None, url


def test_maxresdefault_never_requested():
    """Source guard: hqdefault always exists, maxresdefault frequently
    404s — the poster path must never build a maxresdefault.jpg URL."""
    assert "maxresdefault.jpg" not in _source()


# --- feed routing: the YouTube branch hands poster_url to _add_video ------


def test_youtube_branch_passes_poster_url(monkeypatch):
    _patch_escape(monkeypatch)
    rec = VideoRecorder()
    monkeypatch.setattr(ContentRenderer, "_add_video", rec)
    for url in (
        "https://youtu.be/dQw4w9WgXcQ",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com/shorts/dQw4w9WgXcQ",
    ):
        ContentRenderer.render(url, FakeWindow(), None)
    assert [c["url"] for c in rec.calls] == [
        "https://youtu.be/dQw4w9WgXcQ",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com/shorts/dQw4w9WgXcQ",
    ]
    for c in rec.calls:
        assert c["kwargs"].get("poster_url") == (
            "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg"
        )


def test_youtube_branch_without_id_keeps_plain_placeholder(monkeypatch):
    """_is_youtube matches but no id is extractable -> poster_url None."""
    _patch_escape(monkeypatch)
    rec = VideoRecorder()
    monkeypatch.setattr(ContentRenderer, "_add_video", rec)
    ContentRenderer.render("https://youtube.com/watch?v=short", FakeWindow(), None)
    assert rec.calls[0]["kwargs"].get("poster_url") is None


def test_non_youtube_video_gets_no_poster(monkeypatch):
    """Regression guard: the .mp4 video branch is untouched — no poster
    kwarg, so the existing LinkCard/classify path and plain video cards
    keep their current look."""
    _patch_escape(monkeypatch)
    rec = VideoRecorder()
    monkeypatch.setattr(ContentRenderer, "_add_video", rec)
    ContentRenderer.render("https://example.com/clip.mp4", FakeWindow(), None)
    assert rec.calls[0]["url"] == "https://example.com/clip.mp4"
    assert "poster_url" not in rec.calls[0]["kwargs"]


# --- poster wiring inside _add_video ---------------------------------------


def _fresh_picture(monkeypatch):
    """Gtk.Picture is a shared Mock under the conftest — swap in a factory
    returning a fresh Mock per construction so the poster widget under test
    is isolated."""
    made = []

    def factory(*a, **kw):
        m = Mock(name="Picture")
        made.append(m)
        return m

    monkeypatch.setattr(renderer_mod.Gtk, "Picture", factory, raising=False)
    return made


def test_poster_loads_via_thumb_class_path(monkeypatch):
    """Done-when vector: the poster goes through ImageLoader.load_thumb
    (the thumb-class _thumb_get path — SOCKS/proxy policy + 10 s timeout +
    512 KB cap, worker-pool async), with the poster URL; a successful
    texture lands on the picture, a None texture keeps the placeholder."""
    pictures = _fresh_picture(monkeypatch)
    loaded = []
    monkeypatch.setattr(
        renderer_mod.ImageLoader,
        "load_thumb",
        lambda url, cb: loaded.append((url, cb)),
        raising=False,
    )
    poster = "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg"
    ContentRenderer._add_video(
        Mock(), "https://youtu.be/dQw4w9WgXcQ", FakeWindow(), poster_url=poster
    )
    assert len(loaded) == 1, "poster must load exactly once via load_thumb"
    url, cb = loaded[0]
    assert url == poster
    # Success: the texture lands on the poster widget.
    texture = Mock(name="texture")
    cb(texture)
    assert pictures[0].set_paintable.call_count == 1
    pictures[0].set_paintable.assert_called_once_with(texture)
    # Failure keeps the placeholder: a None texture is ignored (no clobber).
    cb(None)
    assert pictures[0].set_paintable.call_count == 1


def test_no_poster_no_thumb_load(monkeypatch):
    """Plain video cards (no poster URL) never touch the thumb network path."""
    _fresh_picture(monkeypatch)
    loaded = []
    monkeypatch.setattr(
        renderer_mod.ImageLoader,
        "load_thumb",
        lambda url, cb: loaded.append((url, cb)),
        raising=False,
    )
    ContentRenderer._add_video(Mock(), "https://example.com/clip.mp4", FakeWindow())
    assert loaded == []


if __name__ == "__main__":
    import pytest

    sys.exit(pytest.main([__file__, "-v"]))