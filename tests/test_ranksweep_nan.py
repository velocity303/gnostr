"""RANKSWEEP-FIX tier-1 tests (task t_524e9ca2).

A future-dated spam row (created_at > now) made the decay exp() overflow
to Inf; 0.0 * Inf is NaN, and SQLite stores NaN as NULL -> NOT NULL
constraint violation on post_stats.own_score. The violation rolled back
the whole rank_sweep, so every sweep cycle aborted and ALL feed ranking
went stale. Pins: (a) a future-dated row sweeps clean, (b) one bad row
no longer aborts scoring for the others, (c) the clamp leaves normal
decay untouched, plus the save_zap inline path and the save_events
ingest guard.

Fixture clock and helpers mirror tests/test_engfeed_v1.py.
"""

import math

import pytest

from gnostr.database import Database
from gnostr.nostr_utils import (
    build_event,
    generate_keypair,
    get_public_key,
    sign_event,
)

NOW = 1766400000
LN2 = 0.6931471805599453
YEAR = 365 * 86400


@pytest.fixture
def db(monkeypatch, tmp_path):
    import gnostr.database as dbmod

    class _GLib:
        @staticmethod
        def get_user_data_dir():
            return str(tmp_path)

    monkeypatch.setattr(dbmod, "GLib", _GLib, raising=False)
    monkeypatch.setattr("time.time", lambda: float(NOW))
    return Database()


def _user():
    priv, pub = generate_keypair()
    return priv, pub


def _post(db, priv, created_at=NOW, content="hello", tags=None):
    ev = sign_event(
        build_event(
            pubkey=get_public_key(priv),
            kind=1,
            content=content,
            tags=tags or [],
            created_at=created_at,
        ),
        priv,
    )
    db.save_events([ev])
    return ev


def _raw_row(db, event_id, created_at, zap_weighted=0.0):
    """Direct post_stats insert - simulates a legacy row stored before
    the ingest guard existed (save_events now rejects such stamps)."""
    db.conn.execute(
        "INSERT INTO post_stats (event_id, created_at, zap_weighted,"
        " reposts, reactions, updated_at) VALUES (?, ?, ?, 0, 0, ?)",
        (event_id, created_at, zap_weighted, NOW),
    )
    db.conn.commit()


def _zap(db, event_id, sender, recipient, msat, zap_id=None):
    db.conn.execute(
        "INSERT INTO zaps (event_id, request_id, sender, recipient,"
        " target_event, msat, ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            zap_id or ("z" * 64),
            "r" * 64,
            sender,
            recipient,
            event_id,
            msat,
            NOW,
        ),
    )
    db.conn.commit()


def _stats(db, event_id):
    return db.conn.execute(
        "SELECT own_score, eng_score, score FROM post_stats WHERE event_id = ?",
        (event_id,),
    ).fetchone()


def _decay(age):
    return math.exp(-LN2 * age / 43200.0)


# ---------------------------------------------------------------------------
# (a) future-dated row: sweep completes, no error, finite scores
# ---------------------------------------------------------------------------


def test_future_dated_row_sweeps_clean(db, capsys):
    _, owner = _user()
    _raw_row(db, "f" * 64, NOW + 5 * YEAR, zap_weighted=0.0)
    db.rank_sweep(owner, now=NOW)
    assert "⚠️" not in capsys.readouterr().out
    own, eng, score = _stats(db, "f" * 64)
    assert own is not None and math.isfinite(own)
    assert eng is not None and math.isfinite(eng)
    assert score is not None and math.isfinite(score)
    # no zaps -> log(1 + 0) = 0 legitimately (age clamped to 0), not NaN
    assert own == pytest.approx(0.0)


def test_future_dated_zapped_row_gets_fresh_score(db, capsys):
    """The clamp treats created_at > now as age 0: a future-dated row with
    zaps scores like a just-posted one - sane, NOT 0-by-accident and NOT
    an exp-overflow monster."""
    _, owner = _user()
    _raw_row(db, "f" * 64, NOW + 5 * YEAR)
    _zap(db, "f" * 64, "a" * 64, owner, 100000)
    db.rank_sweep(owner, now=NOW)
    assert "⚠️" not in capsys.readouterr().out
    own, eng, _ = _stats(db, "f" * 64)
    assert own == pytest.approx(math.log(101.0), rel=1e-6)
    assert eng == pytest.approx(math.log(101.0), rel=1e-6)


# ---------------------------------------------------------------------------
# (b) one future-dated row must not abort the other rows' scoring
# ---------------------------------------------------------------------------


