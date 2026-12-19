"""GNOSTR-MAINSTALL: main-thread DB/dconf contention stalls (FLX1 freeze).

Log evidence (~/Briefcase/output.txt 2026-12-19): 5 STALL dumps, main-loop
lag up to 6888 ms. Three signatures, all main-thread blocking:

  1. _shield_active_sets / _on_mute_sets_signal (main.py) -> db reads behind
     the shared Database lock + shield_get -> a FRESH Gio.Settings per read
     (schema lookup + dconf round-trip).
  2. fetch_friend_mute_lists (client.py) dispatched via GLib.idle_add, so
     the follow-list fetchall + REQ fan-out ran ON the main thread.
  3. _verify_batch calling db.has_event PER EVENT — one shared-lock
     acquisition each, saturating the lock during relay write bursts.

Fixes guarded here (tier-1):
  A. shield_settings._settings caches the Gio.Settings handle (probe once).
  B. Database.has_events(ids) — one chunked IN query, ONE lock acquisition;
     _verify_batch uses it instead of per-event has_event.
  C. _on_mute_sets_signal debounces (250 ms) and recomputes on a worker
     thread; only the memo install + rebind decision land back on main.
  D. fetch_friend_mute_lists runs its DB read + REQ fan-out on a worker.

Harness = the house ast pattern (mock-gi turns MainWindow/NostrClient into
Mocks, so methods are extracted and run against fakes; real Database for
persistence). The real-GLib main-loop integration is guarded by
tests/test_mainstall_gtk_real.py (tier-2).
"""

import ast
import os
import sys
import threading
import time
import types
from unittest.mock import MagicMock

import pytest

import gnostr
import gnostr.shield_settings as shield_settings
from gnostr.nostr_utils import compute_event_id, generate_keypair, sign_event

SRC = os.path.join(os.path.dirname(__file__), "..", "src", "gnostr")
CLIENT_PATH = os.path.abspath(os.path.join(SRC, "client.py"))
MAIN_PATH = os.path.abspath(os.path.join(SRC, "main.py"))


# ------------------------------------------------------------- ast harness
def _extract(path, class_name, method_name, extra_ns=None):
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    ns = {
        "gnostr": gnostr,
        "shield_settings": shield_settings,
        "threading": threading,
        "time": time,
        "__package__": "gnostr",  # so `from .verify import ...` resolves
        "GLib": types.SimpleNamespace(
            idle_add=lambda fn, *a, **k: fn(*a, **k),
            timeout_add=lambda ms, fn, *a: fn(*a),
        ),
    }
    if extra_ns:
        ns.update(extra_ns)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), path, "exec"), ns)
    return ns[method_name]


def _main_method(name, extra_ns=None):
    return _extract(MAIN_PATH, "MainWindow", name, extra_ns)


def _client_method(name, extra_ns=None):
    return _extract(CLIENT_PATH, "NostrClient", name, extra_ns)


# ------------------------------------------------------------- fixtures
def _flags(monkeypatch, community=False, bridge=False):
    vals = {"community-shield": community, "friend-mute-bridge": bridge}
    monkeypatch.setattr(
        shield_settings,
        "shield_get",
        lambda key, fallback=None: vals.get(key, False),
    )


@pytest.fixture
def both_on(monkeypatch):
    _flags(monkeypatch, community=True, bridge=True)


def _signed_event(sk, pk, content="x", created_at=1734600000):
    ev = {
        "pubkey": pk,
        "kind": 1,
        "created_at": created_at,
        "tags": [],
        "content": content,
    }
    ev["id"] = compute_event_id(ev)
    sign_event(ev, sk)
    return ev


def _real_db(tmp_path, monkeypatch):
    from gi.repository import GLib  # conftest mock

    monkeypatch.setattr(
        GLib, "get_user_data_dir", lambda: str(tmp_path / "data"), raising=False
    )
    from gnostr.database import Database

    return Database()


