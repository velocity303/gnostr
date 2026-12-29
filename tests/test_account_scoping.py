"""ACCOUNT SCOPING (spec nipw-accounts-v1 §2) — tier-1 mock-gi.

P1 hygiene: kv buckets, group membership, outbox rows and relay config are
owned by the signed-in account. A second account on the same install must
see none of it, legacy (unbound) state is adopted exactly once by the first
account that binds, and purge_account wipes one account without touching
the other or the shared public caches.
"""

import json

import pytest

from gnostr.database import Database
from gnostr.gateway.groups_gateway import SQLiteGroupsGateway

from test_relay_settings_ui import FakeClient

PK_A = "aa" * 32
PK_B = "bb" * 32


@pytest.fixture
def db(tmp_path, monkeypatch):
    import gnostr.database as gdb

    class _GLib:
        def get_user_data_dir(self):
            return str(tmp_path)

    monkeypatch.setattr(gdb, "GLib", _GLib())
    return Database()


@pytest.fixture
def gw(tmp_path):
    g = SQLiteGroupsGateway(str(tmp_path / "g.db"))
    g.init_db()
    return g


# -- kv buckets ---------------------------------------------------------------


def test_kv_buckets_are_account_scoped(db):
    db.bind_account(PK_A)
    db._kv_set("muted_pubkeys", "a-data")
    db.bind_account(PK_B)
    assert db._kv_get("muted_pubkeys") is None
    db._kv_set("muted_pubkeys", "b-data")
    db.bind_account(PK_A)
    assert db._kv_get("muted_pubkeys") == "a-data"
    db.bind_account(PK_B)
    assert db._kv_get("muted_pubkeys") == "b-data"


def test_legacy_kv_migrates_to_first_bind_only(db):
    # pre-upgrade rows live under the raw (unbound) key
    db._kv_set("followed-pubkeys", "legacy")
    db.bind_account(PK_A)
    assert db._kv_get("followed-pubkeys") == "legacy"
    db.bind_account(PK_B)
    assert db._kv_get("followed-pubkeys") is None
    db.bind_account(PK_A)
    assert db._kv_get("followed-pubkeys") == "legacy"


# -- outbox --------------------------------------------------------------------


def test_outbox_never_flushes_under_the_wrong_account(db):
    db.bind_account(PK_A)
    db.save_outbox({"id": "e1", "kind": 1, "content": "hi"}, "post")
    db.bind_account(PK_B)
    assert db.list_outbox() == []
    assert db.outbox_count() == 0
    db.bind_account(PK_A)
    rows = db.list_outbox()
    assert [r["id"] for r in rows] == ["e1"]


def test_legacy_outbox_backfills_to_first_bind(db):
    db.save_outbox({"id": "e0", "kind": 1, "content": "x"}, "post")  # unbound
    db.bind_account(PK_A)
    assert [r["id"] for r in db.list_outbox()] == ["e0"]
    db.bind_account(PK_B)
    assert db.list_outbox() == []


def test_reset_attempts_is_account_scoped(db):
    db.bind_account(PK_A)
    db.save_outbox({"id": "e1", "kind": 1, "content": "hi"}, "post")
    db.bump_outbox_attempt("e1", "boom")
    db.bind_account(PK_B)
    assert db.reset_outbox_attempts() == 0
    db.bind_account(PK_A)
    assert db.reset_outbox_attempts() == 1


# -- group membership -----------------------------------------------------------


def test_membership_is_account_scoped(gw):
    gw.bind_account(PK_A)
    gw.set_membership("wss://r.example", "abc", "member")
    assert gw.get_membership("wss://r.example", "abc") == "member"
    gw.bind_account(PK_B)
    assert gw.get_membership("wss://r.example", "abc") is None
    # both accounts may join the same group independently
    gw.set_membership("wss://r.example", "abc", "pending")
    gw.bind_account(PK_A)
    assert gw.get_membership("wss://r.example", "abc") == "member"
    gw.bind_account(PK_B)
    assert gw.get_membership("wss://r.example", "abc") == "pending"


def test_legacy_membership_backfills_to_first_bind(gw):
    gw.conn.execute(
        "INSERT INTO group_membership (pubkey, relay, group_id, state, updated_at)"
        " VALUES ('', 'wss://r.example', 'legacy', 'member', 1)"
    )
    gw.conn.commit()
    gw.bind_account(PK_A)
    assert gw.get_membership("wss://r.example", "legacy") == "member"
    gw.bind_account(PK_B)
    assert gw.get_membership("wss://r.example", "legacy") is None


def test_membership_migration_is_idempotent(gw):
    # second init_db on an already-scoped table must not raise or lose rows
    gw.bind_account(PK_A)
    gw.set_membership("wss://r.example", "abc", "member")
    gw.init_db()
    assert gw.get_membership("wss://r.example", "abc") == "member"


# -- purge ----------------------------------------------------------------------


