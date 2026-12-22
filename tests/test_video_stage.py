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
import time
import types
from types import SimpleNamespace
from unittest.mock import MagicMock

from gnostr.renderer import ContentRenderer, VideoPlayer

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
        self.child_transform = None
        self.opacity = 1.0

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

    def insert_child_after(self, child, sibling):
        idx = self.children.index(sibling) if sibling in self.children else -1
        self.children.insert(idx + 1, child)
        child.parent = self

    def set_translate(self, x, y):
        self.translate = (x, y)

    def set_opacity(self, o):
        self.opacity = o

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
    # time/Adw/GLib are module-level imports in video_stage.py; the ast
    # extraction skips imports, so the namespace must carry them (VID-S3
    # methods reference time.monotonic and Adw.Window).
    ns = {"Gtk": MagicMock(), "Adw": MagicMock(), "GLib": MagicMock(), "time": time}
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "VideoStage"
    )
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    nodes += [n for n in cls.body if isinstance(n, ast.FunctionDef)]
    for node in nodes:
        mod = ast.Module(body=[node], type_ignores=[])
        exec(compile(mod, path, "exec"), ns)
    return ns


class FakeRevealer:
    """Chrome revealer stand-in: reveal flag + allocation for hit tests."""

    def __init__(self, revealed=False, x=0, y=0, width=0, height=0):
        self.revealed = revealed
        self.alloc = SimpleNamespace(x=x, y=y, width=width, height=height)

    def set_reveal_child(self, v):
        self.revealed = v

    def get_reveal_child(self):
        return self.revealed

    def get_allocation(self):
        return (
            self.alloc
            if self.revealed
            else SimpleNamespace(x=0, y=0, width=0, height=0)
        )


class FakeButton:
    def __init__(self):
        self.icon = None
        self.visible = True

    def set_icon_name(self, name):
        self.icon = name

    def set_visible(self, v):
        self.visible = v


