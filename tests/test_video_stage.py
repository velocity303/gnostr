"""VID-S1: VideoStage core (in-app expand overlay), headless Tier-1.

Two harnesses, both house patterns:
  * VideoPlayer pin-flag behaviour (scan_viewport / pause_all_playing /
    eviction skip, stage_enter/stage_exit bookkeeping) runs against the
    REAL renderer methods — renderer.py imports fine under the conftest
    gi mocks (same as test_video_viewport_pause.py).
  * VideoStage widget bookkeeping (enter/exit reparent, dead-parent
    fallback, sizing save/restore) is ast-extracted onto fakes — the
    class subclasses Gtk.Overlay which the Mock-based gi cannot build
    (same pattern as test_scroll_gate_wiring.py).

Acceptance mapping (strategy Phase 1 Tier-1):
  * pin-flag skips   -> test_scan_viewport_skips_staged /
                        test_pause_all_playing_skips_staged /
                        test_eviction_victim_skips_staged
  * bookkeeping      -> test_enter_reparents_and_records /
                        test_exit_restores_parent /
                        test_exit_dead_parent_fallback /
                        test_stage_exit_clears_pin_even_on_raise
  * LRU touch        -> test_stage_enter_pins_and_touches_lru
  * sizing item 8    -> test_enter_clears_size_request_exit_restores
"""

import ast
import os
import types
from types import SimpleNamespace
from unittest.mock import MagicMock

from gnostr.renderer import VideoPlayer

_SRC = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "gnostr")
)


# --------------------------------------------------------------------------
# fakes
# --------------------------------------------------------------------------


class FakePipeline:
    def __init__(self):
        self.states = []

    def set_state(self, state):
        self.states.append(state)


class FakeVideo:
    """Minimal stand-in for a live VideoPlayer widget in the cache."""

    _gnostr_video_widget = True

    def __init__(self, y, height=200, playing=True):
        self._pipeline = FakePipeline()
        self._is_playing = playing
        self._y = y
        self._height = height
        self._size_request = (-1, -1)
        self._content_fit = "FILL"

    def translate_coordinates(self, widget, x, y):
        return (0, self._y)

    def get_height(self):
        return self._height

    def get_size_request(self):
        return self._size_request

    def set_size_request(self, w, h):
        self._size_request = (w, h)

    def get_content_fit(self):
        return self._content_fit

    def set_content_fit(self, fit):
        self._content_fit = fit


class FakeBox:
    """Gtk.Box stand-in: children list + parent/root bookkeeping."""

    def __init__(self, name=""):
        self.name = name
        self.children = []
        self.parent = None
        self.root = None
        self.visible = False
        self.hexpand = False
        self.vexpand = False
        self.destroyed = False

    def get_parent(self):
        return self.parent

    def get_root(self):
        return self.root

    def get_first_child(self):
        return self.children[0] if self.children else None

    def remove(self, child):
        self.children.remove(child)
        child.parent = None

    def append(self, child):
        self.children.append(child)
        child.parent = self

    def set_visible(self, v):
        self.visible = v

    def set_hexpand(self, v):
        self.hexpand = v

    def set_vexpand(self, v):
        self.vexpand = v

    def destroy(self):
        self.destroyed = True

    def __iter__(self):
        return iter(list(self.children))


def _install(video, url):
    VideoPlayer._cache[url] = video
    return video


def _clear():
    VideoPlayer._cache.clear()


def setup_function(_):
    _clear()


def teardown_function(_):
    _clear()


# --------------------------------------------------------------------------
# pin-flag skips (real VideoPlayer classmethods)
# --------------------------------------------------------------------------


class FakeScrolled:
    def __init__(self, height=600):
        self._h = height

    def get_height(self):
        return self._h


def test_scan_viewport_skips_staged():
    """A staged player below the fold is NOT paused; its sibling is."""
    staged = _install(FakeVideo(y=1500), "u1")
    staged._staged = True
    sibling = _install(FakeVideo(y=1500), "u2")
    VideoPlayer.scan_viewport(FakeScrolled(600))
    assert staged._is_playing is True  # untouched
    assert staged._pipeline.states == []
    assert sibling._is_playing is False  # sweep still works normally


def test_pause_all_playing_skips_staged():
    staged = _install(FakeVideo(y=100), "u1")
    staged._staged = True
    sibling = _install(FakeVideo(y=100), "u2")
    VideoPlayer.pause_all_playing()
    assert staged._is_playing is True
    assert sibling._is_playing is False


def test_eviction_victim_skips_staged():
    """LRU order says u1, but u1 is staged -> victim is u2."""
    a = _install(FakeVideo(y=0), "u1")
    a._staged = True
    _install(FakeVideo(y=0), "u2")
    assert VideoPlayer._pick_eviction_victim() == "u2"


