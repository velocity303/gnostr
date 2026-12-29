"""FEED-WHEEL (t_c27b1038): sliding-window feed, no full-clear on scroll.

Wheel-style navigation contract:
  * scrolling down NEVER clears the viewport — the older page appends
    below the viewport (viewport stays put by construction) and the top
    expires incrementally off-screen (<= page_size per step);
  * scrolling back up re-pulls the evicted page via load_newer and the
    posts seen a page ago are still in the window (overlap preserved);
  * neither direction may call the full _sync_window rebuild — that is
    the "refresh flash" this card removes;
  * the VID-FLX1-FREEZE chunked-hydration budget stays intact (a page of
    12 builds at most HYDRATE_BATCH widgets inline, the rest on idle
    ticks);
  * bandwidth: small page REQs (page_size=12), never a whole-window query.

Harness style: house ast-extract pattern (cf. test_flx2_stall_fixes.py)
— the REAL FeedView methods run against a geometry-aware fake box /
adjustment, over the REAL GTK-free FeedModel with a fake page source.
The fake viewport maps a widget to y = index * H, so anchor capture and
correction are checked against real arithmetic, not mocks.
"""

import ast
import sys
import time
import types
from pathlib import Path

REPO = Path(__file__).parent.parent
SRC = REPO / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from gnostr.service.feed_model import FeedModel  # noqa: E402

FEED_VIEW_PY = SRC / "gnostr" / "ui" / "feed_view.py"

H = 100.0  # fake widget height
VIEWPORT = 600.0  # fake viewport height (6 widgets)
PAGE = 12
WINDOW = 150


# --------------------------------------------------------------------- harness
def _extract_methods(glib):
    """Compile the FeedView methods under test into one shared namespace.

    Module-level constants referenced by the bodies are exec'd from the
    file first (house rule: collect bare ast.Name deps); GLib/time are
    injected so idle_add is recorded and hydration ticks are instant.
    """
    src = FEED_VIEW_PY.read_text()
    tree = ast.parse(src)
    ns = {"__name__": "feed_wheel_harness", "__package__": "gnostr"}
    wanted = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id in wanted:
                    exec(
                        compile(
                            ast.Module(body=[node], type_ignores=[]),
                            str(FEED_VIEW_PY),
                            "exec",
                        ),
                        ns,
                    )
    ns["GLib"] = glib
    # instant clock: hydration ticks never trip the adaptive shrink
    ns["time"] = types.SimpleNamespace(monotonic=lambda: 0.0)
    names = [
        "_on_near_bottom",
        "_on_near_top",
        "_try_incremental_sync",
        "_apply_scroll_delta",
        "_hydrate_added",
        "_place_in_box",
        "_box_children",
        "_update_chrome",
        "_hydrate_chunk",
        "_capture_anchor",
        "_apply_anchor",
        "_do_apply_anchor",
        "_topmost_visible_id",
        "_content_y",
    ]
    funcs = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef) and sub.name in names:
                    funcs.setdefault(sub.name, sub)
    missing = set(names) - set(funcs)
    assert not missing, f"methods not found: {missing}"
    out = {}
    for name in names:
        local = dict(ns)
        exec(
            compile(
                ast.Module(body=[funcs[name]], type_ignores=[]),
                str(FEED_VIEW_PY),
                "exec",
            ),
            local,
        )
        out[name] = local[name]
    return out


class FakeGLib:
    def __init__(self):
        self.idle = []

    def idle_add(self, fn, *args):
        self.idle.append((fn, args))

    def flush(self, limit=100):
        n = 0
        while self.idle and n < limit:
            fn, args = self.idle.pop(0)
            if fn(*args) is True:
                self.idle.append((fn, args))
            n += 1


