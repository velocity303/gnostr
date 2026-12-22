"""VID-S2: OS fullscreen toggle + idle inhibit + Escape/back-nav interlock,
headless Tier-1.

Three harnesses, all house patterns (see test_video_stage.py, which this
file extends):
  * VideoPlayer wiring (stage_enter/stage_exit idle-inhibit sync, play/pause
    state callbacks, _evict_overflow_locked) runs against the REAL renderer
    methods — renderer.py imports fine under the conftest gi mocks.
  * VideoStage fullscreen button + key handlers are ast-extracted onto
    fakes — VideoStage subclasses Gtk.Overlay which the Mock-based gi
    cannot build (same pattern as test_video_stage.py).
  * MainWindow._sync_video_idle_inhibit is ast-extracted from main.py and
    bound to a fake self (house pattern: test_feed_freshness.py).

Acceptance mapping (strategy Phase 2 Tier-1):
  * fullscreen toggle   -> test_set_fullscreen_calls_window_and_swaps_icon
  * icon swap           -> same + test_fullscreen_click_toggles
  * exit un-fullscreens -> test_exit_unfullscreenstaged
  * Escape closes stage -> test_escape_closes_stage
  * back-nav interlock  -> test_alt_left_closes_stage (+ pass-through tests)
  * inhibit hold/release-> test_inhibit_held_when_staged_playing /
                          test_inhibit_released_when_paused_or_unstaged
  * cb wiring           -> test_stage_enter_wires_cb / test_stage_exit_clears_cb
  * real eviction path  -> test_evict_overflow_locks_skips_staged
"""

import ast
import os
import types
from types import SimpleNamespace
from unittest.mock import MagicMock

from gnostr.renderer import VideoPlayer, _video_state_changed

_SRC = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "gnostr")
)


# --------------------------------------------------------------------------
# fakes (same shapes as test_video_stage.py)
# --------------------------------------------------------------------------


class FakePipeline:
    def __init__(self):
        self.states = []

    def set_state(self, state):
        self.states.append(state)


class FakeVideo:
    _gnostr_video_widget = True

    def __init__(self, y=0, height=200, playing=True):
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


def setup_function(_):
    VideoPlayer._cache.clear()


def teardown_function(_):
    VideoPlayer._cache.clear()


def _card_with_video():
    video_box = FakeBox("video_box")
    video_area = FakeBox("video_area")
    video = FakeVideo()
    video_area.append(video)
    video_box.append(video_area)
    video_box.root = object()
    return video_box, video_area, video


# --------------------------------------------------------------------------
# renderer: idle-inhibit sync wiring on stage enter/exit (real methods)
# --------------------------------------------------------------------------


def _syncing_window():
    syncs = []
    stage = SimpleNamespace(
        _box=None,
        enter=lambda box: setattr(stage, "_box", box) or True,
        exit=lambda: setattr(stage, "_box", None) or True,
        is_staged=lambda: stage._box is not None,
        staged_video=lambda: None,
    )
    window = SimpleNamespace(
        video_stage=stage,
        _sync_video_idle_inhibit=lambda: syncs.append(1),
    )
    return window, syncs


def test_stage_enter_wires_cb_and_syncs_immediately():
    """VID-S2: expanding must attach the window's inhibit sync to the
    player AND run it once (expanding an already-playing video starts
    holding the inhibit right away, before any play/pause transition)."""
    video_box, video_area, video = _card_with_video()
    _install(video, "u1")
    window, syncs = _syncing_window()

    assert VideoPlayer.stage_enter(window, video_area) is True
    assert video._staged is True
    assert video._video_state_cb is window._sync_video_idle_inhibit
    assert len(syncs) >= 1


def test_stage_enter_without_sync_window_still_works():
    """Old fake windows (test_video_stage.py SimpleNamespace) have no
    _sync_video_idle_inhibit attr — enter must not require it."""
    video_box, video_area, video = _card_with_video()
    _install(video, "u1")
    stage = SimpleNamespace(
        enter=lambda box: True,
        is_staged=lambda: False,
    )
    window = SimpleNamespace(video_stage=stage)
    assert VideoPlayer.stage_enter(window, video_area) is True
    assert getattr(video, "_video_state_cb", None) is None


def test_stage_exit_clears_cb_and_syncs():
    video_box, video_area, video = _card_with_video()
    video._staged = True
    _install(video, "u1")
    window, syncs = _syncing_window()
    window.video_stage.staged_video = lambda: video
    VideoPlayer.stage_enter(window, video_area)
    syncs.clear()

    assert VideoPlayer.stage_exit(window) is True
    assert video._staged is False
    assert getattr(video, "_video_state_cb", None) is None
    assert len(syncs) == 1  # exit re-syncs so the inhibit is released


