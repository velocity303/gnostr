"""mute-ux-v1 (one-tap mute + mute list manager) — tier-1 vectors.

Contract source: ~/Briefcase/gnostr-strategies/mute-ux-design.md §9
(machine-readable handoff, 5 mandatory vectors) + §4/§5 semantics. The
vectors are reproduced 1:1 below; the extra tests pin the §5 edge cases and
the Q3 toast-suppression decision.

No GTK here: client/main methods are exercised through the ast-extraction
harness (tests/test_community_shield.py pattern) because under the test gi
mocks `class NostrClient(GObject.Object)` evaluates to a Mock. The real-GTK
pill/toast/manager behavior lives in tests/test_mute_ux_gtk_real.py.
"""

import ast
import json
import os
import re
import time
import traceback
import types
from unittest.mock import MagicMock

import pytest

import gnostr
from gnostr import nip51

SRC = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "gnostr")
)
CLIENT_PATH = os.path.join(SRC, "client.py")
MAIN_PATH = os.path.join(SRC, "main.py")

MINE = "a" * 64
PEER_A = "b" * 64
PEER_B = "c" * 64
PEER_C = "d" * 64
TS = 1796000000


# ------------------------------------------------------------------ ast harness
def _extract(path, class_name, method_name):
    """Bind NostrClient/MainWindow.<method> from real source without
    importing the GTK-bound module (tests/test_community_shield.py pattern)."""
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    ns = {
        "json": json,
        "gnostr": gnostr,
        "nip51": nip51,
        "time": time,
        "os": os,
        "re": re,
        "traceback": traceback,
        "GLib": types.SimpleNamespace(
            idle_add=lambda fn, *a, **k: fn(*a, **k),
            timeout_add=lambda ms, fn, *a: fn(*a),
        ),
    }
    try:
        from gi.repository import Adw

        ns["Adw"] = Adw
    except Exception:
        ns["Adw"] = MagicMock()
    exec(compile(ast.Module(body=[fn], type_ignores=[]), path, "exec"), ns)
    return ns[method_name]


class FakeClient:
    """self for extracted NostrClient mute methods: dispatch recorded, never
    executed (no network, no signing — _dispatch_signed is the seam)."""

    def __init__(self, db, my_pubkey=MINE):
        self.db = db
        self.my_pubkey = my_pubkey
        self.dispatched = []  # (event, label)
        self.emitted = []

    def _list_write_caps(self):
        return [None]  # default cap (planner applies DEFAULT_MAX_EVENT_TAGS)

    def _list_clock_ts(self):
        return TS

    def _dispatch_signed(self, event, label, after=None):
        self.dispatched.append((event, label))
        if after is not None:
            after(event)  # simulate the signed-dispatch callback
        return True

    def emit(self, name, *args):
        self.emitted.append((name, args))


class FakeWindow:
    """self for extracted MainWindow methods used here."""

    def __init__(self, db):
        self.db = db
        self.toasts = []
        self.failure_card = None
        self.rebinds = 0
        self.popped = []

    def add_toast(self, toast):
        self.toasts.append(toast)

    def _shield_active_sets(self):
        return None  # community-shield + friend-bridge both OFF

    def _schedule_shield_rebind(self):
        self.rebinds += 1

    def pop_past_dm_thread(self, pk):
        self.popped.append(pk)


def _db(tmp_path):
    """Real Database under a temp user-data dir (test_community_shield
    pattern) — mute_meta lives in client_state rows; a fake db would test
    nothing about persistence or pruning."""
    from gi.repository import GLib

    from gnostr.database import Database

    GLib.get_user_data_dir = lambda: str(tmp_path / "data")
    return Database()


def _mute_user(db, my=MINE):
    fc = FakeClient(db, my)
    fn = _extract(CLIENT_PATH, "NostrClient", "mute_user")
    pub = _extract(CLIENT_PATH, "NostrClient", "publish_mute_list")
    un = _extract(CLIENT_PATH, "NostrClient", "unmute_user")
    ua = _extract(CLIENT_PATH, "NostrClient", "unmute_all")
    fc.publish_mute_list = lambda: pub(fc)
    return fc, fn, un, ua


