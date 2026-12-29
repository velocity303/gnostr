"""ACCOUNT REGISTRY (spec multi-account-switching-v1 §B) — tier-1 mock-gi.

Device-level accounts_registry + current_account in config.json: persisted
regardless of which account is bound (device state, unlike the accounts:<pk>
buckets), list_accounts() joins registry rows with profiles-table metadata
sorted last_used desc, and set_keys registers/touches the signing account.
"""

import json

from test_relay_settings_ui import FakeClient

PK_A = "aa" * 32
PK_B = "bb" * 32
PRIV = "11" * 32


def _cfg(c):
    with open(c.config_file) as f:
        return json.load(f)


# -- persistence (device state survives unbind) --------------------------------


def test_registry_persists_unbound():
    c = FakeClient()
    assert c.add_account(PK_A) is True
    assert c.add_account(PK_A) is False  # idempotent: touch only
    data = _cfg(c)
    row = data["accounts_registry"][PK_A]
    assert row["added_at"] and row["last_used"]
    assert "accounts" not in data  # no bound account -> no bucket written


def test_current_account_survives_unbind():
    c = FakeClient()
    c.set_keys(PK_A, PRIV)
    assert c.current_account == PK_A
    c.set_keys(None, None)
    data = _cfg(c)
    assert data["current_account"] == PK_A
    assert PK_A in data["accounts_registry"]


def test_load_config_restores_device_state():
    c = FakeClient()
    c.set_keys(PK_A, PRIV)
    c.global_relay_entries = [
        {"url": "wss://g.example", "roles": ["read"], "enabled": True, "global": True}
    ]
    c.save_config()
    c2 = FakeClient()
    c2.config_file = c.config_file
    c2.load_config()
    assert c2.current_account == PK_A
    assert PK_A in c2.accounts_registry
    assert c2.global_relay_entries[0]["url"] == "wss://g.example"
    assert c2.global_relay_entries[0]["global"] is True


# -- helpers --------------------------------------------------------------------


def test_touch_and_remove_account():
    c = FakeClient()
    c.add_account(PK_A)
    c.set_current_account(PK_A)
    assert c.touch_account(PK_A) is True
    assert c.touch_account(PK_B) is False  # unknown row
    c.remove_account_row(PK_A)
    assert c.current_account is None  # pointed at the removed account
    assert PK_A not in c.accounts_registry
    data = _cfg(c)
    assert PK_A not in data["accounts_registry"]
    assert "current_account" not in data


def test_set_current_account_none_clears():
    c = FakeClient()
    c.add_account(PK_A)
    c.set_current_account(PK_A)
    c.set_current_account(None)
    assert c.current_account is None
    assert "current_account" not in _cfg(c)


# -- list_accounts join + order --------------------------------------------------


def test_list_accounts_join_and_order():
    c = FakeClient()
    c.add_account(PK_A)
    c.add_account(PK_B)
    c.accounts_registry[PK_A]["last_used"] = 100
    c.accounts_registry[PK_B]["last_used"] = 200
    c.db.get_profile = lambda pk: {
        "name": "acct-" + pk[:2],
        "display_name": None,
        "picture": "pic-" + pk[:2],
    }
    rows = c.list_accounts()
    assert [r["pubkey"] for r in rows] == [PK_B, PK_A]  # last_used desc
    assert rows[0]["name"] == "acct-bb"
    assert rows[0]["picture"] == "pic-bb"
    assert rows[0]["last_used"] == 200


def test_list_accounts_survives_profile_errors():
    c = FakeClient()
    c.add_account(PK_A)

    def _boom(_pk):
        raise RuntimeError("db down")

    c.db.get_profile = _boom
    rows = c.list_accounts()
    assert [r["pubkey"] for r in rows] == [PK_A]  # row still listed
    assert "name" not in rows[0]


def test_list_accounts_empty_registry():
    c = FakeClient()
    assert c.list_accounts() == []


# -- set_keys wiring (spec §B) ----------------------------------------------------


def test_set_keys_registers_and_touches():
    c = FakeClient()
    c.set_keys(PK_A, PRIV)
    assert PK_A in c.accounts_registry
    assert c.current_account == PK_A
    c.set_keys(PK_B, PRIV)
    assert c.current_account == PK_B
    assert PK_A in c.accounts_registry  # A stays on the roster
    data = _cfg(c)
    assert data["accounts_registry"][PK_A]["last_used"]
    assert data["accounts_registry"][PK_B]["last_used"]