def _make_stage(ns):
    stage = SimpleNamespace(
        _staged_box=None,
        _original_parent=None,
        _saved_size=None,
        _on_exit=None,
        _on_toggle_play=None,
        visible=False,
    )
    stage.set_visible = lambda v: setattr(stage, "visible", v)
    # VID-S2: enter() pulls focus into the stage (Escape/back chrome).
    stage.set_can_focus = lambda v: None
    stage.grab_focus = lambda: None
    stage.content_slot = FakeBox("content_slot")
    # VID-S3 chrome state (mirrors __init__'s Phase-3 block)
    stage._staged_video = None
    stage._prev_state_cb = None
    stage._state_cb = None
    stage._position_row = None
    stage._detach_win = None
    stage._swipe_dy = 0.0
    stage._chrome_visible = True
    stage._chrome_timer = None
    stage._last_interaction = 0.0
    stage._top_revealer = FakeRevealer(True)
    stage._bottom_revealer = FakeRevealer(False)
    stage._bottom_holder = FakeBox("bottom_holder")
    stage.play_button = FakeButton()
    stage.detach_button = FakeButton()
    stage.remove = lambda *_a: None
    stage.get_root = lambda: None
    for name in (
        "enter",
        "exit",
        "is_staged",
        "staged_box",
        "staged_video",
        "_relax_for_stage",
        "_restore_for_card",
        "_request_close",
        "_park_position_row",
        "_unpark_position_row",
        "_wrap_state_cb",
        "_unwrap_state_cb",
        "_on_player_state",
        "_update_play_icon",
        "frame_tap",
        "_interact",
        "_reveal_chrome",
        "_hide_chrome",
        "_arm_chrome_timer",
        "_chrome_tick",
        "_disarm_chrome_timer",
        "_on_play_clicked",
        "_in_bar_zone",
        "_on_drag_begin",
        "_on_drag_update",
        "_on_drag_end",
        "set_detach_available",
        "detach",
        "_on_detach_close",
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


# --------------------------------------------------------------------------
# VID-S3: auto-hide chrome, swipe-down-to-close, position-row parking,
# detach window, state-cb wrap (ast-extracted VideoStage on fakes)
# --------------------------------------------------------------------------


def _enter_stage(ns, playing=True):
    """Stage a playing card; return (stage, video_box, video, card)."""
    stage = _make_stage(ns)
    video_box, video_area, video = _card_with_video()
    video._is_playing = playing
    card = FakeBox("card")
    card.root = object()
    card.append(video_box)
    stage.enter(video_box)
    return stage, video_box, video, card


def test_enter_reveals_chrome_and_arms_idle_timer():
    """A staged PLAYING video shows chrome and arms the 3 s idle fade."""
    ns = _stage_ns()
    stage, box, video, _ = _enter_stage(ns)
    assert stage._chrome_visible is True
    assert stage._top_revealer.revealed is True
    assert stage._chrome_timer is not None  # armed (mock source id)
    assert stage.play_button.icon == "media-playback-pause-symbolic"


def test_chrome_tick_fades_after_idle_keeps_when_paused():
    ns = _stage_ns()
    stage, box, video, _ = _enter_stage(ns)
    # fresh interaction -> keep chrome
    stage._last_interaction = time.monotonic()
    assert stage._chrome_tick() is True
    assert stage._chrome_visible is True
    # 3 s of no interaction while playing -> fade
    stage._last_interaction = time.monotonic() - 3.5
    assert stage._chrome_tick() is False
    assert stage._chrome_visible is False
    assert stage._top_revealer.revealed is False
    assert stage._chrome_timer is None
    # paused video: tick disarms but chrome stays up (controls wanted)
    video._is_playing = False
    stage._chrome_visible = True
    stage._chrome_timer = MagicMock()
    stage._last_interaction = time.monotonic() - 3.5
    assert stage._chrome_tick() is False
    assert stage._chrome_visible is True
    assert stage._chrome_timer is None


def test_frame_tap_reveals_hidden_chrome_without_toggling_play():
    ns = _stage_ns()
    stage, box, video, _ = _enter_stage(ns)
    stage._hide_chrome()
    assert stage._chrome_visible is False
    stage.frame_tap()
    assert stage._chrome_visible is True
    assert stage._top_revealer.revealed is True
    # frame tap must NOT touch the pipeline (play/pause lives on the chrome)
    assert video._pipeline.states == []


def test_play_button_toggles_and_resyncs_idle_timer():
    ns = _stage_ns()
    stage, box, video, _ = _enter_stage(ns)
    stage._on_toggle_play = lambda: video._pipeline.set_state("PAUSED")
    stage._on_play_clicked(None)
    assert video._pipeline.states == ["PAUSED"]


def test_state_cb_wrap_chains_prev_and_unwraps_on_exit():
    """VID-S2's idle-inhibit sync must keep firing through the stage wrap."""
    ns = _stage_ns()
    stage = _make_stage(ns)
    video_box, video_area, video = _card_with_video()
    calls = []
    prev = lambda: calls.append("sync")  # noqa: E731
    video._video_state_cb = prev
    card = FakeBox("card")
    card.root = object()
    card.append(video_box)
    stage.enter(video_box)
    assert video._video_state_cb is not prev
    video._video_state_cb()  # -> _on_player_state -> reveal + prev()
    assert calls == ["sync"]
    assert stage._chrome_visible is True
    stage.exit()
    assert video._video_state_cb is prev  # restored verbatim


def test_enter_parks_position_row_exit_unparks():
    """The seek row rides in the stage's bottom chrome while staged and
    returns to its exact slot (after video_area) on exit."""
    ns = _stage_ns()
    stage = _make_stage(ns)
    video_box, video_area, video = _card_with_video()
    pos_row = FakeBox("position_row")
    controls = FakeBox("controls")
    video_box.append(pos_row)
    video_box.append(controls)
    video._position_row = pos_row  # what _start_position_timer records
    card = FakeBox("card")
    card.root = object()
    card.append(video_box)

    stage.enter(video_box)
    assert pos_row.parent is stage._bottom_holder
    assert video_box.children == [video_area, controls]
    assert stage._bottom_revealer.revealed is True

    stage.exit()
    assert video_box.children == [video_area, pos_row, controls]
    assert pos_row.parent is video_box


def test_swipe_bar_zone_blocks_chrome_drags():
    ns = _stage_ns()
    stage, box, video, _ = _enter_stage(ns)
    stage._top_revealer.alloc = SimpleNamespace(x=0, y=0, width=800, height=48)
    assert stage._in_bar_zone(10, 10) is True  # on the revealed top bar
    assert stage._in_bar_zone(10, 300) is False  # on the frame

    rejected = []

    class G:
        def reject_sequence(self):
            rejected.append(True)

    stage._on_drag_begin(G(), 10, 10)
    assert rejected == [True]
    assert stage._swipe_dy == 0.0  # never engaged


def test_swipe_past_threshold_closes_below_snaps_back():
    ns = _stage_ns()
    stage, box, video, card = _enter_stage(ns)
    closed = []

    def on_exit():
        closed.append(True)
        stage.exit()

    stage._on_exit = on_exit

    # below threshold: fade preview then snap back
    stage._on_drag_update(None, 0, 40)
    assert box.opacity < 1.0
    stage._on_drag_end(None, 0, 40)
    assert box.opacity == 1.0
    assert closed == []
    assert stage.is_staged() is True

    # past threshold: the stage closes through the on_exit callback
    stage._on_drag_update(None, 0, 150)
    stage._on_drag_end(None, 0, 150)
    assert closed == [True]
    assert stage.is_staged() is False
    assert box.parent is card


def test_detach_reparents_to_window_close_restores():
    ns = _stage_ns()
    stage, box, video, card = _enter_stage(ns)
    assert stage.detach() is True
    assert box.parent is None  # moved out of content_slot (fake window)
    assert stage.visible is False  # stage hidden while the window hosts
    assert stage._detach_win is not None
    assert stage.is_staged() is True  # pin + inhibit stay held

    assert stage._on_detach_close() is False
    assert box.parent is stage.content_slot
    assert stage.visible is True
    assert stage._detach_win is None


def test_detach_button_visibility_gate():
    """The detach button is hidden by default (Phosh never sees it);
    main.py reveals it only on desktop display metrics."""
    src = open(os.path.join(_SRC, "ui", "video_stage.py"), encoding="utf-8").read()
    assert "detach_button.set_visible(False)" in src  # hidden at build time
    ns = _stage_ns()
    stage, box, video, _ = _enter_stage(ns)
    stage.set_detach_available(True)
    assert stage.detach_button.visible is True
    stage.set_detach_available(False)
    assert stage.detach_button.visible is False


def test_exit_while_detached_reattaches_first():
    ns = _stage_ns()
    stage, box, video, card = _enter_stage(ns)
    stage.detach()
    assert stage.exit() is True
    assert stage._detach_win is None
    assert box.parent is card  # back in the card, not the window
    assert stage.visible is False


# --------------------------------------------------------------------------
# VID-S3: renderer routing helpers (real VideoPlayer classmethods)
# --------------------------------------------------------------------------


def test_stage_toggle_play_routes_to_staged_video(monkeypatch):
    video_box, video_area, video = _card_with_video()
    video.get_parent = lambda: video_area
    toggled = []
    monkeypatch.setattr(
        VideoPlayer,
        "toggle_play",
        staticmethod(lambda va: toggled.append(va)),
    )
    stage = SimpleNamespace(staged_video=lambda: video)
    window = SimpleNamespace(video_stage=stage)
    VideoPlayer.stage_toggle_play(window)
    assert toggled == [video_area]
    VideoPlayer.stage_toggle_play(SimpleNamespace(video_stage=None))  # no-op


def test_stage_frame_tap_only_when_staged():
    video_box, video_area, video = _card_with_video()
    video._staged = True  # renderer pins the staged player
    taps = []
    stage = SimpleNamespace(
        is_staged=lambda: True,
        frame_tap=lambda: taps.append(True) or True,
    )
    window = SimpleNamespace(video_stage=stage)
    assert ContentRenderer.stage_frame_tap(window, video_area) is True
    assert taps == [True]
    assert (
        ContentRenderer.stage_frame_tap(SimpleNamespace(video_stage=None), video_area)
        is False
    )
    # unstaged video in a staged window (stale ref): tap falls through
    video._staged = False
    assert ContentRenderer.stage_frame_tap(window, video_area) is False


def test_is_staged_container_flag():
    video_box, video_area, video = _card_with_video()
    assert VideoPlayer.is_staged_container(video_area) is False
    video._staged = True
    assert VideoPlayer.is_staged_container(video_area) is True


# --------------------------------------------------------------------------
# VID-S3: source-level wiring guards
# --------------------------------------------------------------------------


def test_gif_expand_row_wired():
    """GIFs get an expand-only row (no seek/mute chrome) carrying the
    same expand button contract as videos."""
    src = open(os.path.join(_SRC, "renderer.py"), encoding="utf-8").read()
    assert "expand_row.append(expand_btn)" in src
    assert "video_box.append(expand_row)" in src


def test_main_wires_chrome_callbacks_and_detach_gate():
    src = open(os.path.join(_SRC, "main.py"), encoding="utf-8").read()
    assert "on_toggle_play=lambda: VideoPlayer.stage_toggle_play(self)" in src
    assert "set_detach_available(not is_phone)" in src
