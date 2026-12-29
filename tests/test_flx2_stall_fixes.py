"""GNOSTR-FLX2 tier-1: profile LRU cache, batch profile prefetch,
adaptive widget-build budget, lazy friend-bridge rows.

Ground truth: the post-#176 FLX1 STALL dumps (freeze3.txt). Dumps 1+3
caught per-widget db.get_profile on the main thread; dump 2 (8.8 s, the
worst) caught flush_new building an unbounded widget batch; dump 4 caught
_rebuild_friend_bridge_rows running inside the settings-dialog
constructor. Fixes A-D map 1:1 to the test classes below.

Harness style follows the house ast-extract pattern (test_cw_filter,
test_mute_carrier_bridge): the real method body runs against duck-typed
fakes, so the assertions bind the shipped code, not a re-implementation.
"""

import ast
import json
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).parent.parent
SRC = REPO / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

MAIN_PY = SRC / "gnostr" / "main.py"
FEED_VIEW_PY = SRC / "gnostr" / "ui" / "feed_view.py"
DIALOGS_PY = SRC / "gnostr" / "dialogs.py"


# --------------------------------------------------------------------- harness
def _extract(path, class_name, method_name, extra_ns=None):
    """Compile one method body out of a class and return it as a function."""
    tree = ast.parse(Path(path).read_text())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name
    )
    fn = next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    mod = ast.Module(body=[fn], type_ignores=[])
    ns = {"__name__": "flx2_harness", "__package__": "gnostr"}
    ns.update(extra_ns or {})
    exec(compile(mod, str(path), "exec"), ns)
    return ns[method_name]


class _CountingConn:
    """Wrap a real sqlite conn and count executed statements = db queries.

    The acceptance seam: 'batch prefetch issues exactly one query per
    batch'. cursor() is reused across chunks, so the honest count is
    execute(); everything else (commit, execute, ...) delegates.
    """

    def __init__(self, real):
        self._real = real
        self.queries = 0

    def cursor(self):
        real_cur = self._real.cursor()
        outer = self

        class _CountingCursor:
            def execute(self, *a, **k):
                outer.queries += 1
                return real_cur.execute(*a, **k)

            def __getattr__(self, name):
                return getattr(real_cur, name)

        return _CountingCursor()

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.fixture
def db(tmp_path, monkeypatch):
    import gnostr.database as gdb

    class _GLib:
        def get_user_data_dir(self):
            return str(tmp_path)

    monkeypatch.setattr(gdb, "GLib", _GLib())
    return gdb.Database()


def _save_profile(db, pk, name, ts=100):
    # updated_at must strictly increase: save_profile's ON CONFLICT UPDATE
    # only accepts a fresher row (WHERE excluded.updated_at > profiles...).
    db.save_profile(
        pk, json.dumps({"name": name, "display_name": name}), ts
    )


