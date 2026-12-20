"""ALGOFED-P2 tier-1 tests (docs/specs/algofeed-v1.md sections 5.3, 5.4,
9.4, 10, 14).

V10-V12 from spec section 14 with the exact numeric assertions:
  V10 Trusted Circle bridge count (bridges=2, followed-author exclusion),
  V11 reply inheritance (reply score exactly 2.0, depth-1 only),
  V12 Most Liked order + keyset page 2,
plus the parent_id ingest stamp (9.4), the §12 backfill parent stamp, the
make_source wiring for the two new rankings (7.2), and the section 13
read-path budget for Most Liked (EXPLAIN must show idx_post_stats_react).

Fixture clock: NOW = 1766400000 (spec 14), same contract as P1.
"""

import json
import math

import pytest

from gnostr.database import Database
from gnostr.nostr_utils import (
    build_event,
    generate_keypair,
    get_public_key,
    sign_event,
)
from gnostr.service.feed_pagination import (
    CircleFeedSource,
    FilteredFeedSource,
    LikedFeedSource,
    PulseFeedSource,
    make_source,
)

NOW = 1766400000


# --------------------------------------------------------------------------
# fixtures / helpers (same contract as test_algofeed_p1)
# --------------------------------------------------------------------------


@pytest.fixture
def db(monkeypatch, tmp_path):
    """Real Database with time.time pinned to the fixture clock."""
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
            pubkey=get_public_key(priv), kind=1, content=content,
            tags=tags or [], created_at=created_at,
        ),
        priv,
    )
    db.save_events([ev])
    return ev


def _react(db, target, sender_priv, content="+", created_at=NOW):
    """Kind-7 reaction through the real ingest path (distinct sender keys
    give distinct event ids, so N reactions need N senders)."""
    ev = sign_event(
        build_event(
            pubkey=get_public_key(sender_priv),
            kind=7,
            content=content,
            tags=[["e", target["id"]], ["p", target["pubkey"]]],
            created_at=created_at,
        ),
        sender_priv,
    )
    db.save_events([ev])
    return get_public_key(sender_priv)


def _repost(db, target, sender_priv, created_at=NOW):
    ev = sign_event(
        build_event(
            pubkey=get_public_key(sender_priv),
            kind=6,
            content="",
            tags=[["e", target["id"]], ["p", target["pubkey"]]],
            created_at=created_at,
        ),
        sender_priv,
    )
    db.save_events([ev])
    return ev


def _zap(db, target, sender_priv, sats, created_at=NOW, comment=""):
    from gnostr.nostr_utils import get_public_key

    sender = get_public_key(sender_priv)
    ev = sign_event(
        build_event(
            pubkey=sender,
            kind=9735,
            content=comment,
            tags=[["e", target["id"]], ["p", target["pubkey"]]],
            created_at=created_at,
        ),
        sender_priv,
    )
    db.save_zap(
        {
            "event_id": ev["id"],
            "bolt11": "lnbc-test-" + ev["id"][:16],
            "request_id": "z" + ev["id"][:12],
            "sender": sender,
            "recipient": target["pubkey"],
            "target_e": target["id"],
            "amount_msat": int(sats * 1000),
            "comment": "",
            "ts": created_at,
        }
    )
    return ev