# ============================================================== §9 vector 1
def test_vector1_one_tap_mute_writes_p_and_publishes_10000(tmp_path):
    """§9 vector 1: mute_user(X) -> local p set contains X, mute_meta
    stamped, exactly one kind-10000 dispatched carrying the p tag."""
    db = _db(tmp_path)
    fc, mute_user, _, _ = _mute_user(db)

    assert mute_user(fc, PEER_A) is True
    assert db.get_mute_state()["p"] == {PEER_A}
    meta = db.get_mute_meta()
    assert PEER_A in meta and meta[PEER_A]["source"] == "profile"
    assert meta[PEER_A]["added_at"] > 0

    assert len(fc.dispatched) == 1
    ev, label = fc.dispatched[0]
    assert label == "Mute list"
    assert ev["kind"] == 10000 and ev["pubkey"] == MINE
    assert ["p", PEER_A] in ev["tags"]
    # LOCAL-ONLY meta: nothing about dates/sources rides the event.
    assert ev["content"] == ""
    assert not any("added_at" in json.dumps(t) for t in ev["tags"])


# ============================================================== §9 vector 2
def test_vector2_prune_on_write_no_orphans(tmp_path):
    """§9 vector 2: mute_meta is pruned on EVERY state write — unmute one
    leaves exactly the other entry; unmute-all leaves nothing."""
    db = _db(tmp_path)
    fc, mute_user, unmute_user, unmute_all = _mute_user(db)

    mute_user(fc, PEER_A)
    mute_user(fc, PEER_B)
    assert set(db.get_mute_meta()) == {PEER_A, PEER_B}

    assert unmute_user(fc, PEER_A) is True
    assert set(db.get_mute_meta()) == {PEER_B}  # A's stamp is gone

    mute_user(fc, PEER_C)
    assert set(db.get_mute_meta()) == {PEER_B, PEER_C}
    assert unmute_all(fc) is True
    assert db.get_mute_meta() == {}
    assert db.get_mute_state()["p"] == set()


# ============================================================== §9 vector 3
def test_vector3_own_tier_filters_with_both_flags_off(tmp_path):
    """§9 vector 3 / §4.3: with community-shield AND friend-bridge OFF
    (_shield_active_sets() -> None), a post by a pubkeys on the own mute
    list is still hidden by shield_feed_filter()."""
    db = _db(tmp_path)
    win = FakeWindow(db)
    filt = _extract(MAIN_PATH, "MainWindow", "shield_feed_filter")

    # Empty list + flags off: the pre-feature fast path (None) is preserved.
    assert filt(win) is None

    db.get_mute_state()["p"].add(PEER_A)
    db.set_mute_state({"p": {PEER_A}, "word": set(), "t": set(), "e": set()})
    f = filt(win)
    assert f is not None
    hidden = {"pubkey": PEER_A, "tags": "[]", "content": "hello"}
    shown = {"pubkey": PEER_B, "tags": "[]", "content": "hello"}
    assert f(hidden) is True
    assert f(shown) is False


def test_vector3b_own_tier_wins_with_overlay_active(tmp_path):
    """§4.3: with the overlay tier active the filter uses mute_set_match
    with a FRESH own list (not the memoized copy)."""
    db = _db(tmp_path)
    win = FakeWindow(db)
    win._shield_active_sets = lambda: (
        {"p": set(), "word": set(), "t": set(), "e": set()},  # stale memo
        [],  # no resolved overlay sets, but the overlay tier is 'on'
    )
    filt = _extract(MAIN_PATH, "MainWindow", "shield_feed_filter")
    db.set_mute_state({"p": {PEER_A}, "word": set(), "t": set(), "e": set()})
    f = filt(win)
    assert f({"pubkey": PEER_A, "tags": "[]", "content": "x"}) is True


# ============================================================== §9 vector 4
def test_vector4_undo_restores_snapshot_and_republishes(tmp_path):
    """§9 vector 4: the pill's Undo restores the exact pre-mute snapshot
    (db.set_mute_state(snapshot)) and republishes — the p set returns to
    its prior content and the last event no longer carries the muted tag."""
    db = _db(tmp_path)
    fc, mute_user, _, _ = _mute_user(db)

    db.set_mute_state({"p": {PEER_B}, "word": set(), "t": set(), "e": set()})
    snapshot = db.get_mute_state()  # what the pill captures before muting

    assert mute_user(fc, PEER_A) is True
    assert db.get_mute_state()["p"] == {PEER_A, PEER_B}

    # Undo path (profile_view._undo): restore + republish.
    db.set_mute_state(snapshot)
    pub = _extract(CLIENT_PATH, "NostrClient", "publish_mute_list")
    fc.publish_mute_list = lambda: pub(fc)
    fc.publish_mute_list()

    assert db.get_mute_state()["p"] == {PEER_B}
    assert PEER_A not in db.get_mute_meta()  # prune-on-write cleaned it
    last_ev, _ = fc.dispatched[-1]
    p_tags = [t[1] for t in last_ev["tags"] if t[0] == "p"]
    assert p_tags == [PEER_B]


