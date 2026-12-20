"""GNOSTR-FLX3: precomputed mute verdicts + batch live reads + tally seeds.

Device stall dumps (post-FLX2, FLX1 low-RAM): 3.3/8.4/13.5 s of
NIP-51 text-matching on the main thread during feed window appends, 3.2 s
of one get_event_by_id per live event, 3.4 s of per-widget tally
aggregation on profile open. Tier-1 contracts proven here:

- A1 ingest stamps the verdict: save_events persists _mute_* keys and
  get_event_by_id reads them back (legacy rows stay unstamped).
- A2 the flag read path does ZERO normalize_text calls when rows carry a
  verdict at the current version (counting seam on gnostr.nip51), and a
  stale/absent verdict still falls back to the shipped sync match.
- A3 a version bump makes rows stale and the recheck re-stamps them,
  bounded per pass (mute_recheck_candidates limit + _mute_recheck_tick).
- A4 the verify worker stamps verdicts per batch (kind-1 only, never
  raises, no snapshot fn -> no keys).
- C  a live burst issues ONE get_event_by_id (first event, instant) plus
  ONE get_events_by_ids IN-query for everything collected in the
  coalescing window.
- D  the batch tally primitive covers every requested id (seed contract)
  and the profile path prefetches once instead of two queries per widget
  (source scan: PostWidget only runs its per-widget query when the seed
  map is None).

House pattern (test_feed_freshness.py): main.py/client.py evaluate against
a Mock Gtk base under the conftest gi mocks, so the tested methods are
extracted from source via ast and bound to lightweight fakes.
"""

import ast
import json
import os
import time
import types

import pytest

import gnostr.database as gdb
from gnostr import nip51
from gnostr.database import Database

_HERE = os.path.dirname(os.path.abspath(__file__))
_MAIN_PATH = os.path.normpath(os.path.join(_HERE, "..", "src", "gnostr", "main.py"))
_CLIENT_PATH = os.path.normpath(os.path.join(_HERE, "..", "src", "gnostr", "client.py"))
_PW_PATH = os.path.normpath(
    os.path.join(_HERE, "..", "src", "gnostr", "ui", "post_widget.py")
)
_PV_PATH = os.path.normpath(
    os.path.join(_HERE, "..", "src", "gnostr", "ui", "profile_view.py")
)


def _extract(path, target, method_name, extra_ns=None):
    """Extract a real function from source (class method or module-level
    function) without importing the module under the mocked GObject."""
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
        if isinstance(node, ast.FunctionDef) and node.name == method_name:
            fn = node
            break
    if fn is None:
        raise LookupError(f"{target}.{method_name} not found in {path}")
    ns = {
        "json": json,
        "time": time,
        "hashlib": __import__("hashlib"),
        "gnostr": __import__("gnostr"),
        # relative imports inside extracted methods (`from . import nip51`)
        # resolve against this package name
        "__package__": "gnostr",
        "GLib": types.SimpleNamespace(idle_add=lambda fn, *a: fn(*a)),
    }
    if extra_ns:
        ns.update(extra_ns)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), path, "exec"), ns)
    return ns[method_name]


@pytest.fixture
def db(tmp_path, monkeypatch):
    class _GLib:
        def get_user_data_dir(self):
            return str(tmp_path)

    monkeypatch.setattr(gdb, "GLib", _GLib())
    return Database()


def _ev(i, content="hello", kind=1, pubkey="a" * 64):
    return {
        "id": f"{i:064x}",
        "pubkey": pubkey,
        "created_at": 1700000000 + i,
        "kind": kind,
        "content": content,
        "tags": [],
        "sig": "00" * 64,
    }


# ---------------------------------------------------------------------------
# A1: ingest stores the verdict (save_events persists the _mute_* keys)
# ---------------------------------------------------------------------------


