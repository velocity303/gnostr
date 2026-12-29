"""MULTI-ACCOUNT KEYRING (spec multi-account-switching-v1 §A) — tier-1 mock-gi.

Per-pubkey libsecret slots (AccountKey schema: application=gnostr-account +
pubkey), the async load variant on the run_off_main worker pattern, and the
one-time legacy migration (old single entry -> AccountKey slot + registry
row, old entry deleted). Secret/GLib are fakes: conftest mocks gi, so the
real libsecret is never touched.
"""

import threading
import types

import pytest

from gnostr import key_manager as km
from gnostr.key_manager import KeyManager
from gnostr.nostr_utils import get_public_key, hex_to_nsec

PRIV_A = "11" * 32
PUB_A = get_public_key(PRIV_A)
PRIV_B = "22" * 32
PUB_B = get_public_key(PRIV_B)


class FakeSecret:
    """In-memory stand-in for the libsecret module. Slot identity is
    (schema object, attributes) — lookup scoping works exactly like the
    real schema scoping."""

    def __init__(self, store=None):
        self.stored = dict(store or {})

    COLLECTION_DEFAULT = "default"

    @staticmethod
    def _key(schema, attributes):
        return (id(schema), tuple(sorted(attributes.items())))

    def password_store_sync(
        self, schema, attributes, collection, label, value, cancellable
    ):
        self.stored[self._key(schema, attributes)] = value
        return True

    def password_lookup_sync(self, schema, attributes, cancellable):
        return self.stored.get(self._key(schema, attributes))

    def password_clear_sync(self, schema, attributes, cancellable):
        return self.stored.pop(self._key(schema, attributes), None) is not None


def _legacy_seed(nsec):
    """FakeSecret store pre-seeded with the legacy single entry."""
    return {(id(km.SECRET_SCHEMA), (("application", "gnostr"),)): nsec}


@pytest.fixture(autouse=True)
def _fake_glib(monkeypatch):
    # conftest's gi mock makes `except GLib.Error` a TypeError; the keyring
    # methods only touch GLib for the Error class and idle_add.
    monkeypatch.setattr(
        km,
        "GLib",
        types.SimpleNamespace(
            Error=type("GLibError", (Exception,), {}),
            idle_add=lambda fn, *a: fn(*a),
        ),
    )


# -- per-pubkey slots ----------------------------------------------------------


def test_save_load_delete_key_for_roundtrip(monkeypatch):
    monkeypatch.setattr(km, "Secret", FakeSecret())
    nsec = hex_to_nsec(PRIV_A)
    assert KeyManager.save_key_for(PUB_A, nsec) is True
    assert KeyManager.load_key_for(PUB_A) == nsec
    assert KeyManager.load_key_for(PUB_B) is None
    assert KeyManager.delete_key_for(PUB_A) is True
    assert KeyManager.load_key_for(PUB_A) is None
    assert KeyManager.delete_key_for(PUB_A) is False


def test_account_slots_are_scoped_per_pubkey(monkeypatch):
    monkeypatch.setattr(km, "Secret", FakeSecret())
    KeyManager.save_key_for(PUB_A, hex_to_nsec(PRIV_A))
    KeyManager.save_key_for(PUB_B, hex_to_nsec(PRIV_B))
    assert KeyManager.load_key_for(PUB_A) == hex_to_nsec(PRIV_A)
    assert KeyManager.load_key_for(PUB_B) == hex_to_nsec(PRIV_B)
    KeyManager.delete_key_for(PUB_A)
    assert KeyManager.load_key_for(PUB_A) is None
    assert KeyManager.load_key_for(PUB_B) == hex_to_nsec(PRIV_B)


def test_key_for_rejects_empty_pubkey(monkeypatch):
    monkeypatch.setattr(km, "Secret", FakeSecret())
    assert KeyManager.save_key_for("", "nsec-x") is False
    assert KeyManager.load_key_for(None) is None
    assert KeyManager.delete_key_for("  ") is False


def test_legacy_statics_still_work(monkeypatch):
    # Migration window: the old single-entry API stays functional (§A).
    monkeypatch.setattr(km, "Secret", FakeSecret())
    assert KeyManager.save_key("nsec-legacy") is True
    assert KeyManager.load_key() == "nsec-legacy"
    assert KeyManager.delete_key() is True
    assert KeyManager.load_key() is None


# -- async variant (worker-thread pattern, spec §A) ----------------------------


def test_load_key_for_async_delivers_on_idle(monkeypatch):
    monkeypatch.setattr(km, "Secret", FakeSecret())
    nsec = hex_to_nsec(PRIV_A)
    KeyManager.save_key_for(PUB_A, nsec)
    done = threading.Event()
    vals = []
    t = km.load_key_for_async(PUB_A, lambda v: (vals.append(v), done.set()))
    t.join(5)
    assert done.is_set()
    assert vals == [nsec]


def test_load_key_for_async_missing_key_delivers_none(monkeypatch):
    monkeypatch.setattr(km, "Secret", FakeSecret())
    done = threading.Event()
    vals = []
    t = km.load_key_for_async(PUB_B, lambda v: (vals.append(v), done.set()))
    t.join(5)
    assert done.is_set()
    assert vals == [None]


# -- legacy migration (spec §A) -------------------------------------------------


def test_migrate_legacy_moves_entry_and_registry(monkeypatch):
    nsec = hex_to_nsec(PRIV_A)
    monkeypatch.setattr(km, "Secret", FakeSecret(_legacy_seed(nsec)))
    added = []
    assert km.migrate_legacy_key({}, added.append) == PUB_A
    assert KeyManager.load_key_for(PUB_A) == nsec
    assert KeyManager.load_key() is None  # old entry deleted
    assert added == [PUB_A]


def test_migrate_legacy_noop_when_registry_nonempty(monkeypatch):
    fake = FakeSecret(_legacy_seed(hex_to_nsec(PRIV_A)))
    monkeypatch.setattr(km, "Secret", fake)
    added = []
    assert km.migrate_legacy_key({PUB_B: {}}, added.append) is None
    assert KeyManager.load_key() == hex_to_nsec(PRIV_A)  # untouched
    assert added == []


def test_migrate_legacy_noop_without_old_entry(monkeypatch):
    monkeypatch.setattr(km, "Secret", FakeSecret())

    def _no_add(_pk):
        pytest.fail("must not register anything")

    assert km.migrate_legacy_key({}, _no_add) is None


def test_migrate_legacy_accepts_raw_hex_entry(monkeypatch):
    # Older installs may have stored the raw hex key instead of nsec.
    monkeypatch.setattr(km, "Secret", FakeSecret(_legacy_seed(PRIV_A)))
    added = []
    assert km.migrate_legacy_key({}, added.append) == PUB_A
    assert KeyManager.load_key_for(PUB_A) == PRIV_A
    assert added == [PUB_A]