class FakeWidget:
    def __init__(self, event_id):
        self.event_id = event_id
        self.parent = None
        self.box = None

    def get_parent(self):
        return self.parent

    def get_visible(self):
        return True

    def set_visible(self, v):
        self.visible = v

    def get_next_sibling(self):
        if self.box is None or self.parent is None:
            return None
        i = self.box.children.index(self)
        return self.box.children[i + 1] if i + 1 < len(self.box.children) else None


class FakeBox:
    """Gtk.Box stand-in: real parent bookkeeping + insert_child_after."""

    def __init__(self):
        self.children = []
        self.removes = 0

    def append(self, w):
        assert w.parent is None, "gtk_box_append: child already has a parent"
        w.parent = self
        w.box = self
        self.children.append(w)

    def insert_child_after(self, w, prev):
        assert w.parent is None, "insert_child_after: child already has a parent"
        i = 0 if prev is None else self.children.index(prev) + 1
        self.children.insert(i, w)
        w.parent = self
        w.box = self

    def remove(self, w):
        self.children.remove(w)
        w.parent = None
        w.box = None
        self.removes += 1

    def get_first_child(self):
        return self.children[0] if self.children else None


class FakeVadj:
    def __init__(self, box):
        self.box = box
        self._value = 0.0
        self.sets = []

    def get_value(self):
        return self._value

    def set_value(self, v):
        self._value = float(v)
        self.sets.append(self._value)

    def get_upper(self):
        return len(self.box.children) * H

    def get_page_size(self):
        return VIEWPORT


class FakeViewport:
    def __init__(self, box):
        self.box = box

    def translate_coordinates(self, child, _x, _y):
        if child in self.box.children:
            return (0.0, float(self.box.children.index(child)) * H)
        return None


def make_rows(n):
    # newest first: e000 is the newest post
    return [
        {
            "id": f"e{i:03d}",
            "created_at": 1_000_000 - i,
            "pubkey": f"pk{i % 7}",
            "content": f"post {i}",
            "tags": [],
        }
        for i in range(n)
    ]


class FakeSource:
    """FeedSource stand-in over an in-memory newest-first row list."""

    def __init__(self, rows):
        self.rows = rows
        self.calls = 0
        self.limits = []

    def page(self, limit, before=None, after=None):
        self.calls += 1
        self.limits.append(limit)
        rows = self.rows
        if before is not None:
            rows = [r for r in rows if (r["created_at"], r["id"]) < tuple(before)]
            return rows[:limit]
        if after is not None:
            # after-direction pages the rows IMMEDIATELY newer than the
            # cursor (a real source orders ASC for this leg): the 12
            # closest to the cursor, still newest-first.
            newer = [r for r in rows if (r["created_at"], r["id"]) > tuple(after)]
            return newer[-limit:] if len(newer) > limit else newer
        return rows[:limit]


class FakeDb:
    def __init__(self, rows_by_id):
        self.rows = rows_by_id

    def get_events_by_ids(self, eids):
        return {e: self.rows[e] for e in eids if e in self.rows}

    def get_profiles_bulk(self, pks):
        return {p: {"display_name": p} for p in pks}


class FakeMW:
    def __init__(self, rows_by_id):
        self.db = FakeDb(rows_by_id)
        self.event_widgets = {}
        self.built = []

    def make_post_widget(self, eid, event=None, profiles=None):
        self.built.append(eid)
        self.event_widgets[eid] = FakeWidget(eid)