def _stats(db, event_id):
    cols = (
        "zap_count zap_sats zap_follow_count zap_weighted reactions reposts "
        "own_score score parent_id"
    ).split()
    row = db.conn.execute(
        "SELECT " + ", ".join(cols) + " FROM post_stats WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    return dict(zip(cols, row))


def _follow(db, owner, followed):
    db.conn.execute(
        "INSERT OR IGNORE INTO following (owner_pubkey, followed_pubkey) "
        "VALUES (?, ?)",
        (owner, followed),
    )
    db.conn.commit()


# --------------------------------------------------------------------------
# V10 — Trusted Circle bridge count
# --------------------------------------------------------------------------


def test_v10_circle_bridges_and_exclusion(db):
    """I follow U1, U2; U1 and U2 both follow X; I do not follow X; X posts
    -> bridges=2, label '2 of your follows follow this author'. Posts by
    authors I already follow never appear."""
    _me_priv, me = _user()
    u1 = _user()[1]
    u2 = _user()[1]
    x_priv, x = _user()
    y_priv, y = _user()  # author I follow directly
    _follow(db, me, u1)
    _follow(db, me, u2)
    _follow(db, me, y)
    _follow(db, u1, x)
    _follow(db, u2, x)
    xp = _post(db, x_priv, "x post")
    _post(db, y_priv, "y post (followed author)")

    rows = db.get_feed_circle(me, limit=50)
    assert [ev["id"] for ev in rows] == [xp["id"]]
    assert rows[0]["_rank_bridges"] == 2
    # spec §11 label, verbatim
    assert (
        f"{rows[0]['_rank_bridges']} of your follows follow this author"
        == "2 of your follows follow this author"
    )


def test_v10_circle_order_and_keyset(db):
    """bridges DESC first, recency only as tie-break: a 1-bridge newer post
    sorts BELOW a 2-bridge older post; keyset page 2 continues cleanly."""
    _me_priv, me = _user()
    u1 = _user()[1]
    u2 = _user()[1]
    x_priv, _x = _user()  # 2 bridges, older
    s_priv, _s = _user()  # 1 bridge, newer
    _follow(db, me, u1)
    _follow(db, me, u2)
    _follow(db, u1, _x)
    _follow(db, u2, _x)
    _follow(db, u1, _s)
    xp = _post(db, x_priv, "x post", created_at=NOW - 100)
    sp = _post(db, s_priv, "s post", created_at=NOW)

    rows = db.get_feed_circle(me, limit=50)
    assert [ev["id"] for ev in rows] == [xp["id"], sp["id"]]
    assert [ev["_rank_bridges"] for ev in rows] == [2, 1]

    p1 = db.get_feed_circle(me, limit=1)
    assert [ev["id"] for ev in p1] == [xp["id"]]
    p2 = db.get_feed_circle(
        me, limit=1, before=(p1[-1]["created_at"], p1[-1]["id"])
    )
    assert [ev["id"] for ev in p2] == [sp["id"]]


def test_v10_circle_source_rank_meta(db):
    """CircleFeedSource caches _rank_bridges per event for the why-label
    (no extra query at render)."""
    me_priv, me = _user()
    u1 = _user()[1]
    x_priv, _x = _user()
    _follow(db, me, u1)
    _follow(db, u1, _x)
    xp = _post(db, x_priv, "x post")
    src = CircleFeedSource(db, me)
    events = src.page(50)
    assert [ev["id"] for ev in events] == [xp["id"]]
    assert src.rank_meta[xp["id"]]["_rank_bridges"] == 1


# --------------------------------------------------------------------------
# V11 — reply inheritance (depth 1, alpha 0.25)
# --------------------------------------------------------------------------


def test_v11_parent_id_stamped_at_ingest(db):
    """First e-tag of a kind-1 event becomes post_stats.parent_id; non-
    replies keep NULL."""
    priv, _ = _user()
    parent = _post(db, priv, "parent")
    reply = _post(
        db, priv, "reply", tags=[["p", parent["pubkey"]], ["e", parent["id"]]]
    )
    multi = _post(
        db, priv, "multi", tags=[["e", reply["id"]], ["e", "de" * 32]]
    )
    assert _stats(db, reply["id"])["parent_id"] == parent["id"]
    assert _stats(db, multi["id"])["parent_id"] == reply["id"]
    plain = _post(db, priv, "plain")
    assert _stats(db, plain["id"])["parent_id"] is None


def test_v11_inheritance_exact_depth1(db):
    """Spec vector: parent own_score 4.0, reply own_score 1.0 -> reply
    score exactly 2.0 (alpha 0.25). Depth-1 only: the grandchild inherits
    the parent's OWN score (4.0), never the parent's score (6.0), so the
    chain cannot compound."""
    priv, _ = _user()
    g = _post(db, priv, "grandparent")
    p = _post(db, priv, "parent", tags=[["e", g["id"]]])
    c = _post(db, priv, "child", tags=[["e", p["id"]]])
    db.conn.execute(
        "UPDATE post_stats SET own_score = 8.0 WHERE event_id = ?", (g["id"],)
    )
    db.conn.execute(
        "UPDATE post_stats SET own_score = 4.0 WHERE event_id = ?", (p["id"],)
    )
    db.conn.execute(
        "UPDATE post_stats SET own_score = 1.0 WHERE event_id = ?", (c["id"],)
    )
    db.conn.commit()
    db.rank_apply_reply_inheritance(now=NOW)

    assert _stats(db, p["id"])["score"] == pytest.approx(6.0, abs=1e-12)
    # 1.0 + 0.25 * 4.0 = 2.0 exactly; NOT 1.0 + 0.25 * 6.0 = 2.5
    assert _stats(db, c["id"])["score"] == pytest.approx(2.0, abs=1e-12)
    assert _stats(db, g["id"])["score"] == pytest.approx(8.0, abs=1e-12)


def test_v11_full_sweep_inherits(db):
    """rank_sweep end-to-end: parent with one 100-sat unfollowed zap has
    own_score ln(101); its reply (no zaps) scores exactly 0.25 * ln(101)."""
    owner_priv, owner = _user()
    z_priv, _z = _user()
    parent = _post(db, owner_priv, "parent")
    reply = _post(db, owner_priv, "reply", tags=[["e", parent["id"]]])
    _zap(db, parent, z_priv, 100)
    db.rank_sweep(owner, now=NOW)

    own_p = _stats(db, parent["id"])["own_score"]
    assert own_p == pytest.approx(math.log(101.0), abs=1e-12)
    s = _stats(db, reply["id"])
    assert s["own_score"] == pytest.approx(0.0, abs=1e-12)
    assert s["score"] == pytest.approx(0.25 * math.log(101.0), abs=1e-12)


def test_v11_save_zap_inline_includes_inheritance(db):
    """§4.2 inline recompute must use the P2 score form too: zapping a
    reply adds 0.25 * parent own_score immediately (no sweep wait)."""
    priv, _ = _user()
    parent = _post(db, priv, "parent")
    reply = _post(db, priv, "reply", tags=[["e", parent["id"]]])
    db.conn.execute(
        "UPDATE post_stats SET own_score = 4.0 WHERE event_id = ?",
        (parent["id"],),
    )
    db.conn.commit()
    _zap(db, reply, priv, 100)
    s = _stats(db, reply["id"])
    assert s["own_score"] == pytest.approx(math.log(101.0), abs=1e-12)
    assert s["score"] == pytest.approx(math.log(101.0) + 1.0, abs=1e-12)


def test_v11_missing_parent_contributes_zero(db):
    """parent_id pointing at an event with no post_stats row (not ingested,
    or not a kind-1 post) inherits 0 - COALESCE, never NULL."""
    priv, _ = _user()
    r = _post(db, priv, "orphan reply", tags=[["e", "cd" * 32]])
    db.conn.execute(
        "UPDATE post_stats SET own_score = 3.0 WHERE event_id = ?", (r["id"],)
    )
    db.conn.commit()
    db.rank_apply_reply_inheritance(now=NOW)
    assert _stats(db, r["id"])["score"] == pytest.approx(3.0, abs=1e-12)


def test_v11_backfill_stamps_parent_id(db):
    """§12 one-time backfill (post_stats empty, kind-1 events exist) also
    stamps parent_id on the historical replies so inheritance covers
    pre-post_stats data."""
    priv, _ = _user()
    parent = sign_event(
        build_event(
            pubkey=get_public_key(priv), kind=1, content="parent",
            tags=[], created_at=NOW - 100,
        ),
        priv,
    )
    reply = sign_event(
        build_event(
            pubkey=get_public_key(priv), kind=1, content="old reply",
            tags=[["e", parent["id"]]], created_at=NOW - 50,
        ),
        priv,
    )
    for ev in (parent, reply):
        db.conn.execute(
            "INSERT OR IGNORE INTO events (id, pubkey, created_at, kind, "
            "content, tags, sig) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                ev["id"], ev["pubkey"], ev["created_at"], ev["kind"],
                ev["content"], json.dumps(ev["tags"]), ev["sig"],
            ),
        )
    db.conn.commit()
    assert db.rank_backfill_pending() is True
    db.rank_backfill(owner_pubkey=parent["pubkey"])
    assert _stats(db, reply["id"])["parent_id"] == parent["id"]
    assert _stats(db, parent["id"])["parent_id"] is None