def test_sweep_scores_other_rows_despite_future_row(db, capsys):
    _, owner = _user()
    bob_priv, bob = _user()
    good = _post(db, bob_priv, created_at=NOW - 3600)
    _zap(db, good["id"], bob, owner, 100000)
    _raw_row(db, "f" * 64, NOW + 5 * YEAR, zap_weighted=0.0)
    db.rank_sweep(owner, now=NOW)
    assert "⚠️" not in capsys.readouterr().out
    own, eng, _ = _stats(db, good["id"])
    assert own == pytest.approx(math.log(101.0) * _decay(3600), rel=1e-6)
    assert eng == pytest.approx(math.log(101.0) * _decay(3600), rel=1e-6)
    fut_own, fut_eng, _ = _stats(db, "f" * 64)
    assert fut_own is not None and math.isfinite(fut_own)
    assert fut_eng is not None and math.isfinite(fut_eng)


# ---------------------------------------------------------------------------
# (c) the clamp preserves normal decay for legitimate ages
# ---------------------------------------------------------------------------


def test_clamp_preserves_normal_decay(db):
    _, owner = _user()
    ages = [0, 43200, 86400, 172800]
    ids = {}
    for i, age in enumerate(ages):
        priv, pub = _user()
        ev = _post(db, priv, created_at=NOW - age)
        ids[age] = ev["id"]
        _zap(db, ev["id"], pub, owner, 50000, zap_id=f"z{i}" + "0" * 62)
    db.rank_sweep(owner, now=NOW)
    for age in ages:
        own, eng, _ = _stats(db, ids[age])
        assert own == pytest.approx(math.log(51.0) * _decay(age), rel=1e-6)
        assert eng == pytest.approx(math.log(51.0) * _decay(age), rel=1e-6)


# ---------------------------------------------------------------------------
# save_zap inline recompute on a future-dated target
# ---------------------------------------------------------------------------


def test_save_zap_future_dated_target(db, capsys):
    _, owner = _user()
    _raw_row(db, "f" * 64, NOW + 5 * YEAR)
    db.save_zap(
        {
            "event_id": "9" * 64,
            "request_id": "r" * 64,
            "sender": "a" * 64,
            "recipient": owner,
            "amount_msat": 21000,
            "target_e": "f" * 64,
            "ts": NOW,
        }
    )
    assert "⚠️" not in capsys.readouterr().out
    own, eng, score = _stats(db, "f" * 64)
    assert own is not None and math.isfinite(own)
    assert eng is not None and math.isfinite(eng)
    assert score is not None and math.isfinite(score)
    # 21 sats, age clamped to 0 -> fresh-post score
    assert own == pytest.approx(math.log(22.0), rel=1e-6)


# ---------------------------------------------------------------------------
# ingest guard: save_events rejects future-stamped kind-1 (now + 600 s)
# ---------------------------------------------------------------------------


def test_ingest_guard_rejects_future_kind1(db, capsys):
    priv, pub = _user()
    far = sign_event(
        build_event(
            pubkey=pub, kind=1, content="spam", tags=[],
            created_at=NOW + 5 * YEAR,
        ),
        priv,
    )
    near = sign_event(
        build_event(
            pubkey=pub, kind=1, content="clock skew", tags=[],
            created_at=NOW + 300,
        ),
        priv,
    )
    db.save_events([far, near])
    assert "future-dated kind-1" in capsys.readouterr().out
    assert (
        db.conn.execute(
            "SELECT COUNT(*) FROM events WHERE id = ?", (far["id"],)
        ).fetchone()[0]
        == 0
    )
    assert (
        db.conn.execute(
            "SELECT COUNT(*) FROM post_stats WHERE event_id = ?", (far["id"],)
        ).fetchone()[0]
        == 0
    )
    # within the 600 s skew slack: stored normally
    assert (
        db.conn.execute(
            "SELECT COUNT(*) FROM events WHERE id = ?", (near["id"],)
        ).fetchone()[0]
        == 1
    )
    assert (
        db.conn.execute(
            "SELECT COUNT(*) FROM post_stats WHERE event_id = ?", (near["id"],)
        ).fetchone()[0]
        == 1
    )


def test_ingest_guard_leaves_other_kinds_alone(db):
    priv, pub = _user()
    react = sign_event(
        build_event(
            pubkey=pub, kind=7, content="+", tags=[["e", "e" * 64]],
            created_at=NOW + 5 * YEAR,
        ),
        priv,
    )
    db.save_events([react])
    assert (
        db.conn.execute(
            "SELECT COUNT(*) FROM events WHERE id = ?", (react["id"],)
        ).fetchone()[0]
        == 1
    )