# ------------------------------------------------------- A: profile LRU cache
class TestProfileCache:
    def test_second_read_is_served_from_cache(self, db):
        _save_profile(db, "pk1", "Alice")
        counting = _CountingConn(db.conn)
        db.conn = counting
        assert db.get_profile("pk1")["display_name"] == "Alice"
        assert counting.queries == 1
        assert db.get_profile("pk1")["display_name"] == "Alice"
        assert counting.queries == 1  # second read: zero queries

    def test_misses_are_cached_too(self, db):
        counting = _CountingConn(db.conn)
        db.conn = counting
        assert db.get_profile("ghost") is None
        assert db.get_profile("ghost") is None
        assert counting.queries == 1  # cold author: one query ever

    def test_returned_dict_is_a_copy(self, db):
        _save_profile(db, "pk1", "Alice")
        prof = db.get_profile("pk1")
        prof["display_name"] = "Poisoned"
        assert db.get_profile("pk1")["display_name"] == "Alice"

    def test_save_profile_invalidates(self, db):
        _save_profile(db, "pk1", "Alice")
        assert db.get_profile("pk1")["display_name"] == "Alice"
        _save_profile(db, "pk1", "Alicia", ts=200)
        assert db.get_profile("pk1")["display_name"] == "Alicia"

    def test_invalidate_drops_stale_entry(self, db):
        _save_profile(db, "pk1", "Alice")
        db.get_profile("pk1")
        # write behind the cache's back (any writer that bypasses save_profile)
        with db.lock:
            db.conn.execute(
                "UPDATE profiles SET display_name='Zed' WHERE pubkey='pk1'"
            )
            db.conn.commit()
        assert db.get_profile("pk1")["display_name"] == "Alice"  # stale = proof
        db.invalidate_profile_cache("pk1")
        assert db.get_profile("pk1")["display_name"] == "Zed"

    def test_cache_is_lru_bounded(self, db, monkeypatch):
        import gnostr.database as gdb

        monkeypatch.setattr(gdb, "_PROFILE_CACHE_MAX", 4)
        counting = _CountingConn(db.conn)
        db.conn = counting
        for i in range(6):
            db.get_profile(f"pk{i}")
        assert len(db._profile_cache) == 4
        q0 = counting.queries
        db.get_profile("pk0")  # evicted -> re-query
        assert counting.queries == q0 + 1
        db.get_profile("pk5")  # still cached
        assert counting.queries == q0 + 1

    def test_on_profile_updated_invalidates_cache(self, db):
        fn = _extract(MAIN_PY, "MainWindow", "on_profile_updated")
        assert db.get_profile("pk1") is None  # cached miss (pre-arrival read)
        with db.lock:
            db.conn.execute(
                "INSERT INTO profiles (pubkey, display_name, updated_at)"
                " VALUES ('pk1', 'Alice', 100)"
            )
            db.conn.commit()
        assert db.get_profile("pk1") is None  # still the cached miss
        win = types.SimpleNamespace(db=db, event_widgets={})
        fn(win, None, "pk1")
        assert db.get_profile("pk1")["display_name"] == "Alice"


