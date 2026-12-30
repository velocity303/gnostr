"""GNOSTR-RELAYCFG-R2 — monotonic relay_list_ts publish clock (10002/10050).

Spec: docs/specs/relay-config-ordering-truth-v1.md §4 (publish-clock) and
§7 R2. Vector V3 (§6): floor relay_list_ts=1767000000 with now=1767000000 ->
event created_at=1767000001 and the floor persists; floor = now+7200 -> the
poison guard resets the floor to 0 and the event stamps now. Both stamp sites
(publish_relay_list / publish_dm_relay_list) share the ONE floor, so a 10002
and a 10050 published in the same second can never tie (D5 divergence).

Harness: tier-1 ast-extract (same pattern as test_global_relays /
test_relay_settings_ui) with a scripted fake `time` in the exec namespace and
a dict-backed floor db — no wall-clock sleeps, byte-deterministic. The real
Database seam is exercised separately (kv roundtrip + per-account scoping).
"""

import ast
import os
import types

from unittest.mock import MagicMock

from test_relay_settings_ui import _NS  # real client.py globals (fake GLib)

_TESTS = os.path.dirname(os.path.abspath(__file__))
_CLIENT_PATH = os.path.abspath(os.path.join(_TESTS, "..", "src", "gnostr", "client.py"))

_NOW = [1_767_000_000]  # scripted wall clock (V3's fixed now)


class _FakeTime:
    @staticmethod
    def time():
        return _NOW[0]


def _extract(*names):
    """Bind the named NostrClient methods to a fake self via ast-extract."""
    src = open(_CLIENT_PATH, encoding="utf-8").read()
    cls = next(
        n
        for n in ast.parse(src).body
        if isinstance(n, ast.ClassDef) and n.name == "NostrClient"
    )
    fns = [
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in set(names)
    ]
    assert len(fns) == len(names), f"missing {set(names)} in client.py"
    ns = dict(_NS)
    ns["time"] = _FakeTime  # the extracted clock reads the scripted now
    exec(compile(ast.Module(body=fns, type_ignores=[]), _CLIENT_PATH, "exec"), ns)
    return {n: ns[n] for n in names}


class FloorDb:
    """Dict-backed stand-in for the db.get/set_relay_list_ts seam."""

    def __init__(self, floor=0):
        self.floor = int(floor)
        self.sets = []

    def get_relay_list_ts(self):
        return self.floor

    def set_relay_list_ts(self, ts):
        self.floor = int(ts)
        self.sets.append(int(ts))


class Pub10002:
    """Fake self for the kind-10002 stamp site."""

    def __init__(self, db):
        self.db = db
        self.my_pubkey = "a" * 64
        self.relay_entries = [
            {"url": "wss://read.example", "read": True, "write": False},
            {"url": "wss://write.example", "read": False, "write": True},
        ]
        self.signed = []

    def _can_sign(self):
        return True

    def _effective_relay_entries(self):
        return self.relay_entries

    def _dispatch_signed(self, event, label, after=None):
        self.signed.append((event, label))


class Pub10050:
    """Fake self for the kind-10050 stamp site (real sign_event runs)."""

    def __init__(self, db):
        self.db = db
        self.my_privkey = "b" * 64
        self.my_pubkey = "a" * 64
        self.published = []
        self.tracked = []

    def dm_relay_defaults(self):
        return ["wss://dm.example"]

    def publish(self, event):
        self.published.append(event)
        return ["wss://dm.example"]

    def _track_publish(self, event, label, sent_urls=None):
        self.tracked.append((event, label, sent_urls))


_METHODS = _extract(
    "publish_relay_list", "publish_dm_relay_list", "_relay_list_clock_ts"
)


def _client10002(db):
    c = Pub10002(db)
    for name in ("publish_relay_list", "_relay_list_clock_ts"):
        setattr(c, name, _METHODS[name].__get__(c))
    return c


def _client10050(db):
    c = Pub10050(db)
    for name in ("publish_dm_relay_list", "_relay_list_clock_ts"):
        setattr(c, name, _METHODS[name].__get__(c))
    return c


# ---------------------------------------------------------------------------
# V3 (§6): floor == now -> created_at = now + 1, floor persists
# ---------------------------------------------------------------------------


def test_v3_floor_at_now_stamps_plus_one_and_persists():
    _NOW[0] = 1_767_000_000
    db = FloorDb(1_767_000_000)
    c = _client10002(db)
    c.publish_relay_list()
    event, label = c.signed[0]
    assert label == "Relay list"
    assert event["kind"] == 10002
    assert event["created_at"] == 1_767_000_001
    assert db.floor == 1_767_000_001  # floor persists at stamp time


# ---------------------------------------------------------------------------
# V3 (§6): floor = now + 7200 -> poison guard resets to 0, stamps now
# ---------------------------------------------------------------------------