# =========================================================================
# Fix A — shield_settings caches the Gio.Settings handle (probe once)
# =========================================================================
def test_shield_settings_probes_gio_once(monkeypatch):
    """GNOSTR-MAINSTALL signature 1b: a fresh Gio.Settings per read was a
    schema lookup + dconf DBus round-trip on EVERY shield_get. The handle is
    live and cacheable — Gio.Settings.new must run exactly once."""
    # conftest maps sys.modules["gi.repository"] to the root mock, so the
    # Gio _settings() imports via `from gi.repository import Gio` is THIS
    # object's child (gi.repository as an attribute is a different mock).
    gio = sys.modules["gi.repository"].Gio
    created = []
    handle = types.SimpleNamespace(get_boolean=lambda key: True)

    monkeypatch.setattr(shield_settings, "_SETTINGS_CACHE", None)
    monkeypatch.setattr(shield_settings, "_SETTINGS_PROBED", False)
    monkeypatch.setattr(
        gio,
        "SettingsSchemaSource",
        types.SimpleNamespace(
            get_default=lambda: types.SimpleNamespace(lookup=lambda app, tr: object())
        ),
    )
    monkeypatch.setattr(
        gio,
        "Settings",
        types.SimpleNamespace(new=lambda app: created.append(app) or handle),
    )

    assert shield_settings.shield_get("community-shield") is True
    assert shield_settings.shield_get("friend-mute-bridge") is True
    assert shield_settings.shield_get("feed-hide-muted") is True
    assert created == [shield_settings.APP_ID]  # exactly ONE Settings.new


def test_shield_settings_cache_resettable_and_bypassable(monkeypatch):
    """The documented test seam survives the cache: monkeypatching
    _settings itself (the hard-fallback contract) still works."""
    monkeypatch.setattr(shield_settings, "_settings", lambda: None)
    assert shield_settings.shield_get("community-shield") is False
    assert shield_settings.shield_set("community-shield", True) is False


# =========================================================================
# Fix B — Database.has_events: one chunked query, ONE lock acquisition
# =========================================================================
class TestHasEvents:
    def test_mixed_present_absent(self, tmp_path, monkeypatch):
        db = _real_db(tmp_path, monkeypatch)
        sk, pk = generate_keypair()
        evs = [
            _signed_event(sk, pk, content=f"m{i}", created_at=1734600000 + i)
            for i in range(3)
        ]
        db.save_events(evs)
        present = [e["id"] for e in evs]
        missing = ["f" * 64, "0" * 64]
        assert db.has_events(present + missing) == {p.lower() for p in present}

    def test_over_chunk_boundary(self, tmp_path, monkeypatch):
        """1200 ids > the 500-chunk size: a present id in the FIRST and the
        LAST chunk must both come back (chunking never drops a slice)."""
        db = _real_db(tmp_path, monkeypatch)
        sk, pk = generate_keypair()
        evs = [
            _signed_event(sk, pk, content=f"c{i}", created_at=1734600000 + i)
            for i in range(2)
        ]
        db.save_events(evs)
        ids = [f"{i:064x}" for i in range(1200)]
        ids[0] = evs[0]["id"]
        ids[1199] = evs[1]["id"]
        assert db.has_events(ids) == {e["id"].lower() for e in evs}

    def test_empty_input_and_no_conn(self, tmp_path, monkeypatch):
        db = _real_db(tmp_path, monkeypatch)
        assert db.has_events([]) == set()
        assert db.has_events(None) == set()
        real_conn = db.conn
        db.conn = None
        try:
            assert db.has_events(["a" * 64]) == set()
        finally:
            db.conn = real_conn

    def test_single_lock_acquisition_for_a_burst(self, tmp_path, monkeypatch):
        """The whole point: 1200 ids used to be 1200 lock acquisitions; the
        chunked query takes the shared lock exactly ONCE."""
        db = _real_db(tmp_path, monkeypatch)
        real_lock = db.lock
        counts = {"n": 0}

        class CountingLock:
            def __enter__(self):
                counts["n"] += 1
                return real_lock.__enter__()

            def __exit__(self, *a):
                return real_lock.__exit__(*a)

        db.lock = CountingLock()
        try:
            db.has_events([f"{i:064x}" for i in range(1200)])
        finally:
            db.lock = real_lock
        assert counts["n"] == 1


class _RecordingVerifyDb:
    def __init__(self):
        self.has_events_calls = 0
        self.has_event_calls = 0

    def has_events(self, ids):
        self.has_events_calls += 1
        return set()

    def has_event(self, eid):
        self.has_event_calls += 1
        return False