# --------------------------------------------------- B: batch profile prefetch
class TestBatchPrefetch:
    def test_bulk_issues_exactly_one_query_per_batch(self, db):
        pks = [f"pk{i}" for i in range(10)]
        for i, pk in enumerate(pks):
            _save_profile(db, pk, f"Name{i}")
        counting = _CountingConn(db.conn)
        db.conn = counting
        profs = db.get_profiles_bulk(pks)
        assert len(profs) == 10
        assert counting.queries == 1  # one IN query for the whole batch
        assert db.get_profiles_bulk(pks)  # warm
        assert counting.queries == 1  # zero further queries
        # the bulk call warmed the LRU: per-widget fallback adds no query
        assert db.get_profile(pks[0])["display_name"] == "Name0"
        assert counting.queries == 1

    def test_bulk_chunks_over_parameter_cap(self, db):
        pks = [f"pk{i}" for i in range(600)]
        counting = _CountingConn(db.conn)
        db.conn = counting
        db.get_profiles_bulk(pks)
        assert counting.queries == 2  # 600 misses -> two 500-chunks

    def test_bulk_caches_misses(self, db):
        counting = _CountingConn(db.conn)
        db.conn = counting
        assert db.get_profiles_bulk(["ghost"]) == {}
        assert db.get_profile("ghost") is None
        assert counting.queries == 1

    def test_bulk_dedupes_and_skips_empties(self, db):
        _save_profile(db, "pk1", "Alice")
        counting = _CountingConn(db.conn)
        db.conn = counting
        profs = db.get_profiles_bulk(["pk1", "pk1", "", None])
        assert list(profs) == ["pk1"]
        assert counting.queries == 1

    def test_sync_window_prefetches_profiles_once_per_batch(self):
        ids = [f"e{i}" for i in range(10)]
        idle_calls = []
        glib = types.SimpleNamespace(idle_add=lambda *a: idle_calls.append(a))
        fn = _extract(FEED_VIEW_PY, "FeedView", "_sync_window", {"GLib": glib})

        class FakeDb:
            def __init__(self):
                self.bulk_calls = 0

            def get_events_by_ids(self, eids):
                return {e: {"id": e, "pubkey": "pk" + e} for e in eids}

            def get_profiles_bulk(self, pks):
                self.bulk_calls += 1
                return {p: {"display_name": p} for p in pks}

        built = []

        class FakeMW:
            def __init__(self):
                self.db = FakeDb()
                self.event_widgets = {}

            def make_post_widget(self, eid, event=None, profiles=None):
                built.append((eid, event, profiles))
                # _sync_window's cross-page guard reads get_parent(); the
                # fake widget reports "unparented" so it takes the append
                # path exactly like a real freshly-built PostWidget.
                self.event_widgets[eid] = types.SimpleNamespace(
                    get_parent=lambda: None
                )

        box = types.SimpleNamespace(
            get_first_child=lambda: None,
            append=lambda w: None,
            remove=lambda w: None,
        )
        mw = FakeMW()
        view = types.SimpleNamespace(
            feed_model=types.SimpleNamespace(
                event_ids=ids, new_ids=[], exhausted=False
            ),
            main_window=mw,
            posts_box=box,
            _sentinel=types.SimpleNamespace(set_visible=lambda v: None),
            _pill=types.SimpleNamespace(
                set_label=lambda s: None, set_visible=lambda v: None
            ),
            _hydrate_gen=0,
            _hydrate_batch=6,
            HYDRATE_BATCH=6,
            TICK_BUDGET_S=0.050,
            _hydrate_chunk=None,
            _maybe_engagement_backfill=lambda ids: None,
            # FEED-WHEEL: _sync_window's pill/sentinel/backfill steps
            # moved into _update_chrome — mirror the seam on the fake
            # (chrome behaviour is not under test here).
            _update_chrome=lambda backfill=True: None,
        )
        fn(view)
        assert mw.db.bulk_calls == 1  # exactly one profile query per batch
        assert len(built) == 6  # first batch sync; rest on idle ticks
        assert len(idle_calls) == 1 and len(idle_calls[0][2]) == 4
        _, ev, profs = built[0]
        assert ev["id"] == built[0][0]
        assert profs and all(p["display_name"].startswith("pk") for p in profs.values())

    def test_make_post_widget_passes_prefetched_profile(self):
        ctor_calls = []

        class RecWidget:
            def __init__(self, *args, **kwargs):
                ctor_calls.append((args, kwargs))

        ev = {"id": "e1", "pubkey": "pk1", "content": "hi", "tags": [], "created_at": 1}
        fn = _extract(
            MAIN_PY,
            "MainWindow",
            "make_post_widget",
            {
                "PostWidget": RecWidget,
                "TrustStubWidget": RecWidget,
                "CWStubWidget": RecWidget,
                "collapse_util": types.SimpleNamespace(collapse_chars=lambda: 280),
            },
        )
        mw = types.SimpleNamespace(
            event_widgets={},
            db=types.SimpleNamespace(get_event_by_id=lambda eid: ev),
            client=types.SimpleNamespace(
                trust_shield_decide=lambda pk, event=None: "normal"
            ),
            active_feed_type="following",
            _global_raw=False,
            _cw_revealed=set(),
        )
        fn(mw, "e1", event=ev, profiles={"pk1": {"display_name": "Alice"}})
        assert ctor_calls[-1][1]["profile"] == {"display_name": "Alice"}
        # no prefetch -> None -> widget falls back to the cached get_profile
        mw.event_widgets.clear()
        fn(mw, "e1", event=ev)
        assert ctor_calls[-1][1]["profile"] is None


# ------------------------------------------- C: adaptive widget-build budget
def _hydrate_ns():
    """ns whose time.monotonic is scripted by the test."""
    return {}


def _fake_hydrate_view(ids, batch, clock):
    """Duck-typed FeedView + MainWindow for _hydrate_chunk."""
    mw_event_widgets = {}

    class FakeDb:
        def get_events_by_ids(self, eids):
            return {e: {"id": e, "pubkey": "pk" + e} for e in eids}

        def get_profiles_bulk(self, pks):
            return {}

    class FakeMW:
        def __init__(self):
            self.db = FakeDb()
            self.event_widgets = mw_event_widgets

        def make_post_widget(self, eid, event=None, profiles=None):
            self.event_widgets[eid] = types.SimpleNamespace(
                get_parent=lambda: None
            )

    inserted = []

    def _place(w, eid, ids):
        # FEED-WHEEL: _hydrate_chunk's insertion moved into the shared
        # _place_in_box helper — mirror it onto the fake (the fake box
        # records every insert regardless of the prev anchor).
        inserted.append(w)

    view = types.SimpleNamespace(
        feed_model=types.SimpleNamespace(event_ids=ids),
        main_window=FakeMW(),
        posts_box=types.SimpleNamespace(
            insert_child_after=lambda w, prev: inserted.append(w)
        ),
        _place_in_box=_place,
        _hydrate_gen=0,
        _hydrate_batch=batch,
        HYDRATE_BATCH=6,
        TICK_BUDGET_S=0.050,
        _pending_anchor=None,
        _apply_anchor=lambda a: None,
    )
    t = {"clock": clock}
    ns = {
        "GLib": types.SimpleNamespace(idle_add=lambda *a: None),
        "time": types.SimpleNamespace(monotonic=lambda: next(t["clock"])),
    }
    return view, ns, inserted