def test_stage_exit_clears_cb_even_on_raise():
    """Like the pin finally-guard: a raise inside exit() must not leak the
    state callback (a leaked cb keeps poking a dead window's inhibit)."""
    video_box, video_area, video = _card_with_video()
    video._staged = True
    video._video_state_cb = lambda: None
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
    assert getattr(video, "_video_state_cb", None) is None


# --------------------------------------------------------------------------
# renderer: play/pause transitions route through _video_state_changed
# --------------------------------------------------------------------------


def test_video_state_changed_invokes_cb():
    fired = []
    v = FakeVideo()
    v._video_state_cb = lambda: fired.append(1)
    _video_state_changed(v)
    assert fired == [1]


def test_video_state_changed_noop_without_cb():
    _video_state_changed(FakeVideo())  # must not raise


def test_video_state_changed_swallows_cb_errors():
    def boom():
        raise RuntimeError("inhibit sync blew up")

    v = FakeVideo()
    v._video_state_cb = boom
    _video_state_changed(v)  # must not raise into the play/pause path


def test_toggle_play_source_notifies_state_change():
    """toggle_play itself can't run headless (_find_video does
    isinstance(widget, Gtk.Widget) and the conftest gi mock is not a type),
    so pin the wiring at source level: the state-change notify fires after
    the play/pause branch."""
    src = open(os.path.join(_SRC, "renderer.py"), encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "VideoPlayer"
    )
    fn = next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "toggle_play"
    )
    calls = [
        n
        for n in ast.walk(fn)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == "_video_state_changed"
    ]
    assert len(calls) == 1


def test_pause_resume_viewport_helpers_notify():
    """The viewport sweep pauses/resumes too — staged players that reach
    these helpers must re-sync the inhibit, not silently flip state."""
    fired = []
    v = FakeVideo(playing=True)
    v._video_state_cb = lambda: fired.append(1)
    _pause = __import__(
        "gnostr.renderer", fromlist=["_pause_for_viewport"]
    )._pause_for_viewport
    _resume = __import__(
        "gnostr.renderer", fromlist=["_resume_if_viewport_paused"]
    )._resume_if_viewport_paused
    _pause(v)
    assert v._is_playing is False
    _resume(v)
    assert v._is_playing is True
    assert fired == [1, 1]


# --------------------------------------------------------------------------
# renderer: _evict_overflow_locked — extracted real eviction loop
# --------------------------------------------------------------------------


def test_evict_overflow_locked_skips_staged(monkeypatch):
    monkeypatch.setattr(VideoPlayer, "_CACHE_MAX", 2)
    staged = _install(FakeVideo(), "u1")
    staged._staged = True
    u2 = _install(FakeVideo(), "u2")
    _install(FakeVideo(), "u3")

    with VideoPlayer._lock:
        VideoPlayer._evict_overflow_locked()

    assert list(VideoPlayer._cache) == ["u1", "u3"]  # LRU u2 evicted, u1 pinned
    assert u2._pipeline is None  # evicted widget marked dead
    assert staged._pipeline is not None


def test_evict_overflow_locked_never_evicts_all_staged(monkeypatch):
    monkeypatch.setattr(VideoPlayer, "_CACHE_MAX", 1)
    for i in (1, 2, 3):
        v = _install(FakeVideo(), f"u{i}")
        v._staged = True
    with VideoPlayer._lock:
        VideoPlayer._evict_overflow_locked()
    assert len(VideoPlayer._cache) == 3  # nothing to evict — no exception, no pin break


def test_evict_overflow_locked_plain_lru_without_staged(monkeypatch):
    monkeypatch.setattr(VideoPlayer, "_CACHE_MAX", 1)
    u1 = _install(FakeVideo(), "u1")
    _install(FakeVideo(), "u2")
    with VideoPlayer._lock:
        VideoPlayer._evict_overflow_locked()
    assert list(VideoPlayer._cache) == ["u2"]
    assert u1._pipeline is None


# --------------------------------------------------------------------------
# VideoStage widget (ast-extracted; Gtk.Overlay is a Mock under conftest)
# --------------------------------------------------------------------------

KEY_ESCAPE = 0xFF1B
KEY_LEFT = 0xFF51
ALT_MASK = 0x8