def test_eviction_victim_none_when_all_staged():
    a = _install(FakeVideo(y=0), "u1")
    a._staged = True
    assert VideoPlayer._pick_eviction_victim() is None


def test_cache_key_for_roundtrip():
    v = _install(FakeVideo(y=0), "u9")
    assert VideoPlayer._cache_key_for(v) == "u9"
    assert VideoPlayer._cache_key_for(FakeVideo(y=0)) is None


# --------------------------------------------------------------------------
# stage_enter / stage_exit (real VideoPlayer classmethods, fake window)
# --------------------------------------------------------------------------


def _card_with_video():
    """video_box -> video_area -> video, wired like _add_video."""
    video_box = FakeBox("video_box")
    video_area = FakeBox("video_area")
    video = FakeVideo(y=0)
    video_area.append(video)
    video_box.append(video_area)
    video_box.root = object()  # card attached to a window
    return video_box, video_area, video


def _fake_stage():
    calls = []
    stage = SimpleNamespace(_box=None)
    stage.enter = lambda box: calls.append(("enter", box)) or True
    stage.exit = lambda: calls.append(("exit", None)) or True
    stage.is_staged = lambda: stage._box is not None
    stage.staged_video = lambda: None
    stage.calls = calls
    return stage


def test_stage_enter_pins_and_touches_lru():
    video_box, video_area, video = _card_with_video()
    _install(video, "u1")
    _install(FakeVideo(y=0), "u2")
    # make u1 the LRU end so move_to_end is observable
    VideoPlayer._cache.move_to_end("u1", last=False)
    stage = _fake_stage()
    entered = []

    def enter(box):
        entered.append(box)
        return True

    stage.enter = enter
    window = SimpleNamespace(video_stage=stage)
    assert VideoPlayer.stage_enter(window, video_area) is True
    assert video._staged is True
    assert list(VideoPlayer._cache) == ["u2", "u1"]  # u1 touched to MRU
    assert entered == [video_box]


def test_stage_enter_noop_when_already_staged():
    video_box, video_area, video = _card_with_video()
    _install(video, "u1")
    stage = _fake_stage()
    stage._box = video_box  # pretend a card is already hosted
    window = SimpleNamespace(video_stage=stage)
    assert VideoPlayer.stage_enter(window, video_area) is False


def test_stage_enter_dead_pipeline_not_pinned():
    """A pipeline-less widget still moves, but must not gain the pin."""
    video_box, video_area, video = _card_with_video()
    video._pipeline = None
    _install(video, "u1")
    stage = _fake_stage()
    window = SimpleNamespace(video_stage=stage)
    assert VideoPlayer.stage_enter(window, video_area) is True
    assert not getattr(video, "_staged", False)


def test_stage_exit_clears_pin_even_on_raise():
    """_staged is cleared in a finally — a raise inside exit() must not
    leak the pin (a leaked pin makes the player immortal to the sweeps)."""
    video_box, video_area, video = _card_with_video()
    video._staged = True
    _install(video, "u1")

    def boom():
        raise RuntimeError("exit blew up")

    stage = SimpleNamespace(
        is_staged=lambda: True,
        staged_video=lambda: video,
        exit=boom,
    )
    window = SimpleNamespace(video_stage=stage)
    try:
        VideoPlayer.stage_exit(window)
    except RuntimeError:
        pass
    assert video._staged is False


def test_stage_exit_noop_without_stage():
    assert VideoPlayer.stage_exit(SimpleNamespace(video_stage=None)) is False
    stage = _fake_stage()  # is_staged() False
    assert VideoPlayer.stage_exit(SimpleNamespace(video_stage=stage)) is False


# --------------------------------------------------------------------------
# VideoStage widget (ast-extracted; Gtk.Overlay is a Mock under conftest)
# --------------------------------------------------------------------------


def _stage_ns():
    path = os.path.join(_SRC, "ui", "video_stage.py")
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    ns = {"Gtk": MagicMock()}
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "VideoStage"
    )
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    nodes += [n for n in cls.body if isinstance(n, ast.FunctionDef)]
    for node in nodes:
        mod = ast.Module(body=[node], type_ignores=[])
        exec(compile(mod, path, "exec"), ns)
    return ns


def _make_stage(ns):
    stage = SimpleNamespace(
        _staged_box=None,
        _original_parent=None,
        _saved_size=None,
        _on_exit=None,
        visible=False,
    )
    stage.set_visible = lambda v: setattr(stage, "visible", v)
    # VID-S2: enter() pulls focus into the stage (Escape/back chrome).
    stage.set_can_focus = lambda v: None
    stage.grab_focus = lambda: None
    stage.content_slot = FakeBox("content_slot")
    for name in (
        "enter",
        "exit",
        "is_staged",
        "staged_video",
        "_relax_for_stage",
        "_restore_for_card",
    ):
        setattr(stage, name, types.MethodType(ns[name], stage))
    return stage