def make_view(m, rows):
    glib = FakeGLib()
    methods = _extract_methods(glib)
    rows_by_id = {r["id"]: r for r in rows}
    box = FakeBox()
    sentinel = FakeWidget("__sentinel__")
    view = types.SimpleNamespace(
        feed_model=m,
        main_window=FakeMW(rows_by_id),
        posts_box=box,
        _sentinel=sentinel,
        _pill=types.SimpleNamespace(
            set_label=lambda s: None, set_visible=lambda v: None
        ),
        _vadj=FakeVadj(box),
        _scrolled=types.SimpleNamespace(get_first_child=lambda: FakeViewport(box)),
        _syncing=False,
        _pending_anchor=None,
        _hydrate_gen=0,
        _hydrate_batch=6,
        HYDRATE_BATCH=6,
        TICK_BUDGET_S=0.050,
        _loading_older=False,
        _glib=glib,
        # spies / stubs (not under test here)
        _sync_window=lambda **k: view_spies["sync_window"].__setitem__(
            "n", view_spies["sync_window"]["n"] + 1
        ),
        _restore_anchor=lambda eid: None,
        _begin_backfill=lambda: view_spies["backfill"].__setitem__(
            "n", view_spies["backfill"]["n"] + 1
        ),
        flush_new=lambda: None,
        _maybe_continue_bottom=lambda: None,
        _maybe_continue_top=lambda: None,
        _maybe_engagement_backfill=lambda ids: None,
    )
    view_spies = {"sync_window": {"n": 0}, "backfill": {"n": 0}}
    for name, fn in methods.items():
        setattr(view, name, fn.__get__(view))
    view.spies = view_spies
    return view


def seed_box(view, m):
    """Box state right after a full sync of the first page."""
    for eid in m.event_ids:
        view.main_window.make_post_widget(eid)
        view.posts_box.append(view.main_window.event_widgets[eid])
    view.posts_box.append(view._sentinel)


def box_ids(view):
    return [eid for eid, _ in view._box_children()]


def scroll_to_bottom(view):
    v = view._vadj
    v.set_value(max(0.0, v.get_upper() - v.get_page_size()))
    view._on_near_bottom()
    view._glib.flush()


def new_model(rows):
    return FeedModel(
        "owner", None, page_size=PAGE, max_window=WINDOW, source=FakeSource(rows)
    )


# ------------------------------------------------------------------- tests
def test_scroll_down_appends_never_rebuilds():
    """300-event feed, page 12 / window 150: every near-bottom page is an
    incremental append; the box is never cleared and _sync_window never
    runs; top eviction is <= page_size and only once the window is full."""
    rows = make_rows(300)
    m = new_model(rows)
    view = make_view(m, rows)
    m.load_first()
    seed_box(view, m)
    assert box_ids(view) == list(m.event_ids)

    steps = 0
    while not m.exhausted and steps < 40:
        v = view._vadj
        v.set_value(max(0.0, v.get_upper() - v.get_page_size()))
        before = view._box_children()
        top_idx = int(v.get_value() / H)
        top_w = before[min(top_idx, len(before) - 1)][1]
        removes_before = view.posts_box.removes
        view._on_near_bottom()
        view._glib.flush()
        steps += 1
        after = view._box_children()
        assert view.spies["sync_window"]["n"] == 0, "full rebuild on append path!"
        assert len(after) <= WINDOW, "window cap exceeded"
        assert view.posts_box.removes - removes_before <= PAGE
        # delta invariant: the box is the old box minus a head slice of
        # <= page_size (off-screen eviction), plus the new page at the
        # tail. The first overflow step evicts < page_size (144+12>150
        # evicts 6); later steps evict a full page.
        aids = {e for e, _ in after}
        k = sum(1 for e, _ in before if e not in aids)
        assert k <= PAGE
        assert [e for e, _ in after] == [e for e, _ in before[k:]] + [
            e for e, _ in after[len(before) - k :]
        ]
        # viewport content unchanged: the widget at the viewport top
        # before the page is still at the viewport top after it.
        idx_after = int(round(view._vadj.get_value() / H))
        assert after[idx_after][1] is top_w
    assert m.exhausted
    # bandwidth: every REQ is one small page (never a whole-window query)
    assert all(lim == PAGE for lim in m.source.limits)