class TestAdaptiveChunking:
    def test_slow_tick_halves_the_batch(self):
        ids = [f"e{i}" for i in range(10)]
        view, ns, _ = _fake_hydrate_view(ids, batch=4, clock=iter([0.0, 0.2]))
        fn = _extract(FEED_VIEW_PY, "FeedView", "_hydrate_chunk", ns)
        more = fn(view, 0, list(ids))
        assert view._hydrate_batch == 2  # 4 // 2 after a 200 ms tick
        assert more is True  # rest still pending

    def test_fast_tick_grows_the_batch(self):
        ids = [f"e{i}" for i in range(10)]
        view, ns, _ = _fake_hydrate_view(ids, batch=2, clock=iter([0.0, 0.001]))
        fn = _extract(FEED_VIEW_PY, "FeedView", "_hydrate_chunk", ns)
        fn(view, 0, list(ids))
        assert view._hydrate_batch == 3

    def test_batch_never_shrinks_below_one(self):
        ids = [f"e{i}" for i in range(4)]
        view, ns, _ = _fake_hydrate_view(ids, batch=1, clock=iter([0.0, 5.0]))
        fn = _extract(FEED_VIEW_PY, "FeedView", "_hydrate_chunk", ns)
        fn(view, 0, list(ids))
        assert view._hydrate_batch == 1

    def test_flush_new_bounds_builds_and_shrinks(self):
        top = ["e3", "e1", "e2"]  # newest-first
        idle_calls = []
        clk = iter([0.0, 0.2])  # one shared script: t0=0, after-build=0.2
        ns = {
            "GLib": types.SimpleNamespace(idle_add=lambda *a: idle_calls.append(a)),
            "time": types.SimpleNamespace(monotonic=lambda: next(clk)),
        }
        # UX-STABILITY: the bounding/chunking behaviour now lives in
        # _do_flush (flush_new gates on the engagement fetch first).
        fn = _extract(FEED_VIEW_PY, "FeedView", "_do_flush", ns)

        class FakeDb:
            def __init__(self):
                self.bulk_calls = 0

            def get_events_by_ids(self, eids):
                return {e: {"id": e, "pubkey": "pk" + e} for e in eids}

            def get_profiles_bulk(self, pks):
                self.bulk_calls += 1
                return {}

        built = []

        class FakeMW:
            def __init__(self):
                self.db = FakeDb()
                self.event_widgets = {}

            def make_post_widget(self, eid, event=None, profiles=None):
                built.append(eid)
                self.event_widgets[eid] = types.SimpleNamespace(
                    get_parent=lambda: None
                )

        model = types.SimpleNamespace(
            new_ids=list(top),
            event_ids=list(top),
            flush_new_at_top=lambda: list(top),
        )
        view = types.SimpleNamespace(
            feed_model=model,
            main_window=FakeMW(),
            posts_box=types.SimpleNamespace(
                insert_child_after=lambda w, prev: None
            ),
            _pill=types.SimpleNamespace(
                set_label=lambda s: None, set_visible=lambda v: None
            ),
            _hydrate_gen=0,
            _hydrate_batch=2,
            HYDRATE_BATCH=6,
            TICK_BUDGET_S=0.050,
            _hydrate_chunk=lambda *a: False,
            _capture_anchor=lambda: None,
            _pending_anchor=None,
            _apply_anchor=lambda a: None,
        )
        fn(view)
        assert len(built) == 2  # bounded to the batch, not all 3
        assert view.main_window.db.bulk_calls == 1  # one profile query
        assert view._hydrate_batch == 1  # slow tick -> shrink
        assert len(idle_calls) == 1 and len(idle_calls[0][2]) == 1


# --------------------------------------------- D: lazy friend-bridge section
class _FakeRow:
    def __init__(self, title="", subtitle="", **kw):
        self.title = title
        self.subtitle = subtitle
        self._active = False

    def set_active(self, v):
        self._active = v

    def get_active(self):
        return self._active

    def set_title(self, t):
        self.title = t

    def set_subtitle(self, s):
        self.subtitle = s

    def connect(self, sig, cb):
        return 0