def test_save_events_persists_mute_verdict(db):
    stamped = _ev(1, "buy now")
    stamped["_mute_flag"], stamped["_mute_reason"], stamped["_mute_ver"] = (
        1,
        "word:word",
        3,
    )
    legacy = _ev(2, "clean")
    db.save_events([stamped, legacy])
    row = db.get_event_by_id(stamped["id"])
    assert row["mute_flag"] == 1
    assert row["mute_reason"] == "word:word"
    assert row["mute_ver"] == 3
    # unstamped rows read back WITHOUT the keys (never a fake 0-verdict)
    row2 = db.get_event_by_id(legacy["id"])
    assert row2.get("mute_flag") is None
    assert "mute_ver" not in row2


# ---------------------------------------------------------------------------
# A4: the verify worker stamps verdicts per batch (off-thread ingest)
# ---------------------------------------------------------------------------


def test_verify_worker_stamps_verdicts():
    own = {"p": set(), "word": {"buy"}, "t": set(), "e": set()}
    fake = types.SimpleNamespace(_mute_snapshot_fn=lambda: (7, own, None))
    attach = _extract(_CLIENT_PATH, "NostrClient", "_attach_mute_verdicts")
    hit = _ev(1, "BUY now".lower())
    miss = _ev(2, "hello")
    other_kind = _ev(3, "buy boost", kind=6)
    attach(fake, [hit, miss, other_kind])
    assert hit["_mute_flag"] == 1
    assert hit["_mute_reason"] == "own:word"
    assert hit["_mute_ver"] == 7
    assert miss["_mute_flag"] == 0 and miss["_mute_reason"] == ""
    assert miss["_mute_ver"] == 7
    # non-kind-1 rows never get a verdict (the feed filter is kind-1-only)
    assert "_mute_flag" not in other_kind


def test_verify_worker_without_snapshot_is_noop():
    fake = types.SimpleNamespace()
    attach = _extract(_CLIENT_PATH, "NostrClient", "_attach_mute_verdicts")
    ev = _ev(1)
    attach(fake, [ev])
    assert "_mute_flag" not in ev


def test_verify_worker_snapshot_failure_is_swallowed():
    def boom():
        raise RuntimeError("db locked")

    fake = types.SimpleNamespace(_mute_snapshot_fn=boom)
    attach = _extract(_CLIENT_PATH, "NostrClient", "_attach_mute_verdicts")
    ev = _ev(1)
    attach(fake, [ev])
    assert "_mute_flag" not in ev


# ---------------------------------------------------------------------------
# A2: the flag read path does ZERO normalize calls (counting seam)
# ---------------------------------------------------------------------------

# Cyrillic 'е' (U+0435): the plain lowercase substring pass MISSES it, so
# any sync evaluation of a "free" word-mute against this content must
# reach the normalize_text homoglyph pass — the counting seam's trigger.
HOMOGLYPH = "frеe"


def _counting_normalize(monkeypatch):
    counts = {"n": 0}
    real = nip51.normalize_text

    def counting(text):
        counts["n"] += 1
        return real(text)

    monkeypatch.setattr(nip51, "normalize_text", counting)
    return counts


def _bind_filter(db):
    filt = _extract(_MAIN_PATH, "MainWindow", "shield_feed_filter")
    win = types.SimpleNamespace(db=db, _shield_active_sets=lambda: None)
    return filt(win)


def test_flag_read_path_zero_normalize_calls(db, monkeypatch):
    db.set_mute_state({"word": ["free"]})
    ver = db.bump_mute_version()
    hit = _ev(1, HOMOGLYPH + " now")
    miss = _ev(2, "hello")
    db.save_events([hit, miss])
    db.set_mute_verdicts(
        {hit["id"]: (1, "own:word", ver), miss["id"]: (0, "", ver)}
    )
    counts = _counting_normalize(monkeypatch)
    f = _bind_filter(db)
    assert f(db.get_event_by_id(hit["id"])) is True
    assert f(db.get_event_by_id(miss["id"])) is False
    assert counts["n"] == 0  # the whole point: no text work on the read path


