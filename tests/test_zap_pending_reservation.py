"""GNOSTR-MONEY-BUDGET: atomic pending-reservation tests.

Covers the two frontier money-path holes closed by the pending-reservation
mechanism (db.reserve_zap_payment — BEGIN IMMEDIATE re-check of the month
sum INCLUDING outstanding pending, then INSERT):

1. TOCTOU — two concurrent zaps to DIFFERENT invoices both used to run a
   plain SELECT-sum check_budget() seeing the same `spent`, both pass, both
   settle → monthly cap exceeded. The atomic reserve now admits exactly one.
2. Crash/timeout desync — a pay that settled (or may have settled) but died
   before _record_paid used to make the spend permanently budget-invisible.
   The reservation stays pending, keeps the spend budget-visible, and the
   stale-pending sweep on next connect reconciles it via lookup_invoice.
"""

import os
import sqlite3
import threading

import pytest

from gnostr.wallet.backend import (InsufficientBalanceError,  # noqa: E402
                                   PaymentFailedError, QuotaExceededError,
                                   WalletError, WalletTimeoutError)
from gnostr.wallet.budget import check_budget, month_key, month_spent_sats
from test_nwc_backend import FakeWallet, _backend

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


@pytest.fixture
def vectors():
    import json

    with open(os.path.join(FIXTURES, "zap_test_vectors.json")) as f:
        return json.load(f)


@pytest.fixture
def db():
    from gnostr.database import Database

    d = Database.__new__(Database)
    d.conn = sqlite3.connect(":memory:", check_same_thread=False)
    d.lock = threading.Lock()
    cur = d.conn.cursor()
    cur.execute(
        "CREATE TABLE paid_invoices (bolt11 TEXT PRIMARY KEY, paid_at INTEGER,"
        " amount_msat INTEGER)"
    )
    cur.execute("CREATE TABLE zap_ledger (month TEXT, bolt11 TEXT, sats INTEGER)")
    # GNOSTR-MONEY-BUDGET: pending-reservation table (init_db creates it;
    # hand-built test schemas must mirror it)
    cur.execute(
        "CREATE TABLE zap_pending (bolt11 TEXT PRIMARY KEY, month TEXT,"
        " sats INTEGER, created_at INTEGER)"
    )
    d.conn.commit()
    return d


def _inv(vectors, suffix="0"):
    # bolt11_amount_sats parses the amount prefix of a FULL bolt11 (lnbc...);
    # the fixture hrp alone ("10u") would parse to None and skip the guard.
    return "lnbc" + vectors["bolt11_hrp_1000_sats"] + "1q" + suffix * 500


# -- hole 1: TOCTOU race -----------------------------------------------------------