def test_enter_reparents_and_records():
    ns = _stage_ns()
    stage = _make_stage(ns)
    video_box, video_area, video = _card_with_video()
    card = FakeBox("card")
    card.append(video_box)

    assert stage.enter(video_box) is True
    assert video_box.parent is stage.content_slot
    assert video_box not in card.children
    assert stage._staged_box is video_box
    assert stage._original_parent is card
    assert stage.is_staged() is True
    assert stage.staged_video() is video
    assert stage.visible is True
    assert video_box.hexpand is True and video_box.vexpand is True


def test_enter_twice_is_noop():
    ns = _stage_ns()
    stage = _make_stage(ns)
    video_box, _, _ = _card_with_video()
    card = FakeBox("card")
    card.append(video_box)
    assert stage.enter(video_box) is True
    assert stage.enter(video_box) is False


def test_exit_restores_parent():
    ns = _stage_ns()
    stage = _make_stage(ns)
    video_box, video_area, video = _card_with_video()
    card = FakeBox("card")
    card.root = object()
    card.append(video_box)
    stage.enter(video_box)

    assert stage.exit() is True
    assert video_box.parent is card
    assert card.children == [video_box]
    assert stage.is_staged() is False
    assert stage.visible is False
    assert video_box.hexpand is False and video_box.vexpand is False


def test_exit_dead_parent_fallback():
    """Card torn down while staged: box is dropped (not re-attached),
    stage hides, no exception. Pipeline-less box gets destroyed."""
    ns = _stage_ns()
    stage = _make_stage(ns)
    video_box, video_area, video = _card_with_video()
    card = FakeBox("card")
    card.append(video_box)
    stage.enter(video_box)
    # feed refresh tears the card out of the tree; pipeline already gone
    video._pipeline = None
    card.parent = None
    card.root = None

    assert stage.exit() is True  # must not raise
    assert video_box.parent is None
    assert card.children == []
    assert stage.visible is False
    assert video_box.destroyed is True  # pipeline already gone -> drop


def test_exit_dead_parent_keeps_live_pipeline():
    """Dead card but the pipeline is still PLAYING: the box is kept alive
    (no destroy) so the pipeline survives; the sweep pauses the orphan."""
    ns = _stage_ns()
    stage = _make_stage(ns)
    video_box, video_area, video = _card_with_video()
    card = FakeBox("card")
    card.append(video_box)
    stage.enter(video_box)
    card.parent = None
    card.root = None
    video._pipeline = FakePipeline()  # still alive

    assert stage.exit() is True
    assert video_box.destroyed is False


def test_enter_clears_size_request_exit_restores():
    """Strategy item 8: the caps-driven size_request is cleared for the
    stage (contain-fit) and restored verbatim on exit."""
    ns = _stage_ns()
    stage = _make_stage(ns)
    video_box, video_area, video = _card_with_video()
    video.set_size_request(640, 360)
    card = FakeBox("card")
    card.root = object()
    card.append(video_box)

    stage.enter(video_box)
    assert video.get_size_request() == (-1, -1)
    assert video.get_content_fit() == ns["Gtk"].ContentFit.CONTAIN

    stage.exit()
    assert video.get_size_request() == (640, 360)
    assert video.get_content_fit() == "FILL"


def test_exit_without_stage_returns_false():
    ns = _stage_ns()
    stage = _make_stage(ns)
    assert stage.exit() is False


# --------------------------------------------------------------------------
# source-level wiring guards
# --------------------------------------------------------------------------


def test_renderer_wires_expand_button_and_auto_enter():
    src = open(os.path.join(_SRC, "renderer.py"), encoding="utf-8").read()
    assert 'icon_name="view-fullscreen-symbolic"' in src
    assert "video_area._expand_btn = expand_btn" in src
    assert "expand_btn.set_visible(False)" in src
    # reveal + auto-enter on delivery
    assert 'getattr(container, "_expand_btn", None)' in src
    assert "container._pending_stage_enter = False" in src
    assert "VideoPlayer.stage_enter(window_ref, container)" in src


def test_main_wires_stage_under_toast_overlay():
    src = open(os.path.join(_SRC, "main.py"), encoding="utf-8").read()
    assert "self.stage_overlay.set_child(self._root_box)" in src
    assert "self.stage_overlay.add_overlay(self.video_stage)" in src
    # toasts must stay ABOVE the stage: toast overlay wraps the stage overlay
    assert "self.toast_overlay.set_child(self.stage_overlay)" in src
    assert ".video-stage-backdrop" in src