def test_stale_verdict_falls_back_to_sync_eval(db, monkeypatch):
    db.set_mute_state({"word": ["free"]})
    db.bump_mute_version()
    stale_ver = db.get_mute_version() - 1
    hit = _ev(1, HOMOGLYPH + " now")
    db.save_events([hit])
    db.set_mute_verdicts({hit["id"]: (0, "", stale_ver)})
    counts = _counting_normalize(monkeypatch)
    f = _bind_filter(db)
    # stale stamp -> shipped synchronous match runs (and catches the
    # homoglyph) — correctness never depends on the stamp being fresh
    assert f(db.get_event_by_id(hit["id"])) is True
    assert counts["n"] > 0


def test_unstamped_row_falls_back_to_sync_eval(db, monkeypatch):
    db.set_mute_state({"word": ["free"]})
    db.bump_mute_version()
    hit = _ev(1, HOMOGLYPH + " now")
    db.save_events([hit])
    counts = _counting_normalize(monkeypatch)
    f = _bind_filter(db)
    assert f(db.get_event_by_id(hit["id"])) is True
    assert counts["n"] > 0


# ---------------------------------------------------------------------------
# A3: version bump -> bounded lazy re-evaluation
# ---------------------------------------------------------------------------


def test_version_bump_makes_rows_stale_bounded(db):
    evs = [_ev(i) for i in range(5)]
    db.save_events(evs)
    ver = db.bump_mute_version()
    first = db.mute_recheck_candidates(ver, 3)
    assert len(first) == 3
    db.set_mute_verdicts({c["id"]: (0, "", ver) for c in first})
    second = db.mute_recheck_candidates(ver, 3)
    assert len(second) == 2
    db.set_mute_verdicts({c["id"]: (0, "", ver) for c in second})
    assert db.mute_recheck_candidates(ver, 10) == []
    # another bump re-stales everything (mute-set changed again)
    ver2 = db.bump_mute_version()
    assert len(db.mute_recheck_candidates(ver2, 10)) == 5


def test_recheck_tick_is_bounded_and_stamps(db):
    evs = [_ev(i, "buy it") for i in range(4)]
    db.save_events(evs)
    db.set_mute_state({"word": ["buy"]})
    ver = db.bump_mute_version()
    fake = types.SimpleNamespace(
        db=db,
        _mute_snapshot_fn=lambda: (ver, db.get_mute_state(), None),
    )
    tick = _extract(_CLIENT_PATH, "NostrClient", "_mute_recheck_tick")
    assert tick(fake, limit=2) == 2
    assert tick(fake, limit=2) == 2
    assert tick(fake, limit=2) == 0
    row = db.get_event_by_id(evs[0]["id"])
    assert row["mute_flag"] == 1
    assert row["mute_reason"] == "own:word"
    assert row["mute_ver"] == ver


def test_mute_list_update_bumps_version():
    on_update = _extract(_MAIN_PATH, "MainWindow", "_on_mute_list_updated")
    bumps = {"n": 0}

    def bump():
        bumps["n"] += 1

    win = types.SimpleNamespace(
        _shield_state=None,
        _shield_signature=None,
        _schedule_shield_rebind=lambda: None,
        db=types.SimpleNamespace(bump_mute_version=bump),
        client=None,
    )
    on_update(win)
    assert bumps["n"] == 1


# ---------------------------------------------------------------------------
# C: a live burst issues ONE batched IN-query
# ---------------------------------------------------------------------------


class _BurstFeedModel:
    def __init__(self):
        self.prepended = []
        self.at_top = True

    def prepend_new(self, rows):
        self.prepended.extend(r["id"] for r in rows)
        return len(rows)