def test_concurrent_zaps_budget_fits_only_one(vectors, db):
    """Two threads paying DIFFERENT invoices against a budget that fits
    exactly one: exactly one QuotaExceededError. The budget check and the
    reservation are one BEGIN IMMEDIATE transaction, so the second thread
    re-checks the month sum INCLUDING the first thread's pending row."""
    wallet = FakeWallet(vectors)
    be = _backend(vectors, wallet)
    be.db = db
    be._budget_sats = 1000  # fits exactly one 1000-sat invoice
    be._encryption = "nip44"
    be._capabilities = ["pay_invoice", "lookup_invoice"]
    inv_a = _inv(vectors, "0")
    inv_b = _inv(vectors, "1")
    be.connect()  # pre-connect so both threads share one transport
    barrier = threading.Barrier(2, timeout=5)
    results = {}

    def pay(name, invoice):
        try:
            barrier.wait()
            results[name] = ("ok", be.pay_invoice(invoice))
        except QuotaExceededError:
            results[name] = ("quota", None)

    threads = [
        threading.Thread(target=pay, args=(n, i))
        for n, i in (("a", inv_a), ("b", inv_b))
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
        assert not t.is_alive()

    kinds = [r[0] for r in results.values()]
    assert kinds.count("ok") == 1, results
    assert kinds.count("quota") == 1, results
    # exactly one invoice reached the wallet, exactly one ledger row,
    # no dangling reservation, and the cap is not exceeded
    assert len(wallet.paid) == 1
    assert wallet.paid[0] in (inv_a, inv_b)
    assert db.is_invoice_paid(wallet.paid[0])
    assert db.get_pending_reservations() == []
    assert month_spent_sats(db) == 1000


# -- hole 2: crash/timeout desync --------------------------------------------------


def test_crash_between_pay_and_settle_keeps_reservation(vectors, db, monkeypatch):
    """Simulated power-off: the wallet settled but the process died before
    _record_paid. The pending row keeps the spend budget-visible — the next
    check_budget counts it (old code under-counted the month forever)."""
    wallet = FakeWallet(vectors)
    be = _backend(vectors, wallet)
    be.db = db
    be._budget_sats = 5000
    be._encryption = "nip44"
    be._capabilities = ["pay_invoice", "lookup_invoice"]
    bolt11 = _inv(vectors)

    def crash(*args, **kwargs):
        raise RuntimeError("simulated process death after pay_invoice")

    monkeypatch.setattr(be, "_record_paid", crash)
    with pytest.raises(RuntimeError):
        be.pay_invoice(bolt11)

    assert wallet.paid == [bolt11]  # the wallet DID settle
    pending = db.get_pending_reservations()
    assert len(pending) == 1
    assert pending[0][0] == bolt11 and pending[0][2] == 1000
    assert month_spent_sats(db) == 1000  # budget-visible despite no ledger row
    assert not db.is_invoice_paid(bolt11)
    with pytest.raises(QuotaExceededError):
        check_budget(db, 3500, 4000)  # 4000 left, pending 1000 + 3500 > 4000


def test_timeout_keeps_reservation(vectors, db):
    """WalletTimeoutError: the wallet may have settled before the timeout
    fired — the reservation stays pending (conservative), never silently
    dropped."""
    wallet = FakeWallet(vectors, silent=True)
    be = _backend(vectors, wallet)
    be.db = db
    be._budget_sats = 5000
    be.timeout_s = 0.3
    be._encryption = "nip44"
    be._capabilities = ["pay_invoice", "lookup_invoice"]
    bolt11 = _inv(vectors)
    with pytest.raises(WalletTimeoutError):
        be.pay_invoice(bolt11)
    pending = db.get_pending_reservations()
    assert len(pending) == 1 and pending[0][0] == bolt11
    assert month_spent_sats(db) == 1000
    assert not db.is_invoice_paid(bolt11)


@pytest.mark.parametrize(
    "code,exc",
    [
        ("PAYMENT_FAILED", PaymentFailedError),
        ("INSUFFICIENT_BALANCE", InsufficientBalanceError),
        ("QUOTA_EXCEEDED", QuotaExceededError),
    ],
)
def test_definitive_failure_removes_reservation(vectors, db, code, exc):
    """Definitive terminal errors: the wallet will not settle this invoice,
    so the reservation is dropped — the cap is not consumed by a pay that
    never happened."""
    wallet = FakeWallet(vectors, fail=code)
    be = _backend(vectors, wallet)
    be.db = db
    be._budget_sats = 5000
    be._encryption = "nip44"
    be._capabilities = ["pay_invoice", "lookup_invoice"]
    bolt11 = _inv(vectors)
    with pytest.raises(exc):
        be.pay_invoice(bolt11)
    assert db.get_pending_reservations() == []
    assert month_spent_sats(db) == 0


def test_ambiguous_failure_keeps_reservation(vectors, db):
    """An unclassified WalletError (the wallet might have paid): the
    reservation stays pending until the sweep confirms — conservative."""
    wallet = FakeWallet(vectors, fail="INTERNAL")
    be = _backend(vectors, wallet)
    be.db = db
    be._budget_sats = 5000
    be._encryption = "nip44"
    be._capabilities = ["pay_invoice", "lookup_invoice"]
    bolt11 = _inv(vectors)
    with pytest.raises(WalletError):
        be.pay_invoice(bolt11)
    pending = db.get_pending_reservations()
    assert len(pending) == 1 and pending[0][0] == bolt11


# -- Guard 3: reconcile-first on failed lookup -------------------------------------


def test_failed_lookup_with_pending_refuses_repay(vectors, db):
    """Guard 3: lookup failure + prior pending reservation = the invoice
    may already be settled (crash desync) — refuse to re-pay and keep the
    row for the sweep. The old code silently proceeded to pay."""
    wallet = FakeWallet(vectors, fail="UNAUTHORIZED")
    be = _backend(vectors, wallet)
    be.db = db
    be._budget_sats = 5000
    be._encryption = "nip44"
    be._capabilities = ["pay_invoice", "lookup_invoice"]
    bolt11 = _inv(vectors)
    assert db.reserve_zap_payment(bolt11, month_key(), 1000, 5000) is True
    with pytest.raises(WalletError):
        be.pay_invoice(bolt11)
    assert wallet.paid == []  # never re-paid
    pending = db.get_pending_reservations()
    assert len(pending) == 1 and pending[0][0] == bolt11


# -- stale-pending sweep on next connect -------------------------------------------


def test_sweep_records_settled_reservation_on_connect(vectors, db):
    wallet = FakeWallet(vectors, settled=True)
    be = _backend(vectors, wallet)
    be.db = db
    be._encryption = "nip44"  # skip the info probe; gate passes (caps None)
    bolt11 = _inv(vectors)
    assert db.reserve_zap_payment(bolt11, month_key(), 1000, 5000) is True
    be.connect()
    assert db.is_invoice_paid(bolt11)  # spend recorded
    assert db.get_pending_reservations() == []  # same-tx clear
    assert month_spent_sats(db) == 1000  # counted once, not twice


def test_sweep_clears_confirmed_unknown(vectors, db):
    wallet = FakeWallet(vectors, settled=False)  # lookup: not settled
    be = _backend(vectors, wallet)
    be.db = db
    be._encryption = "nip44"
    bolt11 = _inv(vectors)
    assert db.reserve_zap_payment(bolt11, month_key(), 1000, 5000) is True
    be.connect()
    assert db.get_pending_reservations() == []  # confirmed-unknown -> clear
    assert not db.is_invoice_paid(bolt11)
    assert month_spent_sats(db) == 0


def test_sweep_keeps_pending_when_lookup_fails(vectors, db):
    wallet = FakeWallet(vectors, fail="UNAUTHORIZED")
    be = _backend(vectors, wallet)
    be.db = db
    be._encryption = "nip44"
    bolt11 = _inv(vectors)
    assert db.reserve_zap_payment(bolt11, month_key(), 1000, 5000) is True
    be.connect()  # sweep must not fail the connect
    pending = db.get_pending_reservations()
    assert len(pending) == 1 and pending[0][0] == bolt11  # retry next connect


# -- database-level reserve semantics ----------------------------------------------


def test_reserve_atomic_quota_and_clear(db):
    inv_a, inv_b = _inv_raw("0"), _inv_raw("1")
    assert db.reserve_zap_payment(inv_a, month_key(), 1000, 1500) is True
    # pending counts toward the cap — a second reserve over budget raises
    # WITHOUT writing a row (the TOCTOU-closing re-check)
    with pytest.raises(QuotaExceededError):
        db.reserve_zap_payment(inv_b, month_key(), 1000, 1500)
    assert db.zap_month_spent(month_key()) == 1000
    assert db.get_pending_reservations()[0][0] == inv_a
    db.clear_zap_reservation(inv_a)
    assert db.zap_month_spent(month_key()) == 0
    assert db.get_pending_reservations() == []


def test_reserve_returns_false_when_already_paid(db):
    inv = _inv_raw("0")
    db.record_zap_payment(inv, month_key(), 1000, 1_000_000)
    assert db.reserve_zap_payment(inv, month_key(), 1000, 5000) is False
    assert db.get_pending_reservations() == []


def test_settle_clears_reservation_same_tx(db):
    """record_zap_payment clears the pending row in the same transaction —
    a settled zap is never double-counted (ledger + stale pending)."""
    inv = _inv_raw("0")
    db.reserve_zap_payment(inv, month_key(), 1000, 5000)
    db.record_zap_payment(inv, month_key(), 1000, 1_000_000)
    assert db.get_pending_reservations() == []
    assert db.is_invoice_paid(inv)
    assert db.zap_month_spent(month_key()) == 1000


def _inv_raw(suffix):
    """A bolt11-looking string distinct per suffix (reserve is keyed by the
    bolt11 text; the amount is passed explicitly)."""
    return "lnbc-reserve-" + suffix