# ============================================================== §9 vector 5
def test_vector5_unmute_all_publishes_exactly_one_event(tmp_path):
    """§9 vector 5 / §5: bulk unmute publishes ONE kind-10000 with an empty
    p set — not N events."""
    db = _db(tmp_path)
    fc, mute_user, _, unmute_all = _mute_user(db)

    for pk in (PEER_A, PEER_B, PEER_C):
        assert mute_user(fc, pk) is True
    assert len(fc.dispatched) == 3

    assert unmute_all(fc) is True
    assert len(fc.dispatched) == 4  # exactly one more
    ev, label = fc.dispatched[-1]
    assert label == "Mute list" and ev["kind"] == 10000
    assert [t for t in ev["tags"] if t[0] == "p"] == []
    assert db.get_mute_state()["p"] == set()
    # Nothing to unmute: no-op, no publish.
    assert unmute_all(fc) is False
    assert len(fc.dispatched) == 4


# ============================================================ §5 edge cases
def test_self_mute_is_a_noop(tmp_path):
    """§5: you cannot mute yourself — defensive no-op at the client seam."""
    db = _db(tmp_path)
    fc, mute_user, _, _ = _mute_user(db)
    assert mute_user(fc, MINE) is False
    assert fc.dispatched == []


def test_remute_is_a_noop_no_duplicate_publish(tmp_path):
    db = _db(tmp_path)
    fc, mute_user, _, _ = _mute_user(db)
    assert mute_user(fc, PEER_A) is True
    assert mute_user(fc, PEER_A) is False
    assert len(fc.dispatched) == 1


def test_unmute_unknown_peer_is_a_noop(tmp_path):
    db = _db(tmp_path)
    fc, _, unmute_user, _ = _mute_user(db)
    assert unmute_user(fc, PEER_A) is False
    assert fc.dispatched == []


def test_mute_meta_tolerates_corrupt_json(tmp_path):
    """The kv is local-only and hand-editable; a corrupt blob must read as
    empty, never raise inside the manager."""
    db = _db(tmp_path)
    db._kv_set("mute_meta", "{not json")
    assert db.get_mute_meta() == {}


# ================================================================== Q3 toast
def test_q3_mute_list_publish_toast_suppressed(tmp_path):
    """Q3 decision: the generic '<label> ✓' publish toast is suppressed for
    the 'Mute list' label (the mute action owns its toast). Other labels
    keep theirs; the failure path is untouched."""
    win = FakeWindow(_db(tmp_path))
    fn = _extract(MAIN_PATH, "MainWindow", "on_publish_result")

    fn(win, None, "e1", True, "", "wss://r.test", "Mute list")
    assert win.toasts == []  # suppressed

    fn(win, None, "e2", True, "", "wss://r.test", "Follow")
    assert len(win.toasts) == 1  # every other label still toasts


# ============================================================ §4.1 badge
def test_dm_badge_excludes_muted_peers(tmp_path):
    """§4.1: total_unread(exclude_peers=...) drops muted peers' unread from
    the sidebar badge (the inbox hides those conversations)."""
    from gnostr.gateway.dm_gateway import SQLiteDMGateway

    gw = SQLiteDMGateway(os.path.join(str(tmp_path), "dm.db"))
    gw.set_our_pubkey(MINE)
    gw.save_event({"id": "r1", "pubkey": PEER_A, "created_at": TS, "content": "hi"})
    gw.save_event({"id": "r2", "pubkey": PEER_B, "created_at": TS, "content": "yo"})
    assert gw.total_unread() == 2
    assert gw.total_unread(exclude_peers={PEER_A}) == 1
    assert gw.total_unread(exclude_peers={PEER_A, PEER_B}) == 0
    gw.close()