def test_purge_wipes_one_account_only(db):
    db.bind_account(PK_A)
    db._kv_set("muted_pubkeys", "a-data")
    db.save_outbox({"id": "e1", "kind": 1, "content": "x"}, "post")
    db.bind_account(PK_B)
    db._kv_set("muted_pubkeys", "b-data")
    removed = db.purge_account(PK_A)
    assert removed >= 2
    assert db._kv_get("muted_pubkeys") == "b-data"  # B untouched
    db.bind_account(PK_A)
    assert db._kv_get("muted_pubkeys") is None
    assert db.list_outbox() == []


def test_gateway_purge_wipes_one_account_only(gw):
    gw.bind_account(PK_A)
    gw.set_membership("wss://r.example", "g1", "member")
    gw.bind_account(PK_B)
    gw.set_membership("wss://r.example", "g2", "member")
    assert gw.purge_account(PK_A) == 1
    assert gw.get_membership("wss://r.example", "g2") == "member"
    gw.bind_account(PK_A)
    assert gw.get_membership("wss://r.example", "g1") is None


# -- relay config (per-account config.json buckets) ------------------------------


def test_relay_config_is_per_account(tmp_path):
    c = FakeClient()
    c.config_file = str(tmp_path / "config.json")
    c.my_pubkey = PK_A
    c.relay_entries = [
        {"url": "wss://a.example", "roles": ["read", "write"], "enabled": True}
    ]
    c.save_config()
    c.my_pubkey = PK_B
    c.relay_entries = [
        {"url": "wss://b.example", "roles": ["read", "write"], "enabled": True}
    ]
    c.save_config()
    data = json.load(open(c.config_file))
    assert set(data["accounts"]) == {PK_A, PK_B}
    assert data["accounts"][PK_A]["relay_entries"][0]["url"] == "wss://a.example"
    assert data["accounts"][PK_B]["relay_entries"][0]["url"] == "wss://b.example"
    # reload as A: A's set comes back, not B's
    c2 = FakeClient()
    c2.config_file = c.config_file
    c2.my_pubkey = PK_A
    c2.load_config()
    c2._apply_account_config(PK_A)
    assert c2.relay_entries[0]["url"] == "wss://a.example"


def test_legacy_config_adopted_by_first_account(tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"relays": ["wss://legacy.example"]}))
    c = FakeClient()
    c.config_file = str(cfg)
    c.load_config()  # legacy flat list -> entries (unbound migration)
    c.my_pubkey = PK_A
    c._apply_account_config(PK_A)
    assert c.relay_entries[0]["url"] == "wss://legacy.example"
    data = json.load(open(cfg))
    assert data["accounts"][PK_A]["relay_entries"][0]["url"] == "wss://legacy.example"
    # a second account starts on the device defaults, not A's set
    c.my_pubkey = PK_B
    c._apply_account_config(PK_B)
    urls = [e["url"] for e in c.relay_entries]
    assert "wss://legacy.example" not in urls
    assert urls  # defaults are non-empty


def test_logout_restores_pre_login_view(tmp_path):
    c = FakeClient()
    c.config_file = str(tmp_path / "config.json")
    c.my_pubkey = PK_A
    c.relay_entries = [
        {"url": "wss://a.example", "roles": ["read", "write"], "enabled": True}
    ]
    c.save_config()
    c.my_pubkey = None
    c._apply_account_config(None)
    urls = [e["url"] for e in c.relay_entries]
    assert "wss://a.example" not in urls and urls


def test_purge_account_removes_config_bucket(tmp_path):
    c = FakeClient()
    c.config_file = str(tmp_path / "config.json")
    c.my_pubkey = PK_A
    c.relay_entries = [
        {"url": "wss://a.example", "roles": ["read", "write"], "enabled": True}
    ]
    c.save_config()
    c.my_pubkey = PK_B
    c.save_config()
    c.my_pubkey = None  # logout ordering: purge runs after unbind
    c.purge_account(PK_A)
    data = json.load(open(c.config_file))
    assert PK_A not in data.get("accounts", {})
    assert PK_B in data["accounts"]


def test_switch_roundtrip_keeps_both_buckets():
    # multi-account-switching-v1 §Tests: an A->B->A round-trip keeps both
    # accounts' buckets (and registry rows) intact — switching never wipes
    # the account you switch away from.
    c = FakeClient()
    c.set_keys(PK_A, None)
    c.add_relay_entry("wss://a-only.example")
    c.set_keys(PK_B, None)
    c.add_relay_entry("wss://b-only.example")
    c.set_keys(PK_A, None)
    urls_a = {e["url"] for e in c.relay_entries}
    assert "wss://a-only.example" in urls_a
    assert "wss://b-only.example" not in urls_a
    data = json.load(open(c.config_file))
    assert PK_A in data["accounts"] and PK_B in data["accounts"]
    assert PK_A in data["accounts_registry"] and PK_B in data["accounts_registry"]
    assert data["current_account"] == PK_A
