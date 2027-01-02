"""Phone-form-factor window sizing (FLX1 blank-band fix).

detect_display_metrics() must maximize the window on narrow monitors:
phosh clamps the 950x700 default to a partial-height window, leaving a
blank band below the app (sidebar footer appeared mid-screen).

MainWindow is a Mock base under the conftest gi mocks, so the real method
is extracted from source via ast (house pattern, test_dm_ui_wiring.py).
"""
import ast
import os
import types
from unittest.mock import MagicMock, Mock

import pytest

from gnostr import vocab

_MAIN_PATH = os.path.normpath(
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "src", "gnostr", "main.py"
    )
)


def _detect_metrics_fn():
    src = open(_MAIN_PATH, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MainWindow"
    )
    fn = next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "detect_display_metrics"
    )
    code = compile(ast.Module(body=[fn], type_ignores=[]), _MAIN_PATH, "exec")
    ns = {}
    exec(code, ns)
    ns.setdefault("vocab", vocab)
    return ns["detect_display_metrics"]


def _fake_gdk(monitor_width, scale=2):
    geo = Mock()
    geo.width = monitor_width
    geo.height = 1206
    monitor = Mock()
    monitor.get_geometry.return_value = geo
    monitor.get_scale_factor.return_value = scale
    monitors = Mock()
    monitors.get_n_items.return_value = 1
    monitors.get_item.return_value = monitor
    display = Mock()
    display.get_monitors.return_value = monitors
    gdk = MagicMock()
    gdk.Display.get_default.return_value = display
    return gdk


def _self_stub(gdk):
    loader = MagicMock()
    loader.MAX_WIDTH = 800
    win = types.SimpleNamespace(maximize=Mock())
    win.detect_display_metrics = types.MethodType(_detect_metrics_fn(), win)
    return win, {"Gdk": gdk, "ImageLoader": loader}


def test_phone_monitor_maximizes_and_scales_images():
    gdk = _fake_gdk(540, scale=2)
    win, ns = _self_stub(gdk)
    ns["ImageLoader"].MAX_WIDTH = 800
    fn = _detect_metrics_fn()
    fn.__globals__["Gdk"] = gdk
    fn.__globals__["ImageLoader"] = ns["ImageLoader"]
    fn(win)
    win.maximize.assert_called_once()
    assert ns["ImageLoader"].MAX_WIDTH == 1080  # 540 * scale 2


def test_desktop_monitor_does_not_maximize():
    gdk = _fake_gdk(1920)
    win, ns = _self_stub(gdk)
    ns["ImageLoader"].MAX_WIDTH = 42
    fn = _detect_metrics_fn()
    fn.__globals__["Gdk"] = gdk
    fn.__globals__["ImageLoader"] = ns["ImageLoader"]
    fn(win)
    win.maximize.assert_not_called()
    assert ns["ImageLoader"].MAX_WIDTH == 800


def test_display_failure_falls_back_to_800():
    gdk = MagicMock()
    gdk.Display.get_default.side_effect = RuntimeError("no display")
    win, ns = _self_stub(gdk)
    ns["ImageLoader"].MAX_WIDTH = 42
    fn = _detect_metrics_fn()
    fn.__globals__["Gdk"] = gdk
    fn.__globals__["ImageLoader"] = ns["ImageLoader"]
    fn(win)
    win.maximize.assert_not_called()
    assert ns["ImageLoader"].MAX_WIDTH == 800


# ---------------------------------------------------------------------------
# RENDERER-MISC: the override must land on the attribute the renderer READS.
# ImageLoader used to define/read MAX_WIDHT (typo) while this method set
# MAX_WIDTH — a silently-created NEW attribute, so phone downscale never
# happened (textures stayed 800 px). These tests bind the REAL ImageLoader
# into the extracted method, closing the cross-module seam the MagicMock
# loader above could never see.
# ---------------------------------------------------------------------------


def _big_pix(w=1600, h=1200):
    return types.SimpleNamespace(get_width=lambda: w, get_height=lambda: h)


def test_no_max_widht_typo_remains():
    for name in ("renderer.py", "main.py"):
        path = os.path.join(os.path.dirname(_MAIN_PATH), name)
        with open(path, encoding="utf-8") as f:
            assert "MAX_WIDHT" not in f.read(), f"{name} still has MAX_WIDHT"


def test_phone_metrics_override_changes_inline_scale(monkeypatch):
    """Phone monitor (540 px @ scale 2) -> ImageLoader.MAX_WIDTH = 1080 ->
    the REAL _target_size must downscale a 1600x1200 image to 1080 wide."""
    from gnostr.renderer import ImageLoader

    # detect_display_metrics -> vocab.ensure_defaults sets the process-global
    # _FORM_FACTOR; record-and-restore so this test never leaks "mobile" into
    # later files (the friendly vocab variants render per form factor).
    monkeypatch.setattr(vocab, "_FORM_FACTOR", vocab.form_factor())
    monkeypatch.setattr(ImageLoader, "MAX_WIDTH", 800)
    gdk = _fake_gdk(540, scale=2)
    fn = _detect_metrics_fn()
    fn.__globals__["Gdk"] = gdk
    fn.__globals__["ImageLoader"] = ImageLoader
    win = types.SimpleNamespace(maximize=Mock())
    fn(win)
    assert ImageLoader.MAX_WIDTH == 1080
    assert ImageLoader._target_size(_big_pix(), None) == (1080, 810)


def test_max_width_override_changes_computed_scale(monkeypatch):
    """Direct seam: _target_size(None-size path) scales off MAX_WIDTH."""
    from gnostr.renderer import ImageLoader

    monkeypatch.setattr(ImageLoader, "MAX_WIDTH", 540)
    assert ImageLoader._target_size(_big_pix(), None) == (540, 405)
    monkeypatch.setattr(ImageLoader, "MAX_WIDTH", 800)
    assert ImageLoader._target_size(_big_pix(), None) == (800, 600)
    # smaller than the cap: never upscaled
    monkeypatch.setattr(ImageLoader, "MAX_WIDTH", 2000)
    assert ImageLoader._target_size(_big_pix(), None) == (1600, 1200)
