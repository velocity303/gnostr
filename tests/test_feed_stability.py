"""UX-STABILITY: live-feed stability — viewport + metrics gate.

Two user-visible failures drove this (Dec 2026):

1. Live posts auto-flushed at the top and pushed the posts being read
   down on every arrival. Contract now: live rows ALWAYS surface as the
   "N new posts" pill (main.py both live paths); the viewport only moves
   on an explicit pill tap (scroll to top) or an anchored near-top flush
   that keeps the topmost visible post exactly where it is.

2. Cards appeared with zero metrics that mutated seconds later because
   engagement (replies/reposts/reactions/zaps) arrived after first
   paint. Contract now: the flush is gated on a good-faith engagement
   fetch for the buffered ids — the flush is released when the REQ
   settles (all relays EOSE'd, 'backfill-done') or after
   METRICS_GATE_MS, whichever comes first. Posts appear once, populated.

Tier-1 headless: the real methods are AST-extracted from source and
bound onto recording fakes (house pattern, see test_feed_freshness).
"""

import ast
import json
import os
import time
import types
from types import SimpleNamespace

_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.normpath(os.path.join(_HERE, "..", "src", "gnostr"))
_MAIN_PATH = os.path.join(_SRC, "main.py")
_CLIENT_PATH = os.path.join(_SRC, "client.py")
_VIEW_PATH = os.path.join(_SRC, "ui", "feed_view.py")


def _extract(path, target, method_name, extra_ns=None):
    """Extract a real method from source without importing the module
    (same harness as test_feed_freshness)."""
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    fn = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == target:
            fn = next(
                (
                    n
                    for n in node.body
                    if isinstance(n, ast.FunctionDef) and n.name == method_name
                ),
                None,
            )
            break
    if fn is None:
        raise LookupError(f"{target}.{method_name} not found in {path}")
    ns = {
        "json": json,
        "time": time,
        "GLib": types.SimpleNamespace(
            idle_add=lambda fn, *a: fn(*a),
            timeout_add=lambda ms, fn, *a: 77,
            source_remove=lambda sid: None,
        ),
    }
    if extra_ns:
        ns.update(extra_ns)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), path, "exec"), ns)
    return ns[method_name]


# ---------------------------------------------------------------------------
# 1. live rows always buffer — never an auto-flush (main.py)
# ---------------------------------------------------------------------------


class _Model:
    def __init__(self):
        self.new_ids = []
        self.at_top = True

    def is_live(self, row):
        return True

    def prepend_new(self, rows):
        ids = [r["id"] for r in rows]
        self.new_ids.extend(ids)
        return ids


class _Source:
    def accepts(self, row):
        return True


def _main_self():
    model = _Model()
    buffered, flushed = [], []
    win = SimpleNamespace(
        feed_view=SimpleNamespace(
            feed_model=model,
            buffered_new=lambda ids: buffered.append(list(ids)),
            flush_new=lambda *a, **k: flushed.append(a),
        ),
        feed_source=_Source(),
    )
    method = _extract(_MAIN_PATH, "MainWindow", "_live_accept_prepend")
    method(win, [{"id": "a"}, {"id": "b"}])
    return model, buffered, flushed


def test_live_rows_always_buffer_even_at_top():
    model, buffered, flushed = _main_self()
    assert model.at_top is True  # even a reader parked at the newest post
    assert buffered == [["a", "b"]]
    assert flushed == []


# ---------------------------------------------------------------------------
# 2. client.request_engagement_fetch — targeted good-faith fetch
# ---------------------------------------------------------------------------


def _fetch(ids, sent_ok=True):
    calls = []
    self = SimpleNamespace(
        ENGAGEMENT_BACKFILL_IDS=64,
        ENGAGEMENT_BACKFILL_LIMIT=500,
        ENGAGEMENT_KINDS=[1, 6, 7, 9735],
        request_backfill=lambda sub_id, filters: (
            calls.append((sub_id, filters)) or sent_ok
        ),
    )
    method = _extract(_CLIENT_PATH, "NostrClient", "request_engagement_fetch")
    return method(self, ids), calls


def test_engagement_fetch_returns_sub_id_and_full_kinds():
    sub, calls = _fetch(["a", "b"])
    assert sub and sub.startswith("englive_")
    (sub_id, filters), = calls
    assert sub_id == sub
    assert filters["kinds"] == [1, 6, 7, 9735]  # replies/reposts/react/zaps
    assert filters["#e"] == ["a", "b"]


def test_engagement_fetch_throttled_returns_none():
    sub, calls = _fetch(["a"], sent_ok=False)
    assert sub is None
    assert len(calls) == 1  # attempted once; caller must not wait


def test_engagement_fetch_empty_returns_none():
    sub, calls = _fetch([])
    assert sub is None
    assert calls == []


# ---------------------------------------------------------------------------
# 3. the flush gate (feed_view)
# ---------------------------------------------------------------------------


class _Pill:
    def __init__(self):
        self.label = None
        self.visible = None

    def set_label(self, text):
        self.label = text

    def set_visible(self, v):
        self.visible = v