def _burst_window(rows):
    reads = {"single": 0, "batch": 0, "batch_calls": []}

    def get_event_by_id(eid):
        reads["single"] += 1
        return rows.get(eid)

    def get_events_by_ids(eids):
        reads["batch"] += 1
        reads["batch_calls"].append(list(eids))
        # Real contract (database.py VID-FLX1-FREEZE): returns {id: event},
        # NOT a list. The fake previously returned a list and masked the
        # shipped _live_flush crash ('dict' object has no attribute 'sort').
        return {e: rows[e] for e in eids if e in rows}

    model = _BurstFeedModel()
    timers = []
    glib = types.SimpleNamespace(
        idle_add=lambda fn, *a: fn(*a),
        timeout_add=lambda ms, fn: timers.append(fn) or True,
    )
    feed_view = types.SimpleNamespace(
        feed_model=model,
        buffered_new=lambda n: None,
        flush_new=lambda: None,
    )
    win = types.SimpleNamespace(
        db=types.SimpleNamespace(
            get_event_by_id=get_event_by_id, get_events_by_ids=get_events_by_ids
        ),
        feed_view=feed_view,
        content_nav=types.SimpleNamespace(get_visible_page=lambda: feed_view),
    )
    ns = {"GLib": glib}
    win._live_accept_prepend = types.MethodType(
        _extract(_MAIN_PATH, "MainWindow", "_live_accept_prepend", ns), win
    )
    win._live_flush = types.MethodType(
        _extract(_MAIN_PATH, "MainWindow", "_live_flush", ns), win
    )
    dispatcher = _extract(_MAIN_PATH, "MainWindow", "on_event_received", ns)
    return win, dispatcher, model, timers, reads


def test_live_burst_flushes_with_one_in_query():
    ids = [f"{i:064x}" for i in range(3)]
    rows = {
        i: {"id": i, "pubkey": "p", "content": "c", "created_at": 100 + n, "kind": 1}
        for n, i in enumerate(ids)
    }
    win, dispatcher, model, timers, reads = _burst_window(rows)
    for eid in ids:
        dispatcher(win, None, eid, "pk", "content", "[]")
    # first event: instant single read; events 2-3: collected, no reads
    assert reads["single"] == 1
    assert reads["batch"] == 0
    assert model.prepended == [ids[0]]
    assert len(timers) == 1
    # the coalescing window closes with ONE IN-query for the rest
    assert timers[0]() is False
    assert reads["batch"] == 1
    assert set(reads["batch_calls"][0]) == set(ids[1:])
    # collected ids ride a set (order irrelevant): the flush re-sorts
    # newest-first so the prepend order matches per-event arrival
    assert model.prepended == [ids[0], ids[2], ids[1]]
    # timer consumed: the next event starts a fresh burst
    dispatcher(win, None, ids[0], "pk", "content", "[]")
    assert reads["single"] == 2  # has_event dedup is the model's job


def test_live_flush_empty_is_noop():
    win, dispatcher, model, timers, reads = _burst_window({})
    dispatcher(win, None, f"{1:064x}", "pk", "content", "[]")
    assert timers[0]() is False
    assert reads["batch"] == 0
    assert model.prepended == []


# ---------------------------------------------------------------------------
# D: engagement tallies prefetched once per profile (seed contract)
# ---------------------------------------------------------------------------


def test_tally_batch_covers_every_requested_id(db):
    ids = [f"{i:064x}" for i in range(5)]
    seed = db.engagement_tallies_for_events(ids)
    # "absent at zero" contract (same as the shipped per-widget query):
    # keys are a subset of the request; PostWidget .get()s either way
    assert set(seed) <= set(ids)
    zaps = db.zap_totals_for_events(ids)
    assert set(zaps) <= set(ids)


def test_profile_path_prefetches_tallies_once():
    pv = open(_PV_PATH, encoding="utf-8").read()
    # ONE engagement + ONE zap-totals call for the whole post list...
    assert pv.count("engagement_tallies_for_events(") == 1
    assert pv.count("zap_totals_for_events(") == 1
    assert "seed_tallies=seed_tallies" in pv and "seed_zap_totals=seed_zaps" in pv
    # ...and PostWidget only runs its per-widget query when NOT seeded
    pw = open(_PW_PATH, encoding="utf-8").read()
    assert "if seed_tallies is not None:" in pw
    assert "if seed_zap_totals is not None:" in pw