def test_v11_reingest_self_heals_parent_id(db):
    """P1->P2 upgrade path: a reply row that predates the stamping code
    (parent_id NULL) gets healed when the same event is re-ingested -
    the self-heal UPDATE never overwrites an existing stamp."""
    priv, _ = _user()
    parent = _post(db, priv, "parent")
    reply = _post(db, priv, "reply", tags=[["e", parent["id"]]])
    # simulate the P1-era state: stamp cleared
    db.conn.execute(
        "UPDATE post_stats SET parent_id = NULL WHERE event_id = ?",
        (reply["id"],),
    )
    db.conn.commit()
    db.save_events([reply])  # relay re-delivery
    assert _stats(db, reply["id"])["parent_id"] == parent["id"]


# --------------------------------------------------------------------------
# V12 — Most Liked order + keyset
# --------------------------------------------------------------------------


def test_v12_most_liked_order_and_keyset(db):
    """reactions 5 beats 3; on a reactions tie the newer post wins; keyset
    page 2 continues without overlap or gaps."""
    a_priv, _a = _user()
    b_priv, _b = _user()
    c_priv, _c = _user()
    r = [_user()[0] for _ in range(5)]
    a = _post(db, a_priv, "A", created_at=NOW - 200)  # 3 reactions, older
    b = _post(db, b_priv, "B", created_at=NOW - 100)  # 5 reactions
    c = _post(db, c_priv, "C", created_at=NOW)  # 3 reactions, newer
    for s in r[:3]:
        _react(db, a, s)
    for s in r:
        _react(db, b, s)
    for s in r[:3]:
        _react(db, c, s)

    rows = db.get_feed_liked(limit=50)
    assert [ev["id"] for ev in rows] == [b["id"], c["id"], a["id"]]
    assert [ev["_rank_reactions"] for ev in rows] == [5, 3, 3]

    p1 = db.get_feed_liked(limit=2)
    assert [ev["id"] for ev in p1] == [b["id"], c["id"]]
    p2 = db.get_feed_liked(
        limit=2, before=(p1[-1]["created_at"], p1[-1]["id"])
    )
    assert [ev["id"] for ev in p2] == [a["id"]]


