"""
MEDIA-PIPELINE-INJECTION: scheme gate + no-parse_launch builder contract.

A kind-0 ``picture`` URL is untrusted event content. These tests pin the two
defences in ``gnostr.renderer``:

1. ``_media_url_allowed`` rejects injection payloads (``!`` / whitespace),
   non-http(s) schemes, and ``file://`` paths outside the YouTube cache dir
   BEFORE any pipeline work happens.
2. ``VideoPlayer._build_pipeline`` never calls ``Gst.parse_launch`` —
   playbin3 is created via ``ElementFactory.make`` and the URI is set as a
   property (data, never parsed pipeline syntax).

Exploit shape from the audit (must never build a pipeline):
``https://x/a.mp4 ! videotestsrc num-buffers=1 ! filesink
location=/home/furios/.bashrc#.mp4`` — ``is_video_url`` passes it (path ends
``.mp4`` after the ``#``) and ``parse_launch`` would treat ``!`` as an
element-link.
"""

import sys
from unittest.mock import Mock, patch

import pytest

import gnostr.renderer as r

INJECTION = (
    "https://x/a.mp4 ! videotestsrc num-buffers=1 ! "
    "filesink location=/home/furios/.bashrc#.mp4"
)


@pytest.fixture
def mock_gst():
    """conftest's module-level Gst Mock, freshly reset for honest asserts."""
    gst = sys.modules["gi.repository.Gst"]
    gst.parse_launch.reset_mock()
    gst.ElementFactory.make.reset_mock()
    gst.ElementFactory.make.side_effect = None
    return gst


class TestSchemeGate:
    def test_https_allowed(self):
        assert r._media_url_allowed("https://example.com/a.mp4") is True

    def test_http_allowed(self):
        assert r._media_url_allowed("http://example.com/a.mp4") is True

    def test_injection_payload_rejected(self):
        assert r._media_url_allowed(INJECTION) is False

    def test_bang_rejected(self):
        assert r._media_url_allowed("https://x/a!b.mp4") is False

    def test_space_rejected(self):
        assert r._media_url_allowed("https://x/a b.mp4") is False

    def test_file_outside_cache_rejected(self, tmp_path, monkeypatch):
        monkeypatch.setattr(r, "_youtube_cache_dir", lambda: str(tmp_path / "cache"))
        assert r._media_url_allowed("file:///etc/passwd") is False
        assert r._media_url_allowed("file:///tmp/x.webm") is False

    def test_file_inside_cache_accepted(self, tmp_path, monkeypatch):
        cache = tmp_path / "cache"
        cache.mkdir()
        monkeypatch.setattr(r, "_youtube_cache_dir", lambda: str(cache))
        assert r._media_url_allowed(f"file://{cache}/vid.webm") is True

    def test_file_cache_escape_rejected(self, tmp_path, monkeypatch):
        cache = tmp_path / "cache"
        cache.mkdir()
        monkeypatch.setattr(r, "_youtube_cache_dir", lambda: str(cache))
        # .. traversal must resolve OUTSIDE the cache dir via realpath
        assert r._media_url_allowed(f"file://{cache}/../evil.webm") is False

    @pytest.mark.parametrize(
        "url",
        ["ftp://x/a.mp4", "data:text/plain,x", "/local/a.mp4", "", "not a url"],
    )
    def test_other_schemes_rejected(self, url):
        assert r._media_url_allowed(url) is False


class TestBuilderContract:
    def test_rejected_url_fails_before_pipeline_creation(self, mock_gst):
        """The gate fires inside _build_pipeline BEFORE any element is made;
        the raise flows into the existing video-error path."""
        with pytest.raises(ValueError):
            r.VideoPlayer._build_pipeline(INJECTION, None)
        mock_gst.ElementFactory.make.assert_not_called()
        mock_gst.parse_launch.assert_not_called()

    def test_file_etc_url_fails_before_pipeline_creation(self, mock_gst):
        with pytest.raises(ValueError):
            r.VideoPlayer._build_pipeline("file:///etc/passwd", None)
        mock_gst.ElementFactory.make.assert_not_called()

    def test_https_url_builds_playbin3_with_uri_property(self, mock_gst):
        """Positive path: playbin3 comes from the factory, the URI is set as
        a property, and parse_launch is never touched."""
        url = "https://example.com/a.mp4"
        fake_pipeline = Mock()
        mock_gst.ElementFactory.make.return_value = fake_pipeline

        r.VideoPlayer._build_pipeline(url, None)

        mock_gst.ElementFactory.make.assert_any_call("playbin3", None)
        fake_pipeline.set_property.assert_any_call("uri", url)
        mock_gst.parse_launch.assert_not_called()

    def test_rejected_url_delivers_none_via_existing_error_path(self, mock_gst):
        """End-to-end: a rejected picture URL reaches the callback as None
        (the existing video-error path) without building a pipeline."""
        cb = Mock()
        r.VideoPlayer._build_and_deliver(INJECTION, cb)
        cb.assert_called_once_with(None)
        mock_gst.ElementFactory.make.assert_not_called()
        mock_gst.parse_launch.assert_not_called()

    def test_renderer_source_has_no_dynamic_parse_launch(self):
        """AST guard: renderer.py must never call Gst.parse_launch again —
        every historical call site took a non-constant URL string."""
        import ast
        import inspect

        tree = ast.parse(inspect.getsource(r))
        offenders = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "parse_launch"
        ]
        assert offenders == [], f"Gst.parse_launch reappeared at {offenders}"