def _stage_ns():
    path = os.path.join(_SRC, "ui", "video_stage.py")
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    gdk = MagicMock()
    gdk.KEY_Escape = KEY_ESCAPE
    gdk.KEY_Left = KEY_LEFT
    gdk.ModifierType.ALT_MASK = ALT_MASK
    ns = {"Gtk": MagicMock(), "Gdk": gdk}
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "VideoStage"
    )
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    nodes += [n for n in cls.body if isinstance(n, ast.FunctionDef)]
    for node in nodes:
        mod = ast.Module(body=[node], type_ignores=[])
        exec(compile(mod, path, "exec"), ns)
    return ns


class FakeButton:
    def __init__(self, icon):
        self.icon = icon
        self.tooltip = ""

    def set_icon_name(self, name):
        self.icon = name

    def set_tooltip_text(self, text):
        self.tooltip = text


class FakeWindow:
    def __init__(self):
        self.calls = []

    def fullscreen(self):
        self.calls.append("fullscreen")

    def unfullscreen(self):
        self.calls.append("unfullscreen")


class FakeRevealer:
    def __init__(self):
        self.revealed = False

    def set_child(self, child):
        self.child = child

    def get_child(self):
        return getattr(self, "child", None)

    def set_reveal_child(self, v):
        self.revealed = v

    def get_reveal_child(self):
        return self.revealed


def _make_stage(ns, win=None):
    stage = SimpleNamespace(
        _staged_box=None,
        _original_parent=None,
        _saved_size=None,
        _on_exit=None,
        _fullscreen=False,
        visible=False,
        # VID-S3 chrome state
        _chrome_visible=False,
        _chrome_timer=None,
        _last_interaction=0.0,
        _staged_video=None,
        _position_row=None,
        _state_cb=None,
        _prev_state_cb=None,
        _on_toggle_play=None,
        _detach_win=None,
    )
    stage.set_visible = lambda v: setattr(stage, "visible", v)
    stage.set_can_focus = lambda v: None
    stage.grab_focus = lambda: None
    stage.content_slot = FakeBox("content_slot")
    stage.fullscreen_button = FakeButton("view-fullscreen-symbolic")
    stage._top_revealer = FakeRevealer()
    stage._bottom_revealer = FakeRevealer()
    stage._bottom_holder = FakeBox("bottom_holder")
    stage.play_button = FakeButton("media-playback-start-symbolic")
    stage.close_button = FakeButton("window-close-symbolic")
    stage.detach_button = FakeButton("window-new-symbolic")
    stage.get_root = lambda: win
    for name in (
        "enter",
        "exit",
        "is_staged",
        "staged_video",
        "_relax_for_stage",
        "_restore_for_card",
        "_on_exit_clicked",
        "_request_close",
        "_stage_window",
        "_set_fullscreen",
        "_on_fullscreen_clicked",
        "_on_key_pressed",
        # VID-S3 chrome / swipe / detach
        "frame_tap",
        "_interact",
        "_reveal_chrome",
        "_hide_chrome",
        "_arm_chrome_timer",
        "_disarm_chrome_timer",
        "_chrome_tick",
        "_on_play_clicked",
        "_update_play_icon",
        "_wrap_state_cb",
        "_unwrap_state_cb",
        "_on_player_state",
        "_park_position_row",
        "_unpark_position_row",
        "_in_bar_zone",
        "_on_drag_begin",
        "_on_drag_update",
        "_on_drag_end",
    ):
        setattr(stage, name, types.MethodType(ns[name], stage))
    return stage


def _stage_with_card(ns, win=None):
    """Stage with a card already hosted (real enter() through FakeBox)."""
    stage = _make_stage(ns, win)
    video_box, _, _ = _card_with_video()
    card = FakeBox("card")
    card.root = object()
    card.append(video_box)
    stage.enter(video_box)
    return stage, video_box, card


def test_set_fullscreen_calls_window_and_swaps_icon():
    """Strategy §5: a real window.fullscreen() call, not a CSS pseudo-maximize,
    and the button icon swaps to view-restore-symbolic."""
    ns = _stage_ns()
    win = FakeWindow()
    stage = _make_stage(ns, win)

    assert stage._set_fullscreen(True) is True
    assert win.calls == ["fullscreen"]
    assert stage._fullscreen is True
    assert stage.fullscreen_button.icon == "view-restore-symbolic"

    assert stage._set_fullscreen(False) is True
    assert win.calls == ["fullscreen", "unfullscreen"]
    assert stage._fullscreen is False
    assert stage.fullscreen_button.icon == "view-fullscreen-symbolic"