def test_scroll_up_repulls_without_rebuild():
    """After paging to end-of-DB, scrolling back up re-pulls the evicted
    page incrementally: overlap preserved, previously-seen ids still in
    the window, viewport anchored, no full rebuild."""
    rows = make_rows(300)
    m = new_model(rows)
    view = make_view(m, rows)
    m.load_first()
    seed_box(view, m)
    last_evicted = []
    while not m.exhausted:
        before = view._box_children()
        scroll_to_bottom(view)
        aids = {e for e, _ in view._box_children()}
        ev = [e for e, _ in before if e not in aids]
        if ev:
            last_evicted = ev
    assert last_evicted, "window never filled — eviction path untested"

    assert m.can_load_newer()
    view._vadj.set_value(0.0)  # user scrolls back to the top
    before = view._box_children()
    top_w = before[0][1]
    seen = {e for e, _ in before}
    view._on_near_top()
    view._glib.flush()
    after = view._box_children()

    assert view.spies["sync_window"]["n"] == 0, "full rebuild on prepend path!"
    assert len(after) == WINDOW
    # overlap preserved: everything but the evicted tail page kept order
    assert [e for e, _ in after[PAGE:]] == [e for e, _ in before[:-PAGE]]
    # the re-pulled page is exactly what was evicted one page ago
    assert [e for e, _ in after[:PAGE]] == last_evicted
    # posts seen a page ago are still in the window
    assert seen & {e for e, _ in after}
    # viewport anchored: the widget at the top before the prepend is
    # still at the top after the zero-movement correction (12*H below 0)
    assert view._vadj.get_value() == PAGE * H
    assert after[PAGE][1] is top_w


def test_delta_hydration_keeps_chunk_budget():
    """VID-FLX1-FREEZE: a page of 12 builds at most HYDRATE_BATCH (6)
    widgets inline; the rest stream in on idle ticks."""
    rows = make_rows(60)
    m = new_model(rows)
    view = make_view(m, rows)
    m.load_first()
    seed_box(view, m)
    built0 = len(view.main_window.built)
    v = view._vadj
    v.set_value(max(0.0, v.get_upper() - v.get_page_size()))
    view._on_near_bottom()
    # inline budget only: 6 of the 12 delta widgets built so far
    assert len(view.main_window.built) - built0 == 6
    assert len(view._glib.idle) == 1  # remainder scheduled on idle
    view._glib.flush()
    assert len(view.main_window.built) - built0 == 12
    assert box_ids(view) == list(m.event_ids)
    assert view._hydrate_batch <= view.HYDRATE_BATCH  # budget unchanged


def test_non_delta_divergence_falls_back_to_full_rebuild():
    """If the box diverges from the window in a non-delta shape (a hole),
    the incremental path declines and the full rebuild still runs."""
    rows = make_rows(60)
    m = new_model(rows)
    view = make_view(m, rows)
    m.load_first()
    seed_box(view, m)
    # punch a hole in the middle of the box (not a head/tail delta)
    holed = view.posts_box.children[5]
    view.posts_box.remove(holed)
    view.main_window.event_widgets.pop(holed.event_id)
    scroll_to_bottom(view)
    assert view.spies["sync_window"]["n"] == 1


def test_feed_knobs_decoupled():
    """page_size (trickle) decoupled from max_window (buffer): a page
    must stay far below the window so eviction is always off-screen."""
    src = FEED_VIEW_PY.read_text()
    assert "page_size=12" in src
    assert "max_window=150" in src


def test_pure_append_leaves_scroll_value_untouched():
    """Bottom-append grows content BELOW the viewport: the adjustment
    value must not move at all (no anchor dance needed)."""
    rows = make_rows(60)
    m = new_model(rows)
    view = make_view(m, rows)
    m.load_first()
    seed_box(view, m)
    v = view._vadj
    v.set_value(300.0)  # mid-feed; the handler pages regardless
    view._on_near_bottom()
    view._glib.flush()
    # pure append (window not full): the only set_value ever made is ours
    assert v.sets == [300.0]
    assert len(box_ids(view)) == 24