def test_v3_poison_guard_resets_floor_and_stamps_now():
    _NOW[0] = 1_767_000_000
    db = FloorDb(1_767_000_000 + 7200)
    c = _client10002(db)
    c.publish_relay_list()
    event, _ = c.signed[0]
    assert event["created_at"] == 1_767_000_000
    assert db.floor == 0  # poisoned floor wiped, chain restarts at now


def test_poison_boundary_exactly_3600_is_not_poison():
    # Guard fires only ABOVE now + 3600 — a legitimate clock skew of exactly
    # an hour keeps the floor (max(now, floor+1) still applies).
    _NOW[0] = 1_767_000_000
    db = FloorDb(1_767_003_600)
    c = _client10002(db)
    c.publish_relay_list()
    event, _ = c.signed[0]
    assert event["created_at"] == 1_767_003_601
    assert db.floor == 1_767_003_601


def test_poison_guard_fires_at_3601():
    _NOW[0] = 1_767_000_000
    db = FloorDb(1_767_003_601)
    c = _client10002(db)
    c.publish_relay_list()
    event, _ = c.signed[0]
    assert event["created_at"] == 1_767_000_000
    assert db.floor == 0


# ---------------------------------------------------------------------------
# Fresh floor (no prior publish): plain-now stamp, floor becomes now
# ---------------------------------------------------------------------------


def test_fresh_floor_stamps_now_and_seeds_floor():
    _NOW[0] = 1_767_000_000
    db = FloorDb(0)
    c = _client10002(db)
    c.publish_relay_list()
    event, _ = c.signed[0]
    assert event["created_at"] == 1_767_000_000
    assert db.floor == 1_767_000_000


# ---------------------------------------------------------------------------
# D5 fix: the two kinds share ONE floor — same-second publishes never tie
# ---------------------------------------------------------------------------


def test_10002_then_10050_same_second_never_tie():
    _NOW[0] = 1_767_000_000
    db = FloorDb(0)
    c1 = _client10002(db)
    c2 = _client10050(db)
    c1.publish_relay_list()
    c2.publish_dm_relay_list()
    e10002 = c1.signed[0][0]
    e10050 = c2.published[0]
    assert e10002["created_at"] == 1_767_000_000
    assert e10050["created_at"] == 1_767_000_001  # strictly newer, no tie
    assert db.floor == 1_767_000_001


def test_poison_guard_on_10050_site():
    _NOW[0] = 1_767_000_000
    db = FloorDb(1_767_007_200)
    c = _client10050(db)
    assert c.publish_dm_relay_list() is True
    assert c.published[0]["kind"] == 10050
    assert c.published[0]["created_at"] == 1_767_000_000
    assert db.floor == 0


# ---------------------------------------------------------------------------
# Pre-R2 fake compatibility: a db without the seam keeps the historical
# plain-now stamp (MagicMock get returns a non-int -> int() TypeError path)
# ---------------------------------------------------------------------------


def test_missing_db_seam_falls_back_to_plain_now():
    _NOW[0] = 1_767_000_000
    c = _client10002(MagicMock())
    c.publish_relay_list()
    assert c.signed[0][0]["created_at"] == 1_767_000_000


# ---------------------------------------------------------------------------
# Real Database seam: kv roundtrip + per-account scoping (acct: prefix)
# ---------------------------------------------------------------------------


def test_database_floor_roundtrip_and_account_scoping(tmp_path, monkeypatch):
    import gnostr.database as dbmod

    monkeypatch.setattr(
        dbmod, "GLib", types.SimpleNamespace(get_user_data_dir=lambda: str(tmp_path))
    )
    db = dbmod.Database()
    assert db.get_relay_list_ts() == 0
    db.bind_account("aa" * 32)
    db.set_relay_list_ts(1_767_000_001)
    assert db.get_relay_list_ts() == 1_767_000_001
    db.bind_account("bb" * 32)
    assert db.get_relay_list_ts() == 0  # account B never inherits A's floor
    db.set_relay_list_ts(42)
    db.bind_account("aa" * 32)
    assert db.get_relay_list_ts() == 1_767_000_001  # A's floor survived


# ---------------------------------------------------------------------------
# Source pin: both stamp sites use the clock (no site may regress to
# time.time()) and the poison guard constant is 3600.
# ---------------------------------------------------------------------------


def test_both_stamp_sites_use_the_clock():
    src = open(_CLIENT_PATH, encoding="utf-8").read()
    cls = next(
        n
        for n in ast.parse(src).body
        if isinstance(n, ast.ClassDef) and n.name == "NostrClient"
    )
    for meth, kind in (("publish_relay_list", 10002), ("publish_dm_relay_list", 10050)):
        fn = next(
            n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == meth
        )
        text = ast.unparse(fn)
        assert "_relay_list_clock_ts()" in text, meth
        # ast.unparse normalizes dict keys to single quotes
        assert "'created_at': int(time.time())" not in text, meth
        assert f"'kind': {kind}" in text, meth
    clock = next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "_relay_list_clock_ts"
    )
    assert "now + 3600" in ast.unparse(clock)