def test_fullscreen_click_toggles():
    ns = _stage_ns()
    win = FakeWindow()
    stage = _make_stage(ns, win)
    stage._on_fullscreen_clicked(None)
    stage._on_fullscreen_clicked(None)
    assert win.calls == ["fullscreen", "unfullscreen"]
    assert stage._fullscreen is False


def test_fullscreen_without_window_is_noop():
    ns = _stage_ns()
    stage = _make_stage(ns, None)
    assert stage._set_fullscreen(True) is False
    assert stage._fullscreen is False
    assert stage.fullscreen_button.icon == "view-fullscreen-symbolic"


def test_stage_window_requires_fullscreen_capable_root():
    ns = _stage_ns()
    win = FakeWindow()
    stage = _make_stage(ns, win)
    assert stage._stage_window() is win
    stage.get_root = lambda: SimpleNamespace()  # no fullscreen attr
    assert stage._stage_window() is None


def test_exit_unfullscreens_staged_fullscreen():
    """Dropping out of the stage must never leave the window stuck
    fullscreened."""
    ns = _stage_ns()
    win = FakeWindow()
    stage, video_box, card = _stage_with_card(ns, win)
    stage._set_fullscreen(True)

    assert stage.exit() is True
    assert "unfullscreen" in win.calls
    assert stage._fullscreen is False
    assert stage.fullscreen_button.icon == "view-fullscreen-symbolic"


def test_escape_closes_stage():
    ns = _stage_ns()
    stage, _, _ = _stage_with_card(ns, FakeWindow())
    closed = []
    stage._on_exit = lambda: closed.append(1)

    assert stage._on_key_pressed(None, KEY_ESCAPE, 0, 0) is True
    assert closed == [1]  # routed through the exit-button callback


def test_alt_left_closes_stage_back_interlock():
    """PR #122 back contract: while the stage is visible, the desktop back
    gesture (Alt+Left) closes the stage — the feed page underneath is NOT
    popped (capture-phase handler returns True so NavigationView never sees
    the key)."""
    ns = _stage_ns()
    stage, _, _ = _stage_with_card(ns, FakeWindow())
    closed = []
    stage._on_exit = lambda: closed.append(1)

    assert stage._on_key_pressed(None, KEY_LEFT, 0, ALT_MASK) is True
    assert closed == [1]


def test_plain_left_and_other_keys_pass_through():
    ns = _stage_ns()
    stage, _, _ = _stage_with_card(ns, FakeWindow())
    closed = []
    stage._on_exit = lambda: closed.append(1)
    assert stage._on_key_pressed(None, KEY_LEFT, 0, 0) is False
    assert stage._on_key_pressed(None, 0x61, 0, 0) is False  # 'a'
    assert closed == []


def test_keys_ignored_when_nothing_staged():
    ns = _stage_ns()
    stage = _make_stage(ns, FakeWindow())
    closed = []
    stage._on_exit = lambda: closed.append(1)
    assert stage._on_key_pressed(None, KEY_ESCAPE, 0, 0) is False
    assert stage._on_key_pressed(None, KEY_LEFT, 0, ALT_MASK) is False
    assert closed == []


def test_request_close_falls_back_to_exit_without_callback():
    ns = _stage_ns()
    stage, video_box, card = _stage_with_card(ns, FakeWindow())
    stage._on_exit = None
    stage._request_close()
    assert stage.is_staged() is False
    assert video_box.parent is card


# --------------------------------------------------------------------------
# MainWindow._sync_video_idle_inhibit (ast-extracted from main.py)
# --------------------------------------------------------------------------


def _inhibit_ns():
    path = os.path.join(_SRC, "main.py")
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MainWindow"
    )
    fn = next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "_sync_video_idle_inhibit"
    )
    ns = {
        "Gtk": MagicMock(),
        "_vlog": lambda *a, **k: None,
        "getattr": getattr,
    }
    exec(compile(ast.Module(body=[fn], type_ignores=[]), path, "exec"), ns)
    return ns["_sync_video_idle_inhibit"]


class FakeApp:
    def __init__(self):
        self.inhibit_calls = []
        self.uninhibit_calls = []
        self._cookie = 0

    def inhibit(self, window, flags, reason):
        self.inhibit_calls.append((window, flags, reason))
        self._cookie += 1
        return self._cookie

    def uninhibit(self, cookie):
        # Real GTK4 binding (verified via GI introspection on GTK 4.20 and
        # the //51 runtime's 4.24): uninhibit(cookie:int) — the opaque token
        # inhibit() returned, NOT the window.
        self.uninhibit_calls.append(cookie)


