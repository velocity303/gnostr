"""Position timer must STOP when the pipeline is gone (RENDERER-MISC).

GLib timeout semantics: a source callback returning True keeps firing.
_evict_overflow_locked sets old_video._pipeline = None on LRU eviction,
but update() used to return True for the dead pipeline — every evicted
video still referenced by a feed card kept a 500 ms timer ticking
forever (phone battery drain). The dead-pipeline case must return False
so GLib removes the source.

The other early-returns (pos_row/scale not found yet, pipeline not
PLAYING) must KEEP returning True: a staged row may gain its seek row
later, and a paused pipeline is expected to resume.

VideoPlayer subclasses Gtk.Box which the Mock-based gi cannot build, so
the real method is extracted from source via ast (house pattern,
cf. test_image_stage.py) and driven with a fake GLib that captures the
timeout callback instead of registering it.
"""

import ast
import os
import types

_SRC = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "gnostr")
)


def _extract_timer_fn():
    """AST-extract VideoPlayer._start_position_timer with a capturing GLib."""

    class _FakeGLib:
        def __init__(self):
            self.timeouts = []  # [(ms, callback)]

        def timeout_add(self, ms, cb):
            self.timeouts.append((ms, cb))
            return 1

    path = os.path.join(_SRC, "renderer.py")
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "VideoPlayer"
    )
    fn_node = next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "_start_position_timer"
    )
    fn_node.decorator_list = []  # @staticmethod -> plain function
    mod = ast.Module(body=[fn_node], type_ignores=[])
    ast.fix_missing_locations(mod)
    glib = _FakeGLib()
    ns = {"__package__": "gnostr", "GLib": glib}
    exec(compile(mod, path, "exec"), ns)
    return ns["_start_position_timer"], glib


def _dead_video():
    # get_parent() -> None: _locate_row finds no card row (irrelevant here —
    # the pipeline check short-circuits first).
    container = types.SimpleNamespace(get_parent=lambda: None)
    video = types.SimpleNamespace(_pipeline=None, _position_row=None)
    return container, video


def test_dead_pipeline_stops_the_source():
    """Evicted video (_pipeline=None): update() must return False so GLib
    removes the 500 ms source instead of spinning forever."""
    start, glib = _extract_timer_fn()
    container, video = _dead_video()
    start(container, video)
    assert len(glib.timeouts) == 1
    ms, update = glib.timeouts[0]
    assert ms == 500
    assert update() is False


def test_live_pipeline_keeps_ticking():
    """Alive pipeline, seek row not located yet (staged/parked row): the
    tick must KEEP the source (True) — the row may appear later and a
    paused pipeline is expected to resume. Only the dead pipeline stops."""
    start, glib = _extract_timer_fn()
    container = types.SimpleNamespace(get_parent=lambda: None)
    video = types.SimpleNamespace(_pipeline=object(), _position_row=None)
    start(container, video)
    assert len(glib.timeouts) == 1
    _, update = glib.timeouts[0]
    assert update() is True