def _gate_view(fetch_result="englive_1"):
    """FeedView fake wired with the REAL gate methods."""
    state = {
        "flushes": [],
        "timers": [],
        "removed": [],
        "fetch_ids": None,
    }

    def timeout_add(ms, fn):
        state["timers"].append((ms, fn))
        return 77

    view = SimpleNamespace(
        METRICS_GATE_MS=2500,
        feed_model=SimpleNamespace(new_ids=["a", "b"]),
        main_window=SimpleNamespace(
            client=SimpleNamespace(
                request_engagement_fetch=lambda ids: state.update(
                    fetch_ids=list(ids)
                )
                or fetch_result
            )
        ),
        _pill=_Pill(),
        _gate_sub=None,
        _gate_timer=None,
        _gate_scroll_to_top=False,
        _backfill_inflight=None,
        _do_flush=lambda stt=False: state["flushes"].append(stt),
    )
    glib = types.SimpleNamespace(
        idle_add=lambda fn, *a: fn(*a),
        timeout_add=timeout_add,
        source_remove=lambda sid: state["removed"].append(sid),
    )
    for name in ("flush_new", "_gate_release", "_gate_timeout", "on_backfill_done"):
        setattr(
            view,
            name,
            _extract(_VIEW_PATH, "FeedView", name, {"GLib": glib}).__get__(view),
        )
    return view, state


def test_gate_arms_and_defers_the_flush():
    view, state = _gate_view()
    view.flush_new()
    assert state["fetch_ids"] == ["a", "b"]  # good-faith fetch went out
    assert state["flushes"] == []  # nothing shown yet
    assert view._pill.label == "Loading…"
    assert view._pill.visible is True
    assert state["timers"] and state["timers"][0][0] == 2500


def test_gate_releases_on_eose_settle():
    view, state = _gate_view()
    view.flush_new()
    view.on_backfill_done(None, "englive_1")
    assert state["flushes"] == [False]
    assert view._gate_sub is None
    assert state["removed"] == [77]  # timeout cancelled


def test_gate_timeout_flushes_anyway():
    view, state = _gate_view()
    view.flush_new()
    _, fn = state["timers"][0]
    assert fn() is False  # one-shot
    assert state["flushes"] == [False]
    assert view._gate_sub is None


def test_gate_throttled_flushes_immediately():
    view, state = _gate_view(fetch_result=None)
    view.flush_new()
    assert state["flushes"] == [False]  # effort attempted, no wait
    assert state["timers"] == []


def test_pill_tap_during_gate_sets_scroll_intent():
    view, state = _gate_view()
    view.flush_new()  # auto path (near-top) armed the gate
    view.flush_new(scroll_to_top=True)  # user taps the pill mid-gate
    assert state["flushes"] == []
    assert view._gate_scroll_to_top is True
    view.on_backfill_done(None, "englive_1")
    assert state["flushes"] == [True]  # honoured: jump to the new posts


def test_second_gate_request_while_waiting_is_ignored():
    view, state = _gate_view()
    view.flush_new()
    n_fetch = len(state["timers"])
    view.flush_new()  # no scroll intent change -> must not refetch/rearm
    assert len(state["timers"]) == n_fetch


# ---------------------------------------------------------------------------
# 4. source-level pins (behaviour the fakes cannot exercise headless)
# ---------------------------------------------------------------------------

_VIEW_SRC = open(_VIEW_PATH, encoding="utf-8").read()
_MAIN_SRC = open(_MAIN_PATH, encoding="utf-8").read()


def test_pill_click_jumps_to_new_posts():
    body = _VIEW_SRC.split("def on_pill_clicked(", 1)[1].split("def ", 1)[0]
    assert "flush_new(scroll_to_top=True)" in body


def test_do_flush_anchors_before_inserting():
    body = _VIEW_SRC.split("def _do_flush(", 1)[1].split("\n    def ", 1)[0]
    cap = body.index("_capture_anchor()")
    ins = body.index("m.flush_new_at_top()")
    assert cap < ins  # anchor captured BEFORE the prepend
    assert "self._scroll_to_top()" in body
    assert "self._apply_anchor(anchor)" in body


def test_hydration_reapplies_pending_anchor():
    body = _VIEW_SRC.split("def _hydrate_chunk(", 1)[1].split("\n    def ", 1)[0]
    assert "self._apply_anchor(self._pending_anchor)" in body


def test_end_feed_cancels_the_gate():
    body = _VIEW_SRC.split("def end_feed(", 1)[1].split("\n    def ", 1)[0]
    assert "self._gate_sub = None" in body
    assert "GLib.source_remove(self._gate_timer)" in body


def test_main_live_paths_never_call_flush_new():
    # Neither live ingest path may auto-flush anymore (pill only).
    recv = _MAIN_SRC.split("def on_event_received(", 1)[1].split("\n    def ", 1)[0]
    assert "flush_new" not in recv
    prep = _MAIN_SRC.split("def _live_accept_prepend(", 1)[1].split("\n    def ", 1)[0]
    assert "flush_new" not in prep
