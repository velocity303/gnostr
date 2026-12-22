"""IMGZOOM Tier-1: fullscreen image viewer logic + wiring (headless).

ImageViewStage subclasses Gtk.Overlay which the Mock-based gi cannot build,
so widget wiring is pinned via AST extraction (house pattern, cf.
test_video_stage.py); the zoom/pan math is pure module-level functions and
imported for real. ImageLoader imports for real (no GTK base class), and
ScrollGate is GTK-free, so the swipe/cooldown guards run for real too.
"""

import ast
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gnostr.renderer import ImageLoader, _parse_image_view_cap
from gnostr.ui.image_stage import (
    MAX_SCALE,
    MIN_SCALE,
    clamp_scale,
    fit_size,
    pan_limit,
    zoom_about,
)
from gnostr.util.scroll_gate import ScrollGate

_SRC = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "gnostr")
)


def _extract(cls_name, fn_name, rel_path):
    """AST-extract a method from a source file, exec it, return (fn, ns)."""
    path = os.path.join(_SRC, rel_path)
    with open(path) as f:
        tree = ast.parse(f.read())
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == cls_name:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == fn_name:
                    item.decorator_list = []
                    mod = ast.Module(body=[item], type_ignores=[])
                    ast.fix_missing_locations(mod)
                    ns = {"__package__": "gnostr"}
                    exec(compile(mod, path, "exec"), ns)
                    return ns[fn_name], ns
    raise AssertionError(f"{cls_name}.{fn_name} not found in {rel_path}")


# ---------------------------------------------------------------------------
# viewer-size cap (mirrors the _MAX_VIDEO_WIDTH/HEIGHT philosophy)
# ---------------------------------------------------------------------------


def test_view_cap_default(monkeypatch):
    monkeypatch.delenv("GNOSTR_IMAGE_VIEW_CAP", raising=False)
    assert _parse_image_view_cap() == (2048, 2048)


def test_view_cap_env_override(monkeypatch):
    monkeypatch.setenv("GNOSTR_IMAGE_VIEW_CAP", "1600x1200")
    assert _parse_image_view_cap() == (1600, 1200)
    monkeypatch.setenv("GNOSTR_IMAGE_VIEW_CAP", "0x0")
    assert _parse_image_view_cap() == (0, 0)  # 0 disables the cap
    monkeypatch.setenv("GNOSTR_IMAGE_VIEW_CAP", "junk")
    assert _parse_image_view_cap() == (2048, 2048)  # invalid -> default


def test_full_target_size_downscales_never_upscales(monkeypatch):
    monkeypatch.setenv("GNOSTR_IMAGE_VIEW_CAP", "2048x2048")
    big = MagicMock()
    big.get_width.return_value = 4000
    big.get_height.return_value = 1000
    assert ImageLoader._full_target_size(big) == (2048, 512)
    small = MagicMock()
    small.get_width.return_value = 800
    small.get_height.return_value = 600
    assert ImageLoader._full_target_size(small) == (800, 600)


# ---------------------------------------------------------------------------
# cache policy: viewer texture must not shadow (or be shadowed by) inline
# ---------------------------------------------------------------------------


@pytest.fixture()
def clean_loader():
    ImageLoader._cache.clear()
    ImageLoader._ongoing.clear()
    yield
    ImageLoader._cache.clear()
    ImageLoader._ongoing.clear()


def test_full_and_inline_requests_are_separate(clean_loader, monkeypatch):
    submitted = []
    monkeypatch.setattr(
        ImageLoader._executor,
        "submit",
        lambda fn, *a, **k: submitted.append(a),
        raising=False,
    )
    hits = {"cap": [], "full": []}
    ImageLoader._request_image("http://x/a.jpg", hits["cap"].append)
    ImageLoader.load_full_image("http://x/a.jpg", hits["full"].append)
    # Dedup must NOT collapse cap vs full: two distinct fetches.
    assert len(submitted) == 2
    tex_full = MagicMock(name="tex_full")
    ImageLoader._notify_main_thread(
        ImageLoader._cache_key("http://x/a.jpg", True), tex_full
    )
    assert hits["full"] == [tex_full]
    assert hits["cap"] == []  # inline callback untouched by the full-res arrival
    key = ImageLoader._cache_key("http://x/a.jpg", True)
    assert ImageLoader._cache[key] is tex_full
    # A later viewer open is served from the full-res cache entry.
    later = []
    ImageLoader.load_full_image("http://x/a.jpg", later.append)
    assert later == [tex_full]
    assert len(submitted) == 2  # no refetch


def test_inline_cache_hit_still_works(clean_loader, monkeypatch):
    monkeypatch.setattr(
        ImageLoader._executor, "submit", lambda *a, **k: None, raising=False
    )
    tex = MagicMock()
    ImageLoader._cache[ImageLoader._cache_key("u", False)] = tex
    got = []
    ImageLoader._request_image("u", got.append)
    assert got == [tex]


# ---------------------------------------------------------------------------
# zoom / pan math (pure)
# ---------------------------------------------------------------------------


def test_clamp_scale_bounds():
    assert clamp_scale(0.2) == MIN_SCALE
    assert clamp_scale(99.0) == MAX_SCALE
    assert clamp_scale(2.0) == 2.0