def _self_with_stage(app, staged, video):
    stage = SimpleNamespace(
        is_staged=lambda: staged,
        staged_video=lambda: video,
    )
    return SimpleNamespace(
        get_application=lambda: app,
        video_stage=stage,
        _video_inhibit_held=False,
    )


def test_inhibit_held_when_staged_playing():
    sync = _inhibit_ns()
    app = FakeApp()
    video = FakeVideo(playing=True)
    s = _self_with_stage(app, True, video)
    sync(s)
    assert s._video_inhibit_held is True
    assert len(app.inhibit_calls) == 1
    win, flags, reason = app.inhibit_calls[0]
    assert reason == "video playing"
    assert flags is not None  # ApplicationInhibitFlags.IDLE via Gtk mock


def test_inhibit_idempotent_repeated_sync():
    sync = _inhibit_ns()
    app = FakeApp()
    video = FakeVideo(playing=True)
    s = _self_with_stage(app, True, video)
    sync(s)
    sync(s)
    sync(s)
    assert len(app.inhibit_calls) == 1  # held once, no double-inhibit
    assert app.uninhibit_calls == []


def test_inhibit_not_held_when_paused():
    sync = _inhibit_ns()
    app = FakeApp()
    video = FakeVideo(playing=False)
    s = _self_with_stage(app, True, video)
    sync(s)
    assert s._video_inhibit_held is False
    assert app.inhibit_calls == []


def test_inhibit_not_held_when_pipeline_gone():
    sync = _inhibit_ns()
    app = FakeApp()
    video = FakeVideo(playing=True)
    video._pipeline = None
    s = _self_with_stage(app, True, video)
    sync(s)
    assert s._video_inhibit_held is False


def test_inhibit_released_on_exit_or_pause():
    sync = _inhibit_ns()
    app = FakeApp()
    video = FakeVideo(playing=True)
    s = _self_with_stage(app, True, video)
    sync(s)
    assert s._video_inhibit_held is True
    video._is_playing = False
    sync(s)
    assert s._video_inhibit_held is False
    assert len(app.uninhibit_calls) == 1
    assert app.uninhibit_calls[0] == 1  # released with the inhibit token


def test_inhibit_release_noop_when_never_held():
    sync = _inhibit_ns()
    app = FakeApp()
    s = _self_with_stage(app, False, None)
    sync(s)
    assert app.uninhibit_calls == []


def test_inhibit_sync_survives_no_application():
    sync = _inhibit_ns()
    s = _self_with_stage(None, True, FakeVideo())
    sync(s)  # must not raise
    assert s._video_inhibit_held is False


# --------------------------------------------------------------------------
# source-level wiring guards
# --------------------------------------------------------------------------


def test_renderer_routes_all_play_pause_paths_through_state_changed():
    src = open(os.path.join(_SRC, "renderer.py"), encoding="utf-8").read()
    # the helper exists and is called from: viewport pause/resume, delivery
    # autoplay, gating release, toggle_play, and both buffering transitions
    assert src.count("_video_state_changed(video)") >= 7
    assert "video._video_state_cb = sync" in src
    assert "video._video_state_cb = None" in src


def test_deliver_uses_extracted_eviction_loop():
    src = open(os.path.join(_SRC, "renderer.py"), encoding="utf-8").read()
    assert "VideoPlayer._evict_overflow_locked()" in src
    assert "def _evict_overflow_locked" in src


def test_video_stage_has_capture_phase_key_controller_and_fullscreen_toggle():
    src = open(os.path.join(_SRC, "ui", "video_stage.py"), encoding="utf-8").read()
    assert "Gtk.EventControllerKey" in src
    assert "Gtk.PropagationPhase.CAPTURE" in src
    assert "Gdk.KEY_Escape" in src
    assert "Gdk.ModifierType.ALT_MASK" in src
    assert "win.fullscreen()" in src
    assert "win.unfullscreen()" in src
    assert "view-restore-symbolic" in src
    assert "view-fullscreen-symbolic" in src


def test_main_holds_idle_inhibit_with_correct_flags_and_reason():
    src = open(os.path.join(_SRC, "main.py"), encoding="utf-8").read()
    assert "Gtk.ApplicationInhibitFlags.IDLE" in src
    assert '"video playing"' in src
    # GTK4 binding: uninhibit takes the token inhibit() returned (verified
    # via GI introspection on the //51 runtime).
    assert "app.uninhibit(self._video_inhibit_token)" in src
    assert "self._video_inhibit_held = False" in src
