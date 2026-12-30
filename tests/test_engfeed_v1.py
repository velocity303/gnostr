"""ENGFEED-V1 tier-1 tests (docs/specs/engfeed-v1.md).

Covers: the reply_count self-heal (self-replies and machine-stamped
replies excluded), the eng_score formula and decay floor, the zap inline
recompute, get_feed_engagement ordering/keyset/exclusions, and the
make_source('engage') wiring.

Fixture clock and helpers mirror tests/test_algofeed_p1.py exactly so
both ranked-feed suites read the same way.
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
from gnostr.service.feed_pagination import EngagementFeedSource, FeedSource, make_source

NOW = 1766400000
LN2 = 0.6931471805599453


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


def _post(db, priv, content="hello", created_at=NOW, tags=None):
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


def _eng(db, event_id):
    row = db.conn.execute(
        "SELECT reply_count, eng_score FROM post_stats WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    return {"reply_count": row[0], "eng_score": row[1]}


def _decay(age):
    return math.exp(-LN2 * age / 43200.0)


# ---------------------------------------------------------------------------
# schema + migration
# ---------------------------------------------------------------------------


def test_post_stats_has_eng_columns(db):
    cols = {r[1] for r in db.conn.execute("PRAGMA table_info(post_stats)")}
    assert {"reply_count", "eng_score"} <= cols


def test_migration_adds_columns_to_old_schema(db):
    """A pre-engfeed post_stats (no reply_count/eng_score) is ALTERed by a
    re-run of init_db - the same path an upgraded install takes."""
    db.conn.execute("DROP TABLE post_stats")
    db.conn.execute(
        """
        CREATE TABLE post_stats (
            event_id TEXT PRIMARY KEY,
            created_at INTEGER NOT NULL,
            zap_count INTEGER NOT NULL DEFAULT 0,
            zap_sats INTEGER NOT NULL DEFAULT 0,
            zap_follow_count INTEGER NOT NULL DEFAULT 0,
            zap_weighted REAL NOT NULL DEFAULT 0,
            reactions INTEGER NOT NULL DEFAULT 0,
            reposts INTEGER NOT NULL DEFAULT 0,
            parent_id TEXT,
            own_score REAL NOT NULL DEFAULT 0,
            score REAL NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL
        )
        """
    )
    db.conn.commit()
    db.init_db()
    cols = {r[1] for r in db.conn.execute("PRAGMA table_info(post_stats)")}
    assert {"reply_count", "eng_score"} <= cols


# ---------------------------------------------------------------------------
# reply_count self-heal
# ---------------------------------------------------------------------------


def test_reply_count_counts_others_excludes_self_and_machine(db):
    owner_priv, owner = _user()
    bob_priv, bob = _user()
    carol_priv, _carol = _user()

    post = _post(db, owner_priv)
    _post(db, bob_priv, content="nice", tags=[["e", post["id"]]])      # counts
    _post(db, carol_priv, content="agreed", tags=[["e", post["id"]]])  # counts
    _post(db, owner_priv, content="thanks", tags=[["e", post["id"]]])  # self: no
    machine = _post(
        db, bob_priv, content="bot ping", tags=[["e", post["id"]]]
    )  # machine: no
    db.conn.execute(
        "UPDATE events SET machine_note = 1 WHERE id = ?", (machine["id"],)
    )
    db.conn.commit()
    db.rank_sweep(owner, now=NOW)
    assert _eng(db, post["id"])["reply_count"] == 2


def test_reply_count_is_idempotent_across_sweeps(db):
    owner_priv, owner = _user()
    bob_priv, _bob = _user()
    post = _post(db, owner_priv)
    _post(db, bob_priv, tags=[["e", post["id"]]])
    db.rank_sweep(owner, now=NOW)
    first = _eng(db, post["id"])["reply_count"]
    db.rank_sweep(owner, now=NOW)
    assert _eng(db, post["id"])["reply_count"] == first == 1


def test_reply_counts_historical_replies(db):
    """Replies ingested before the upgrade are counted by the sweep's
    self-heal (no separate backfill needed): parent_id is already stamped
    at ingest, and the sweep derives counts from the links."""
    owner_priv, owner = _user()
    bob_priv, _bob = _user()
    post = _post(db, owner_priv)
    _post(db, bob_priv, tags=[["e", post["id"]]])
    db.conn.execute("UPDATE post_stats SET reply_count = 0")  # simulate pre-upgrade
    db.conn.commit()
    db.rank_sweep(owner, now=NOW)
    assert _eng(db, post["id"])["reply_count"] == 1


# ---------------------------------------------------------------------------
# eng_score formula
# ---------------------------------------------------------------------------


def test_eng_formula_and_reply_priority(db):
    """The spec gap: a post with 40 replies must outrank a post with one
    50-sat zap (it lost under zap-only algofeed-v1). Exact values pinned.
    NOTE: the codebase's log(2.718..., x) is natural log - same actual
    base as algofeed-v1 own_score (p1 pins ln(501)), so eng uses ln too."""
    owner_priv, owner = _user()
    talk_priv, _talk = _user()
    zap_priv, _zapk = _user()

    talk = _post(db, owner_priv, content="conversation starter")
    for i in range(40):
        rpriv, _ = generate_keypair()
        _post(db, rpriv, content=f"reply {i}", tags=[["e", talk["id"]]])
    rich = _post(db, owner_priv, content="one fat zap")
    ev = sign_event(
        build_event(
            pubkey=get_public_key(zap_priv),
            kind=9735,
            content="",
            tags=[["e", rich["id"]], ["p", owner]],
            created_at=NOW,
        ),
        zap_priv,
    )
    db.save_zap(
        {
            "event_id": ev["id"],
            "bolt11": "lnbc-test-" + ev["id"][:16],
            "request_id": "z" + ev["id"][:12],
            "sender": get_public_key(zap_priv),
            "recipient": owner,
            "target_e": rich["id"],
            "amount_msat": 50_000,
            "comment": "",
            "ts": NOW,
        }
    )
    db.rank_sweep(owner, now=NOW)

    talk_eng = _eng(db, talk["id"])["eng_score"]
    rich_eng = _eng(db, rich["id"])["eng_score"]
    assert talk_eng == pytest.approx(math.log(1 + 3 * 40))  # age 0 -> decay 1
    assert rich_eng == pytest.approx(math.log(1 + 50.0))
    assert talk_eng > rich_eng


def test_eng_weights_reposts_and_reactions(db):
    owner_priv, owner = _user()
    p = _post(db, owner_priv)
    db.conn.execute(
        "UPDATE post_stats SET reposts = 2, reactions = 1 WHERE event_id = ?",
        (p["id"],),
    )
    db.conn.commit()
    db.rank_sweep(owner, now=NOW)
    # 2*2 + 1 = 5 -> ln(6)
    assert _eng(db, p["id"])["eng_score"] == pytest.approx(math.log(6))


def test_eng_decay_floor(db):
    owner_priv, owner = _user()
    old = _post(db, owner_priv, created_at=NOW - 604801)
    db.conn.execute(
        "UPDATE post_stats SET reactions = 100 WHERE event_id = ?", (old["id"],)
    )
    db.conn.commit()
    db.rank_sweep(owner, now=NOW)
    assert _eng(db, old["id"])["eng_score"] == 0.0


def test_eng_decay_applied(db):
    owner_priv, owner = _user()
    aged = _post(db, owner_priv, created_at=NOW - 43200)
    db.conn.execute(
        "UPDATE post_stats SET reactions = 3 WHERE event_id = ?", (aged["id"],)
    )
    db.conn.commit()
    db.rank_sweep(owner, now=NOW)
    assert _eng(db, aged["id"])["eng_score"] == pytest.approx(
        math.log(4) * _decay(43200)
    )


def test_eng_negative_reactions_do_not_break_log(db):
    """Reactions can decrement below zero (existing quirk); the MAX(0, ...)
    guard keeps eng_score at ln(1)=0 instead of NaN."""
    owner_priv, owner = _user()
    p = _post(db, owner_priv)
    db.conn.execute(
        "UPDATE post_stats SET reactions = -5 WHERE event_id = ?", (p["id"],)
    )
    db.conn.commit()
    db.rank_sweep(owner, now=NOW)
    assert _eng(db, p["id"])["eng_score"] == pytest.approx(0.0)


def test_save_zap_updates_eng_inline(db):
    """A zap must move eng_score immediately - no sweep wait (same
    immediacy contract as own_score)."""
    owner_priv, owner = _user()
    zap_priv, _zk = _user()
    p = _post(db, owner_priv)
    assert _eng(db, p["id"])["eng_score"] == 0.0
    from gnostr.nostr_utils import get_public_key

    ev = sign_event(
        build_event(
            pubkey=get_public_key(zap_priv),
            kind=9735,
            content="",
            tags=[["e", p["id"]], ["p", owner]],
            created_at=NOW,
        ),
        zap_priv,
    )
    db.save_zap(
        {
            "event_id": ev["id"],
            "bolt11": "lnbc-test-" + ev["id"][:16],
            "request_id": "z" + ev["id"][:12],
            "sender": get_public_key(zap_priv),
            "recipient": owner,
            "target_e": p["id"],
            "amount_msat": 21_000,
            "comment": "",
            "ts": NOW,
        }
    )
    assert _eng(db, p["id"])["eng_score"] == pytest.approx(math.log(22))


# ---------------------------------------------------------------------------
# get_feed_engagement
# ---------------------------------------------------------------------------


def _seed_ranked(db, owner_priv, n=3):
    ids = []
    for i in range(n):
        priv, _ = generate_keypair()
        ev = _post(db, priv, content=f"post {i}")
        db.conn.execute(
            "UPDATE post_stats SET reactions = ? WHERE event_id = ?", (i + 1, ev["id"])
        )
        ids.append(ev["id"])
    db.conn.commit()
    db.rank_sweep("00" * 32, now=NOW)
    return ids


def test_engagement_ordering(db):
    priv, _pub = _user()
    ids = _seed_ranked(db, priv)
    page = db.get_feed_engagement(limit=10, hide_machine=False)
    assert [ev["id"] for ev in page] == list(reversed(ids))
    assert page[0]["_rank_reactions"] == 3


def test_engagement_keyset_pagination(db):
    priv, _pub = _user()
    ids = _seed_ranked(db, priv)
    page1 = db.get_feed_engagement(limit=2, hide_machine=False)
    assert [ev["id"] for ev in page1] == [ids[2], ids[1]]
    tail = (page1[-1]["created_at"], page1[-1]["id"])
    page2 = db.get_feed_engagement(limit=2, before=tail, hide_machine=False)
    assert [ev["id"] for ev in page2] == [ids[0]]


def test_engagement_excludes_machine_and_muted(db):
    owner_priv, owner = _user()
    good = _post(db, owner_priv, content="human")
    bot = _post(db, owner_priv, content="machine")
    db.conn.execute(
        "UPDATE events SET machine_note = 1 WHERE id = ?", (bot["id"],)
    )
    db.conn.execute(
        "UPDATE post_stats SET reactions = 999 WHERE event_id = ?", (bot["id"],)
    )
    db.conn.commit()
    db.rank_sweep(owner, now=NOW)
    ids = [ev["id"] for ev in db.get_feed_engagement(hide_machine=True)]
    assert good["id"] in ids
    assert bot["id"] not in ids


def test_engagement_rank_fields_present(db):
    priv, _pub = _user()
    ids = _seed_ranked(db, priv, n=1)
    ev = db.get_feed_engagement(hide_machine=False)[0]
    for key in (
        "_rank_score",
        "_rank_replies",
        "_rank_reactions",
        "_rank_reposts",
        "_rank_zap_count",
        "_rank_zap_sats",
        "_rank_zap_follow_count",
    ):
        assert key in ev


# ---------------------------------------------------------------------------
# source wiring
# ---------------------------------------------------------------------------


def test_make_source_engage(db):
    priv, pub = _user()
    src = make_source("global", db, pub, ranking="engage")
    assert isinstance(src, EngagementFeedSource)
    # unknown ranking still degrades to the plain chronological source
    plain = make_source("global", db, pub, ranking="bogus")
    assert isinstance(plain, FeedSource)
    assert not isinstance(plain, EngagementFeedSource)


def test_engagement_source_caches_rank_meta(db):
    priv, pub = _user()
    _post(db, priv)
    db.conn.execute("UPDATE post_stats SET reactions = 4")
    db.conn.commit()
    db.rank_sweep(pub, now=NOW)
    src = make_source("global", db, pub, ranking="engage")
    rows = src.page(10)
    assert rows
    meta = src.rank_meta[rows[0]["id"]]
    assert meta["_rank_reactions"] == 4


def test_rank_sweep_survives_negative_zap_weighted(db):
    """A self-signed 9735 can carry a negative amount and drive
    zap_weighted below -1, where ln(1+zw) is NULL -> the whole sweep
    UPDATE aborted with a NOT NULL violation on own_score and froze every
    ranked feed on the device. The sweep must self-heal instead."""
    owner_priv, owner = _user()
    p = _post(db, owner_priv)
    db.conn.execute(
        "UPDATE post_stats SET zap_weighted = -4.0 WHERE event_id = ?", (p["id"],)
    )
    db.conn.execute(
        "INSERT INTO zaps (event_id, bolt11, request_id, sender, recipient,"
        " target_event, msat, comment, ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("z" * 64, "lnbc-neg", "rq-neg", owner, owner, p["id"], -2_000_000, "", NOW),
    )
    db.conn.commit()
    db.rank_sweep(owner, now=NOW)
    zw, own = db.conn.execute(
        "SELECT zap_weighted, own_score FROM post_stats WHERE event_id = ?",
        (p["id"],),
    ).fetchone()
    assert zw == pytest.approx(0.0)  # healed: negative zaps count as 0
    assert own >= 0.0


def test_save_zap_clamps_negative_amount(db):
    """Boundary clamp: a negative amount_msat stores as 0 and never
    subtracts from zap_weighted."""
    owner_priv, owner = _user()
    zap_priv, _zk = _user()
    p = _post(db, owner_priv)
    ev = sign_event(
        build_event(
            pubkey=get_public_key(zap_priv),
            kind=9735,
            content="",
            tags=[["e", p["id"]], ["p", owner]],
            created_at=NOW,
        ),
        zap_priv,
    )
    db.save_zap(
        {
            "event_id": ev["id"],
            "bolt11": "lnbc-neg-" + ev["id"][:16],
            "request_id": "z" + ev["id"][:12],
            "sender": get_public_key(zap_priv),
            "recipient": owner,
            "target_e": p["id"],
            "amount_msat": -2_000_000,
            "comment": "",
            "ts": NOW,
        }
    )
    msat = db.conn.execute(
        "SELECT msat FROM zaps WHERE event_id = ?", (ev["id"],)
    ).fetchone()[0]
    assert msat == 0
    zw = db.conn.execute(
        "SELECT zap_weighted FROM post_stats WHERE event_id = ?", (p["id"],)
    ).fetchone()[0]
    assert zw == pytest.approx(0.0)


def test_gate_probe_survives_stranger_flood(db):
    """Sidebar gate probe (live miss 2026-12-29): a followed author's
    30023 buried under 150 newer stranger articles must still open the
    gate. The old capped newest-100 global scan missed it and the Articles
    row never appeared on a real device."""
    _, followed = _user()
    priv_old, _ = _user()
    # Followed author's article is OLD.
    old = sign_event(
        build_event(pubkey=followed, kind=30023, content="old article",
                    tags=[], created_at=NOW - 40 * 86400),
        priv_old,
    )
    db.save_events([old])
    # 150 newer stranger articles flood the newest rows.
    flood = []
    for i in range(150):
        p, pub = _user()
        flood.append(
            sign_event(
                build_event(pubkey=pub, kind=30023, content=f"flood {i}",
                            tags=[], created_at=NOW - i),
                p,
            )
        )
    db.save_events(flood)
    assert db.has_kind_from_authors(30023, {followed}) is True
    assert db.has_kind_from_authors(30023, {"e" * 64}) is False
    assert db.has_kind_from_authors(30023, set()) is False