def test_zoom_about_keeps_pinch_point_fixed():
    scale, pan = 2.0, 10.0
    point, center = 300.0, 270.0
    new_scale, new_pan = zoom_about(scale, pan, 1.5, point, center)
    assert new_scale == 3.0
    u_before = (point - center - pan) / scale
    u_after = (point - center - new_pan) / new_scale
    assert u_after == pytest.approx(u_before)


def test_zoom_about_clamps_at_bounds():
    s, _ = zoom_about(4.0, 0.0, 3.0, 100.0, 100.0)
    assert s == MAX_SCALE
    s, _ = zoom_about(1.5, 0.0, 0.1, 100.0, 100.0)
    assert s == MIN_SCALE


def test_fit_size_contains():
    assert fit_size(100, 50, 200, 200) == (200, 100)
    assert fit_size(50, 100, 200, 200) == (100, 200)
    assert fit_size(0, 10, 200, 200) == (0, 0)


def test_pan_limit_zero_when_fit():
    assert pan_limit(200, 200, 1.0) == 0.0
    assert pan_limit(400, 200, 1.0) == 100.0


# ---------------------------------------------------------------------------
# renderer wiring: _open_image_viewer guards
# ---------------------------------------------------------------------------


class FakeStage:
    def __init__(self, open=False):
        self._open = open
        self.entered = []

    def is_open(self):
        return self._open

    def enter(self, urls, index, author_pk=None):
        self.entered.append((urls, index, author_pk))
        self._open = True


def test_open_viewer_enters_stage():
    fn, _ = _extract("ContentRenderer", "_open_image_viewer", "renderer.py")
    stage = FakeStage()
    win = SimpleNamespace(image_stage=stage, scroll_gate=None)
    fn(win, ["a.jpg", "b.jpg"], 1, "pk", 10, 10)
    assert stage.entered == [(["a.jpg", "b.jpg"], 1, "pk")]


def test_open_viewer_noop_when_already_open():
    fn, _ = _extract("ContentRenderer", "_open_image_viewer", "renderer.py")
    stage = FakeStage(open=True)
    win = SimpleNamespace(image_stage=stage, scroll_gate=None)
    fn(win, ["a.jpg"], 0, None, 10, 10)
    assert stage.entered == []


def test_open_viewer_noop_without_stage():
    fn, _ = _extract("ContentRenderer", "_open_image_viewer", "renderer.py")
    win = SimpleNamespace(image_stage=None, scroll_gate=None)
    fn(win, ["a.jpg"], 0, None, 10, 10)  # must not raise


def test_open_viewer_swallows_swipe():
    """A release far from the press is a swipe, not a tap (issue #22 guard)."""
    fn, _ = _extract("ContentRenderer", "_open_image_viewer", "renderer.py")
    gate = ScrollGate()
    gate.note_press(10, 10)
    stage = FakeStage()
    win = SimpleNamespace(image_stage=stage, scroll_gate=gate)
    fn(win, ["a.jpg"], 0, None, 200, 10)
    assert stage.entered == []


def test_open_viewer_swallows_touch_cooldown():
    """A tap during the post-scroll glide is swallowed (issue #18 guard)."""
    fn, _ = _extract("ContentRenderer", "_open_image_viewer", "renderer.py")
    gate = ScrollGate()
    gate.mark_scroll(is_touch=True)
    stage = FakeStage()
    win = SimpleNamespace(image_stage=stage, scroll_gate=gate)
    fn(win, ["a.jpg"], 0, None, 10, 10)
    assert stage.entered == []


def test_open_viewer_wheel_cooldown_does_not_block():
    """A wheel scroll must not swallow a deliberate click (touch-only gate)."""
    fn, _ = _extract("ContentRenderer", "_open_image_viewer", "renderer.py")
    gate = ScrollGate()
    gate.mark_scroll(is_touch=False)
    stage = FakeStage()
    win = SimpleNamespace(image_stage=stage, scroll_gate=gate)
    fn(win, ["a.jpg"], 0, None, 10, 10)
    assert stage.entered == [(["a.jpg"], 0, None)]


# ---------------------------------------------------------------------------
# renderer wiring: _add_image attaches the claiming tap gesture
# ---------------------------------------------------------------------------


def test_add_image_attaches_claiming_gesture():
    fn, ns = _extract("ContentRenderer", "_add_image", "renderer.py")
    gtk = MagicMock()
    ns["Gtk"] = gtk
    ns["ImageLoader"] = MagicMock()
    ns["ContentRenderer"] = MagicMock()
    box = MagicMock()
    fn(box, "http://x/a.jpg", MagicMock(), None, ["http://x/a.jpg"], 0)
    gesture = gtk.GestureClick.return_value
    signals = [c.args[0] for c in gesture.connect.call_args_list]
    assert signals == ["pressed", "released"]
    gtk.Box.return_value.add_controller.assert_called_once_with(gesture)


def test_render_passes_gallery_and_index():
    """The viewer pages between ALL images of the post: render() pre-scans
    the link parts into image_urls and passes gallery + index per image."""
    with open(os.path.join(_SRC, "renderer.py")) as f:
        src = f.read()
    assert "gallery=image_urls" in src
    assert "index=image_urls.index(clean_part)" in src


def test_main_wires_image_stage():
    with open(os.path.join(_SRC, "main.py")) as f:
        src = f.read()
    assert "ImageViewStage" in src
    assert "add_overlay(self.image_stage)" in src
