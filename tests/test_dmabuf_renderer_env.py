"""
VID-DMABUF: devicetree-gated GSK_RENDERER override gate tests.

Card rule: a renderer override, if any, must be a devicetree-gated env,
never a global default. The gate fires ONLY when (1) GNOSTR_DEVICE_GSK names
a renderer, (2) /proc/device-tree/compatible matches purism,librem5, and (3)
the user has not set GSK_RENDERER themselves. Desktop and FLX1 (no match)
are no-ops EVEN with the env set — the gate can never be turned into a
global override from the environment alone. Nothing is baked in: no renderer
has clearly won on-device yet (the GL renderer never realized on the L5 —
see the evidence header in renderer.py), so the default behavior of every
device is unchanged.

Tier build + fallback-when-DMABuf-absent is covered by test_video_nv12_tier.py
(test_build_dmabuf_sink_bin_chain, test_fallback_rebuild_dmabuf_to_nv12);
this file covers the renderer-override gate only.
"""

import inspect
import os

import pytest

import gnostr.renderer as renderer

L5_COMPAT = "purism,librem5 freedesktop,imx8mq"
FLX1_COMPAT = "fux01,flx1 vendor,sm6115"
DESKTOP_COMPAT = ""


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv("GSK_RENDERER", raising=False)
    monkeypatch.delenv("GNOSTR_DEVICE_GSK", raising=False)


def _compat(monkeypatch, value):
    monkeypatch.setattr(renderer, "_device_tree_compatible", lambda: value)


def test_devicetree_absent_is_noop(monkeypatch):
    """Desktop/VM: no device tree at all -> gate never fires, env untouched."""
    _compat(monkeypatch, DESKTOP_COMPAT)
    monkeypatch.setenv("GNOSTR_DEVICE_GSK", "gl")
    assert renderer._apply_devicetree_gsk_renderer() is False
    assert "GSK_RENDERER" not in os.environ


def test_devicetree_unreadable_never_raises(monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("EPERM")

    monkeypatch.setattr("builtins.open", boom)
    assert renderer._device_tree_compatible() == ""
    assert renderer._librem5_devicetree_match() is False


def test_match_applies_renderer(monkeypatch):
    """L5 devicetree + GNOSTR_DEVICE_GSK=gl -> GSK_RENDERER=gl is applied."""
    _compat(monkeypatch, L5_COMPAT)
    monkeypatch.setenv("GNOSTR_DEVICE_GSK", "gl")
    assert renderer._apply_devicetree_gsk_renderer() is True
    assert os.environ["GSK_RENDERER"] == "gl"


def test_match_case_insensitive(monkeypatch):
    """compatible bytes are vendor-cased; the reader lowercases them."""
    _compat(monkeypatch, "PURISM,Librem5 other,board")
    monkeypatch.setenv("GNOSTR_DEVICE_GSK", "ngl")
    assert renderer._librem5_devicetree_match() is True
    assert renderer._apply_devicetree_gsk_renderer() is True
    assert os.environ["GSK_RENDERER"] == "ngl"


def test_foreign_devicetree_never_applies(monkeypatch):
    """FLX1-class tree (different vendor, no 'librem5') stays untouched even
    with GNOSTR_DEVICE_GSK set: the gate is devicetree-gated, not env-gated."""
    _compat(monkeypatch, FLX1_COMPAT)
    monkeypatch.setenv("GNOSTR_DEVICE_GSK", "gl")
    assert renderer._librem5_devicetree_match() is False
    assert renderer._apply_devicetree_gsk_renderer() is False
    assert "GSK_RENDERER" not in os.environ


def test_purism_without_librem5_never_applies(monkeypatch):
    """Vendor alone is not enough — both tokens must appear."""
    _compat(monkeypatch, "purism,otherboard,1")
    monkeypatch.setenv("GNOSTR_DEVICE_GSK", "gl")
    assert renderer._librem5_devicetree_match() is False
    assert renderer._apply_devicetree_gsk_renderer() is False


def test_user_gsk_renderer_wins(monkeypatch):
    """An explicit user/platform GSK_RENDERER is never overridden."""
    _compat(monkeypatch, L5_COMPAT)
    monkeypatch.setenv("GNOSTR_DEVICE_GSK", "gl")
    monkeypatch.setenv("GSK_RENDERER", "vulkan")
    assert renderer._apply_devicetree_gsk_renderer() is False
    assert os.environ["GSK_RENDERER"] == "vulkan"


def test_kill_switch_zero_is_noop(monkeypatch):
    """GNOSTR_DEVICE_GSK=0 disables the gate even on a matching L5."""
    _compat(monkeypatch, L5_COMPAT)
    monkeypatch.setenv("GNOSTR_DEVICE_GSK", "0")
    assert renderer._apply_devicetree_gsk_renderer() is False
    assert "GSK_RENDERER" not in os.environ


def test_nothing_is_baked_in(monkeypatch):
    """Default (GNOSTR_DEVICE_GSK unset): NO renderer is chosen — the card
    condition 'bake only if ngl clearly wins' is unmet on-device, so every
    device keeps the platform default."""
    _compat(monkeypatch, L5_COMPAT)
    assert renderer._apply_devicetree_gsk_renderer() is False
    assert "GSK_RENDERER" not in os.environ


def test_gate_wired_at_module_level():
    """Source guard (house pattern): renderer.py runs the gate once at import
    (before any window realizes, when GSK_RENDERER is consumed), the ONLY
    os.environ["GSK_RENDERER"] write in the module is inside the gated
    function, and that write sits behind the devicetree check."""
    src = inspect.getsource(renderer)
    calls = [
        line.strip()
        for line in src.splitlines()
        if line.strip() == "_apply_devicetree_gsk_renderer()"
    ]
    assert calls, "module-level gate call missing from renderer.py"
    assert (
        src.count('os.environ["GSK_RENDERER"] = ') == 1
    ), "exactly one GSK_RENDERER write, inside _apply_devicetree_gsk_renderer"
    gate_src = inspect.getsource(renderer._apply_devicetree_gsk_renderer)
    assert "_librem5_devicetree_match()" in gate_src
    # The devicetree check must gate the write: check precedes assignment.
    assert gate_src.index("_librem5_devicetree_match()") < gate_src.index(
        'os.environ["GSK_RENDERER"] = '
    )