def _gate_client():
    c = types.SimpleNamespace()
    c.seen_events = set()
    c.db = _RecordingVerifyDb()
    c.handled = []
    c.dropped = 0
    c._handle_event = lambda ev, relay_url=None: c.handled.append(ev["id"])
    c._count_dropped_event = lambda ev, url: setattr(c, "dropped", c.dropped + 1)
    c._verify_batch = _client_method("_verify_batch").__get__(c)
    return c


def test_verify_batch_one_db_call_per_batch():
    """GNOSTR-MAINSTALL signature 3: _verify_batch must ask the DB ONCE per
    batch (chunked), never per event."""
    c = _gate_client()
    sk, pk = generate_keypair()
    evs = [
        _signed_event(sk, pk, content=f"v{i}", created_at=1734600000 + i)
        for i in range(50)
    ]
    c._verify_batch([(e, "wss://r.invalid") for e in evs])
    assert c.db.has_events_calls == 1
    assert c.db.has_event_calls == 0
    assert c.handled == [e["id"] for e in evs]
    assert c.dropped == 0


# =========================================================================
# Fix D — fetch_friend_mute_lists runs off the main thread
# =========================================================================
class _RecordingThread(threading.Thread):
    """Captures spawned workers so the test can join and inspect them."""

    spawned = None  # per-test list injected by the harness ns

    def __init__(self, target=None, daemon=None):
        super().__init__(target=target, daemon=daemon)
        if _RecordingThread.spawned is not None:
            _RecordingThread.spawned.append(self)


def _threading_ns():
    _RecordingThread.spawned = []
    return types.SimpleNamespace(Thread=_RecordingThread)


class _BridgeSelf:
    def __init__(self):
        self.my_pubkey = "a" * 64
        self.read_threads = []
        self.requests = []
        self.db = types.SimpleNamespace(get_following_list=lambda pk: self._follows(pk))

    def _follows(self, pk):
        self.read_threads.append(threading.current_thread())
        return ["b" * 64]

    def _friend_bridge_on(self):
        return bool(shield_settings.shield_get("friend-mute-bridge"))

    def request_once(self, sub_id, filt):
        self.requests.append((sub_id, filt))


def test_fetch_friend_mute_lists_off_main_thread(both_on):
    ns = {"threading": _threading_ns()}
    fetch = _client_method("fetch_friend_mute_lists", ns)
    c = _BridgeSelf()
    fetch(c)
    assert _RecordingThread.spawned, "worker thread must be spawned"
    for t in _RecordingThread.spawned:
        t.join(5)
    # The follow-list read ran on the WORKER, never on the calling thread.
    assert c.read_threads and all(
        t is not threading.main_thread() for t in c.read_threads
    )
    assert [sid for sid, _ in c.requests] == ["friend_list_0"]


def test_fetch_friend_mute_lists_debounce_still_coalesces(both_on):
    ns = {"threading": _threading_ns()}
    fetch = _client_method("fetch_friend_mute_lists", ns)
    c = _BridgeSelf()
    fetch(c)
    for t in _RecordingThread.spawned:
        t.join(5)
    _RecordingThread.spawned.clear()
    fetch(c)  # 60 s debounce: no second worker
    assert _RecordingThread.spawned == []
    fetch(c, force=True)  # flag flip bypasses
    assert len(_RecordingThread.spawned) == 1
    for t in _RecordingThread.spawned:
        t.join(5)


def test_fetch_friend_mute_lists_flag_off_inert(both_on, monkeypatch):
    _flags(monkeypatch)  # both off
    ns = {"threading": _threading_ns()}
    fetch = _client_method("fetch_friend_mute_lists", ns)
    c = _BridgeSelf()
    fetch(c)
    assert _RecordingThread.spawned == []
    assert c.read_threads == []


# =========================================================================
# Fix C — _on_mute_sets_signal: debounce + off-thread recompute
# =========================================================================
COORD = "30000:" + "c" * 64 + ":shield"
SET_RECORD = {
    "coord": COORD,
    "created_at": 1734600000,
    "id": "d" * 64,
    "state": {"p": ["e" * 64], "word": [], "t": [], "e": []},
}


class _CaptureGLib:
    """Records (not runs) the main-loop hand-offs so the test controls
    exactly when the debounce fires and when the install lands on main."""

    def __init__(self):
        self.timeouts = []  # (ms, fn)
        self.idles = []  # fn

    def timeout_add(self, ms, fn, *a):
        self.timeouts.append((ms, fn))
        return "src"

    def idle_add(self, fn, *a):
        self.idles.append(fn)
        return True