class _FakeExpander(_FakeRow):
    def __init__(self, title="", **kw):
        super().__init__(title=title)
        self.rows = []
        self._expanded = False
        self._handlers = {}

    def connect(self, sig, cb):
        self._handlers[sig] = cb
        return 0

    def get_expanded(self):
        return self._expanded

    def set_expanded(self, v):
        self._expanded = bool(v)
        cb = self._handlers.get("notify::expanded")
        if cb:
            cb(self, None)

    def add_row(self, row):
        # real Adw.ExpanderRow API is add_row(), not add() — FLX1 crash
        # (dialogs.py:1538 AttributeError) slipped because the fake had .add
        self.rows.append(row)

    def remove(self, row):
        self.rows.remove(row)


class _FakeGroup:
    def __init__(self, title="", description="", **kw):
        self.title = title
        self.rows = []

    def add(self, row):
        self.rows.append(row)


def _bridge_lists():
    return {
        "friend:pkA": {
            "list_id": "friend:pkA",
            "author": "pkA",
            "created_at": 1,
            "state": {"p": ["x"], "word": [], "t": [], "e": []},
        },
        "friend:pkB": {
            "list_id": "friend:pkB",
            "author": "pkB",
            "created_at": 1,
            "state": {"p": [], "word": ["bad"], "t": [], "e": []},
        },
    }


class TestFriendBridgeLazy:
    def _build(self, monkeypatch):
        import sys as _sys

        fake_cs = types.ModuleType("gnostr.shield_settings")
        fake_cs.shield_get = lambda key: False
        fake_cs.shield_set = lambda key, val: None
        monkeypatch.setitem(_sys.modules, "gnostr.shield_settings", fake_cs)

        fake_adw = types.SimpleNamespace(
            PreferencesGroup=_FakeGroup,
            SwitchRow=_FakeRow,
            ActionRow=_FakeRow,
            ExpanderRow=_FakeExpander,
        )
        fake_glib = types.SimpleNamespace(markup_escape_text=lambda s: s)
        ns = {"Adw": fake_adw, "GLib": fake_glib}
        build = _extract(
            DIALOGS_PY, "RelayPreferencesWindow", "_build_friend_bridge_group", ns
        )
        rebuild = _extract(
            DIALOGS_PY,
            "RelayPreferencesWindow",
            "_rebuild_friend_bridge_rows",
            ns,
        )
        expanded = _extract(
            DIALOGS_PY,
            "RelayPreferencesWindow",
            "_on_friend_bridge_expanded",
            ns,
        )

        class BridgeDb:
            def __init__(self):
                self.lists = _bridge_lists()
                self.list_calls = 0

            def get_friend_mute_lists(self):
                self.list_calls += 1
                return self.lists

            def get_profile(self, pk):
                return {"display_name": "alice"} if pk == "pkA" else None

        db = BridgeDb()
        win = types.SimpleNamespace(
            client=types.SimpleNamespace(settings=None, db=db),
            _on_friend_bridge_state_set=lambda *a: True,
        )
        # the real class binds the notify:: handler to the method; the fake
        # self needs the extracted function bound the same way.
        win._on_friend_bridge_expanded = types.MethodType(expanded, win)
        win._rebuild_friend_bridge_rows = types.MethodType(rebuild, win)
        page = types.SimpleNamespace(add=lambda g: None)
        build(win, page)
        return win, db, expanded

    def test_rows_absent_until_expanded(self, monkeypatch):
        win, db, expanded = self._build(monkeypatch)
        # dialog construction alone must not touch the bridge state at all
        assert db.list_calls == 0
        assert win.friend_bridge_expander.rows == []
        assert win._friend_bridge_built is False

    def test_first_expand_builds_rows_once(self, monkeypatch):
        win, db, expanded = self._build(monkeypatch)
        exp = win.friend_bridge_expander
        exp.set_expanded(True)
        assert db.list_calls == 1
        # two list rows + the applied-count line rides the expander title
        assert len(exp.rows) == 2
        assert "2 of 2 friend lists applied" in exp.title
        assert win._friend_bridge_built is True
        # collapse + re-expand must not rebuild
        exp.set_expanded(False)
        exp.set_expanded(True)
        assert db.list_calls == 1
        assert len(exp.rows) == 2