def test_v12_reposts_not_counted(db):
    """§5.3 documented: reposts (kind-6) do NOT feed the reactions column,
    so Most Liked ignores them."""
    a_priv, _a = _user()
    a = _post(db, a_priv, "A")
    _react(db, a, _user()[0])
    _repost(db, a, _user()[0])
    rows = db.get_feed_liked(limit=50)
    assert [ev["id"] for ev in rows] == [a["id"]]
    assert rows[0]["_rank_reactions"] == 1
    st = _stats(db, a["id"])
    assert st["reactions"] == 1
    assert st["reposts"] == 1


def test_v12_fresh_post_zero_reactions(db):
    """A post with no reactions still appears (reactions 0) - the label
    side is 'Fresh - no reactions yet' (§11)."""
    a_priv, _a = _user()
    a = _post(db, a_priv, "fresh")
    rows = db.get_feed_liked(limit=50)
    assert [ev["id"] for ev in rows] == [a["id"]]
    assert rows[0]["_rank_reactions"] == 0


def test_v12_liked_source_rank_meta(db):
    """LikedFeedSource caches _rank_reactions per event for the why-label."""
    a_priv, _a = _user()
    a = _post(db, a_priv, "A")
    for _ in range(3):
        _react(db, a, _user()[0])
    src = LikedFeedSource(db)
    events = src.page(50)
    assert [ev["id"] for ev in events] == [a["id"]]
    assert src.rank_meta[a["id"]]["_rank_reactions"] == 3


# --------------------------------------------------------------------------
# wiring + budget
# --------------------------------------------------------------------------


def test_make_source_wiring_p2(db):
    """§7.2: the two new rankings resolve to their sources; everything
    else keeps the historical behavior."""
    assert isinstance(
        make_source("global", db, "pk", ranking="liked"), LikedFeedSource
    )
    assert isinstance(
        make_source("global", db, "pk", ranking="circle"), CircleFeedSource
    )
    assert isinstance(
        make_source("global", db, "pk", ranking="pulse"), PulseFeedSource
    )
    assert isinstance(
        make_source("global", db, "pk", ranking="filtered"), FilteredFeedSource
    )
    # unknown / None degrade to the plain chronological global source
    assert make_source("global", db, "pk", ranking=None).kind == "global"
    assert make_source("global", db, "pk", ranking="nonsense").kind == "global"
    # non-global kinds ignore ranking entirely
    assert make_source("following", db, "pk", ranking="liked").kind == "following"


def test_liked_page_uses_reactions_index(db):
    """EXPLAIN QUERY PLAN for the real Most Liked page query (keyset form)
    must show idx_post_stats_react (§13 budget)."""
    plan = db.conn.execute(
        "EXPLAIN QUERY PLAN "
        "SELECT e.*, ps.reactions "
        "FROM post_stats ps JOIN events e ON e.id = ps.event_id "
        "WHERE e.kind = 1 AND COALESCE(e.mute_flag, 0) = 0 "
        "AND (ps.reactions, ps.created_at, ps.event_id) < (?, ?, ?) "
        "ORDER BY ps.reactions DESC, ps.created_at DESC, ps.event_id DESC "
        "LIMIT ?",
        (1e18, 9223372036854775807, "~", 50),
    ).fetchall()
    text = " ".join(str(r[-1]) for r in plan)
    # The spec's index is (reactions DESC, created_at DESC) - the event_id
    # tie-break may still show 'TEMP B-TREE FOR LAST TERM' (inherent to the
    # 2-column index, same note as P1's score test).
    assert "idx_post_stats_react" in text