class _ShieldSelf:
    def __init__(self):
        self.db = types.SimpleNamespace(
            get_subscribed_mute_sets=self._r("subscribed", lambda: [COORD]),
            get_mute_sets=self._r("records", lambda: {COORD: SET_RECORD}),
            get_disabled_mute_sets=self._r("disabled", lambda: []),
            get_friend_mute_lists=self._r("friends", lambda: {}),
            get_mute_state=self._r(
                "own", lambda: {"p": set(), "word": set(), "t": set(), "e": set()}
            ),
        )
        self.reads = []  # (name, thread)
        self._shield_state = None
        self._shield_signature = None
        self._shield_recompute_pending = False
        self._shield_recompute_inflight = False
        self.rebinds = 0

    def _r(self, name, fn):
        def read(*a):
            self.reads.append((name, threading.current_thread()))
            return fn()

        return read

    def _schedule_shield_rebind(self):
        self.rebinds += 1


def _bind_shield_methods(w, glib, ns_extra=None):
    ns = {"GLib": glib, "threading": _threading_ns()}
    if ns_extra:
        ns.update(ns_extra)
    for name in (
        "_shield_read_state",
        "_shield_signature_of",
        "_shield_overlay_of",
        "_shield_compute_state",
        "_shield_active_sets",
        "_shield_recompute_async",
        "_on_mute_sets_signal",
    ):
        fn = _main_method(name, dict(ns))
        setattr(w, name, fn.__get__(w))
    return w


def test_mute_sets_signal_debounces_and_recomputes_off_thread(both_on):
    glib = _CaptureGLib()
    w = _bind_shield_methods(_ShieldSelf(), glib)

    w._on_mute_sets_signal(coord=COORD)
    # Signal itself: no DB read yet, exactly one debounce timer armed.
    assert w.reads == []
    assert len(glib.timeouts) == 1
    assert glib.timeouts[0][0] == 250

    # Burst coalescing: further signals while pending arm no extra timer.
    w._on_mute_sets_signal(coord=COORD)
    w._on_mute_sets_signal(coord=COORD)
    assert len(glib.timeouts) == 1

    # Timer fires -> worker thread does the DB reads (off main).
    _ms, kick = glib.timeouts[0]
    assert kick() is False
    assert w._shield_recompute_pending is False
    assert _RecordingThread.spawned
    for t in _RecordingThread.spawned:
        t.join(5)
    assert w.reads and all(t is not threading.main_thread() for _n, t in w.reads)

    # Install lands on main via idle_add: memo filled, rebind scheduled
    # (applied coords changed from () to the subscribed set).
    assert len(glib.idles) == 1
    assert glib.idles[0]() is False
    assert w._shield_signature is not None
    assert w._shield_state is not None
    assert w.rebinds == 1
    assert w._shield_recompute_inflight is False


def test_mute_sets_signal_no_rebind_when_membership_unchanged(both_on):
    glib = _CaptureGLib()
    w = _bind_shield_methods(_ShieldSelf(), glib)
    # Prime the memo with the SAME state the recompute will produce.
    w._shield_active_sets()
    assert w.rebinds == 0
    w._on_mute_sets_signal(coord=COORD)
    _ms, kick = glib.timeouts[0]
    kick()
    for t in _RecordingThread.spawned:
        t.join(5)
    glib.idles[0]()
    assert w.rebinds == 0  # content-only edit must not churn the feed


def test_mute_sets_signal_flags_off_inert(monkeypatch):
    _flags(monkeypatch)  # both off
    glib = _CaptureGLib()
    w = _bind_shield_methods(_ShieldSelf(), glib)
    w._on_mute_sets_signal(coord=COORD)
    assert glib.timeouts == []
    assert w.reads == []


def test_shield_active_sets_memo_still_memoizes(both_on):
    """The main-thread accessor keeps its contract: same signature => the
    overlay is NOT rebuilt (no get_mute_state re-read)."""
    glib = _CaptureGLib()
    w = _bind_shield_methods(_ShieldSelf(), glib)
    first = w._shield_active_sets()
    assert first is not None
    n_own_reads = sum(1 for name, _ in w.reads if name == "own")
    second = w._shield_active_sets()
    assert second is first
    assert sum(1 for name, _ in w.reads if name == "own") == n_own_reads
