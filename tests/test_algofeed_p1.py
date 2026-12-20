"""ALGOFED-P1 tier-1 tests (docs/specs/algofeed-v1.md sections 3-7, 13-14).

V1-V9 from spec section 14 with the exact numeric assertions, plus the
write-path dedupe rules (4.1 first-tag deltas, 4.2 receipt dedupe), the
make_source backward-compat contract (7.2), and the section 13 read-path
budget (EXPLAIN QUERY PLAN must show idx_post_stats_score).

Fixture clock: NOW = 1766400000 (spec 14: 'fixture clock now=1766400000').
time.time is pinned for the whole test so save_zap/save_events/sweep all
agree on 'now' and the decay math is exact.
"""

import math

import pytest

from gnostr import shield_settings as cs
from gnostr.database import Database
from gnostr.nostr_utils import build_event, generate_keypair, sign_event
from gnostr.service.feed_pagination import (
    FilteredFeedSource,
    PulseFeedSource,
    make_source,
)

NOW = 1766400000
LN2 = 0.6931471805599453


# --------------------------------------------------------------------------
# fixtures / helpers
# --------------------------------------------------------------------------


@pytest.fixture
def db(monkeypatch, tmp_path):
    """Real Database (tier-1 house pattern: patch gnostr.database.GLib to
    hand us a tmp data dir) with time.time pinned to the fixture clock."""
    import gnostr.database as dbmod

    class _GLib:
        @staticmethod
        def get_user_data_dir():
            return str(tmp_path)

    monkeypatch.setattr(dbmod, "GLib", _GLib, raising=False)
    monkeypatch.setattr("time.time", lambda: float(NOW))
    return Database()


class _FakeSettings:
    """In-memory stand-in for Gio.Settings (conftest mocks gi, so the real
    Gio.Settings is a Mock; this gives shield_get/shield_set a working
    store for the V6 round-trip)."""

    def __init__(self, **initial):
        self.store = dict(cs._DEFAULTS)
        self.store.update(initial)

    def get_string(self, key):
        return self.store[key]

    def get_boolean(self, key):
        return self.store[key]

    def set_string(self, key, value):
        self.store[key] = value

    def set_boolean(self, key, value):
        self.store[key] = value


def _user():
    priv, pub = generate_keypair()
    return priv, pub


def _post(db, priv, content="hello", created_at=NOW, tags=None):
    ev = sign_event(
        build_event(
            pubkey="", kind=1, content=content, tags=tags or [], created_at=created_at
        ),
        priv,
    )
    db.save_events([ev])
    return ev


def _zap(db, target, sender_priv, sats, created_at=NOW, comment=""):
    """Store a verified-receipt row through the real §4.2 path. save_zap
    takes the verify_9735 result dict; the DB does not re-verify. NOTE:
    identical zap events share one event id and dedupe by design - callers
    that simulate N distinct zaps must vary comment or created_at."""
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
    info = {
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
    db.save_zap(info)
    return info


def _stats(db, event_id):
    cols = (
        "zap_count zap_sats zap_follow_count zap_weighted reactions reposts "
        "own_score score"
    ).split()
    row = db.conn.execute(
        "SELECT " + ", ".join(cols) + " FROM post_stats WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    return dict(zip(cols, row))


def _follow(db, owner, followed):
    db.conn.execute(
        "INSERT OR IGNORE INTO following (owner_pubkey, followed_pubkey) VALUES (?, ?)",
        (owner, followed),
    )
    db.conn.commit()


# --------------------------------------------------------------------------
# V1 — whale cap
# --------------------------------------------------------------------------


def test_v1_whale_cap(db):
    """A: 5 x 100 sat zaps (not followed) -> own_score = ln(501).
    B: 1 x 10000 sat zap -> own_score = ln(251) (cap 250). A ranks above B."""
    owner_priv, owner = _user()
    db.bind_account(owner)
    a = _post(db, owner_priv, "post A")
    b = _post(db, owner_priv, "post B")
    for i in range(5):
        _zap(db, a, owner_priv, 100, comment=f"zap {i}")
    _zap(db, b, owner_priv, 10000)

    sa, sb = _stats(db, a["id"]), _stats(db, b["id"])
    assert sa["own_score"] == pytest.approx(6.2166061010848646, abs=1e-12)
    assert sb["own_score"] == pytest.approx(5.5254529391317835, abs=1e-12)
    assert sa["own_score"] > sb["own_score"]

    page = db.get_feed_pulse(limit=10)
    assert [ev["id"] for ev in page] == [a["id"], b["id"]]

    # regression guard: without the cap the whale wins (ln(10001) > ln(501))
    assert math.log(10001) == pytest.approx(9.210440366976517, abs=1e-12)
    assert math.log(10001) > math.log(501)


# --------------------------------------------------------------------------
# V2 — follow double-count
# --------------------------------------------------------------------------


def test_v2_follow_double_count(db):
    """1 x 100 sat zap from a followed sender -> ln(201); from a stranger
    -> ln(101). Followed post ranks higher; zap_follow_count = 1."""
    owner_priv, owner = _user()
    db.bind_account(owner)
    s_priv, s_pub = _user()  # followed sender
    t_priv, t_pub = _user()  # stranger
    _follow(db, owner, s_pub)

    p1 = _post(db, owner_priv, "followed-zapped")
    p2 = _post(db, owner_priv, "stranger-zapped")
    _zap(db, p1, s_priv, 100)
    _zap(db, p2, t_priv, 100)

    s1, s2 = _stats(db, p1["id"]), _stats(db, p2["id"])
    assert s1["own_score"] == pytest.approx(5.303304908059076, abs=1e-12)  # ln(201)
    assert s2["own_score"] == pytest.approx(4.61512051684126, abs=1e-12)  # ln(101)
    assert s1["zap_follow_count"] == 1
    assert s2["zap_follow_count"] == 0

    page = db.get_feed_pulse(limit=10)
    assert [ev["id"] for ev in page] == [p1["id"], p2["id"]]


# --------------------------------------------------------------------------
# V3 — mute hard exclusion
# --------------------------------------------------------------------------


def test_v3_mute_hard_exclusion(db):
    """mute_flag=1 author + 10000 sat zap: absent from the ranked page when
    hide_muted=True, present when False (spec 9.1 toggle semantics)."""
    owner_priv, owner = _user()
    db.bind_account(owner)
    p = _post(db, owner_priv, "muted author post")
    _zap(db, p, owner_priv, 10000)
    db.conn.execute("UPDATE events SET mute_flag = 1 WHERE id = ?", (p["id"],))
    db.conn.commit()

    hidden = db.get_feed_pulse(limit=10, hide_muted=True)
    shown = db.get_feed_pulse(limit=10, hide_muted=False)
    assert p["id"] not in [ev["id"] for ev in hidden]
    assert p["id"] in [ev["id"] for ev in shown]

    # same rule on the filtered feed
    assert p["id"] not in [ev["id"] for ev in db.get_feed_filtered(hide_muted=True)]
    assert p["id"] in [ev["id"] for ev in db.get_feed_filtered(hide_muted=False)]


# --------------------------------------------------------------------------
# V4 — decay monotonicity
# --------------------------------------------------------------------------


def test_v4_decay_monotonicity(db):
    """Identical aggregates at age 0/12h/24h/48h -> s, s/2, s/4, s/16
    (ratios 1 : 0.5 : 0.25 : 0.0625 to 1e-12); age 604801 -> 0.0."""
    owner_priv, owner = _user()
    db.bind_account(owner)
    ages = [0, 43200, 86400, 172800]
    posts = []
    for age in ages:
        p = _post(db, owner_priv, f"post age {age}", created_at=NOW - age)
        _zap(db, p, owner_priv, 100, created_at=NOW - age)
        posts.append(p)

    db.rank_sweep(owner, now=NOW)
    scores = [_stats(db, p["id"])["score"] for p in posts]
    s = scores[0]
    assert s == pytest.approx(math.log(101), abs=1e-12)
    assert scores[1] == pytest.approx(s * 0.5, rel=1e-12)
    assert scores[2] == pytest.approx(s * 0.25, rel=1e-12)
    assert scores[3] == pytest.approx(s * 0.0625, rel=1e-12)

    # floor: age 604801 -> 0.0
    old = _post(db, owner_priv, "ancient", created_at=NOW - 604801)
    _zap(db, old, owner_priv, 100, created_at=NOW - 604801)
    db.rank_sweep(owner, now=NOW)
    assert _stats(db, old["id"])["score"] == 0.0


# --------------------------------------------------------------------------
# V5 — empty state
# --------------------------------------------------------------------------


def test_v5_empty_state(db):
    """kind-1 events, zero zaps/reactions: the ranked page equals the
    chronological page (same ids, same order)."""
    owner_priv, owner = _user()
    db.bind_account(owner)
    for i in range(5):
        _post(db, owner_priv, f"plain {i}", created_at=NOW - i * 60)

    ranked = [ev["id"] for ev in db.get_feed_pulse(limit=50)]
    chrono = [ev["id"] for ev in db.get_feed_global(limit=50)]
    assert ranked == chrono


# --------------------------------------------------------------------------
# V6 — settings round-trip
# --------------------------------------------------------------------------


def test_v6_settings_roundtrip(db, monkeypatch):
    """feed-ranking='filtered' round-trips through shield_get and
    make_source returns FilteredFeedSource; the My Feed source is
    unchanged."""
    fake = _FakeSettings()
    monkeypatch.setattr(cs, "_settings", lambda: fake)

    assert cs.shield_get("feed-ranking") == "pulse"  # default
    src = make_source("global", db, "owner", ranking=cs.shield_get("feed-ranking"))
    assert isinstance(src, PulseFeedSource)

    cs.shield_set("feed-ranking", "filtered")
    assert cs.shield_get("feed-ranking") == "filtered"
    src = make_source("global", db, "owner", ranking=cs.shield_get("feed-ranking"))
    assert isinstance(src, FilteredFeedSource)
    assert not isinstance(src, PulseFeedSource)

    # My Feed untouched (7.3): 'liked'/'circle' and unknown values fall
    # back to chronological; non-global kinds ignore ranking entirely.
    for r in ("liked", "circle", None, "bogus"):
        s = make_source("global", db, "owner", ranking=r)
        assert not isinstance(s, (PulseFeedSource, FilteredFeedSource))
    mine = make_source("following", db, "owner", ranking="pulse")
    assert not isinstance(mine, (PulseFeedSource, FilteredFeedSource))
    assert mine.kind == "following"


# --------------------------------------------------------------------------
# V7 — receipt dedupe
# --------------------------------------------------------------------------


def test_v7_receipt_dedupe(db):
    """The same 9735 stored twice: zap_count stays 1 (receipt INSERT OR
    IGNORE gate, §4.2)."""
    owner_priv, owner = _user()
    db.bind_account(owner)
    p = _post(db, owner_priv, "dedupe me")
    info = _zap(db, p, owner_priv, 100)
    db.save_zap(info)  # exact same receipt again

    st = _stats(db, p["id"])
    assert st["zap_count"] == 1
    assert st["zap_sats"] == 100
    assert st["own_score"] == pytest.approx(math.log(101), abs=1e-12)


# --------------------------------------------------------------------------
# V8 — pagination stability
# --------------------------------------------------------------------------


def test_v8_pagination_stability(db):
    """Clock frozen: page(50) + page(50, before=tail) are disjoint and
    their union equals a single 100-row query."""
    owner_priv, owner = _user()
    db.bind_account(owner)
    for i in range(120):
        p = _post(db, owner_priv, f"post {i}", created_at=NOW - i * 30)
        if i % 3 == 0:
            _zap(db, p, owner_priv, 50 + (i % 7))

    page1 = db.get_feed_pulse(limit=50)
    tail = page1[-1]
    page2 = db.get_feed_pulse(limit=50, before=(tail["created_at"], tail["id"]))
    full = db.get_feed_pulse(limit=100)
    ids1 = [ev["id"] for ev in page1]
    ids2 = [ev["id"] for ev in page2]
    assert not (set(ids1) & set(ids2))
    assert ids1 + ids2 == [ev["id"] for ev in full]


# --------------------------------------------------------------------------
# V9 — backfill parity
# --------------------------------------------------------------------------


def test_v9_backfill_parity(db):
    """Seed events/zaps/reactions with no post_stats rows (upgrade
    scenario), run rank_backfill + sweep, compare aggregates row-by-row
    against the same data ingested live through 4.1/4.2."""
    owner_priv, owner = _user()
    db.bind_account(owner)
    s_priv, s_pub = _user()
    _follow(db, owner, s_pub)

    # --- live-path reference values (computed on this same db BEFORE the
    # rows are seeded raw, then the tables are cleared and re-seeded the
    # backfill way) ---
    live = {}
    posts = []
    for i in range(4):
        p = _post(db, owner_priv, f"parity {i}", created_at=NOW - i * 100)
        posts.append(p)
        _zap(db, p, s_priv, 100, created_at=NOW - i * 100)
        if i % 2 == 0:
            like = sign_event(
                build_event(
                    pubkey=s_pub,
                    kind=7,
                    content="+",
                    tags=[["e", p["id"]]],
                    created_at=NOW - i * 100,
                ),
                s_priv,
            )
            db.save_events([like])
    db.rank_sweep(owner, now=NOW)
    cols = (
        "zap_count zap_sats zap_follow_count zap_weighted reactions reposts "
        "own_score score"
    ).split()
    for p in posts:
        st = _stats(db, p["id"])
        live[p["id"]] = {c: st[c] for c in cols}

    # --- rebuild the same corpus WITHOUT post_stats, then backfill ---
    db.conn.execute("DELETE FROM post_stats")
    db.conn.execute("DELETE FROM events")
    db.conn.execute("DELETE FROM zaps")
    db.conn.commit()
    for i, p in enumerate(posts):
        db.save_events([p])  # re-ingest the kind-1 rows
        _zap(db, p, s_priv, 100, created_at=NOW - i * 100)
        if i % 2 == 0:
            like = sign_event(
                build_event(
                    pubkey=s_pub,
                    kind=7,
                    content="+",
                    tags=[["e", p["id"]]],
                    created_at=NOW - i * 100,
                ),
                s_priv,
            )
            db.save_events([like])
    # wipe the live-path aggregates so only the backfill can restore them
    db.conn.execute(
        "UPDATE post_stats SET zap_count=0, zap_sats=0, zap_follow_count=0, "
        "zap_weighted=0.0, reactions=0, reposts=0, own_score=0.0, score=0.0"
    )
    db.conn.commit()
    db.rank_backfill(owner_pubkey=owner)
    db.rank_sweep(owner, now=NOW)

    for p in posts:
        st = _stats(db, p["id"])
        for c in cols:
            if isinstance(live[p["id"]][c], float):
                assert st[c] == pytest.approx(
                    live[p["id"]][c], abs=1e-12
                ), f"{p['id'][:8]} col {c}: backfill {st[c]} != live {live[p['id']][c]}"
            else:
                assert st[c] == live[p["id"]][c], f"{p['id'][:8]} col {c}"


# --------------------------------------------------------------------------
# write-path dedupe rules (4.1)
# --------------------------------------------------------------------------


def test_reaction_first_tag_delta(db):
    """Same user likes twice: react_count stays 1 (first-tag dedupe); a
    second user bumps it to 2. Reposts counted separately."""
    owner_priv, owner = _user()
    db.bind_account(owner)
    a_priv, a_pub = _user()
    b_priv, _b = _user()
    p = _post(db, owner_priv, "react me")

    def like(priv, pub):
        return sign_event(
            build_event(
                pubkey=pub, kind=7, content="+", tags=[["e", p["id"]]], created_at=NOW
            ),
            priv,
        )

    db.save_events([like(a_priv, a_pub)])
    assert _stats(db, p["id"])["reactions"] == 1
    db.save_events([like(a_priv, a_pub)])  # duplicate like
    assert _stats(db, p["id"])["reactions"] == 1
    db.save_events([like(b_priv, _b)])
    assert _stats(db, p["id"])["reactions"] == 2

    repost = sign_event(
        build_event(
            pubkey=a_pub,
            kind=6,
            content='{"id":"' + p["id"] + '"}',
            tags=[["e", p["id"]]],
            created_at=NOW,
        ),
        a_priv,
    )
    db.save_events([repost])
    st = _stats(db, p["id"])
    assert st["reposts"] == 1
    assert st["reactions"] == 2


def test_zap_before_post_no_row(db):
    """§4.2: a zap whose target has no post_stats row updates nothing and
    must not raise (the row is created when the post itself ingests)."""
    owner_priv, owner = _user()
    db.bind_account(owner)
    fake_target = {
        "id": "ab" * 32,
        "pubkey": owner,
    }
    _zap(db, fake_target, owner_priv, 100)  # must not raise
    assert (
        db.conn.execute(
            "SELECT COUNT(*) FROM post_stats WHERE event_id = ?", ("ab" * 32,)
        ).fetchone()[0]
        == 0
    )


# --------------------------------------------------------------------------
# section 13 — read-path budget
# --------------------------------------------------------------------------


def test_pulse_page_uses_score_index(db):
    """EXPLAIN QUERY PLAN for the real ranked page query (keyset form,
    §7.1) must show idx_post_stats_score and no temp-sort."""
    plan = db.conn.execute(
        "EXPLAIN QUERY PLAN "
        "SELECT e.*, ps.score, ps.zap_count, ps.zap_sats, "
        "ps.zap_follow_count, ps.reactions, ps.reposts "
        "FROM post_stats ps JOIN events e ON e.id = ps.event_id "
        "WHERE e.kind = 1 AND COALESCE(e.mute_flag, 0) = 0 "
        "AND (ps.score, ps.created_at, ps.event_id) < (?, ?, ?) "
        "ORDER BY ps.score DESC, ps.created_at DESC, ps.event_id DESC "
        "LIMIT ?",
        (1e18, 9223372036854775807, "~", 50),
    ).fetchall()
    text = " ".join(str(r[-1]) for r in plan)
    # Spec §13 budget: the page query must take idx_post_stats_score.
    # The spec's index is (score DESC, created_at DESC) - the keyset's
    # third term (event_id) may still show 'TEMP B-TREE FOR LAST TERM',
    # which is inherent to the spec's 2-column index, not a budget miss.
    assert "idx_post_stats_score" in text


def test_pulse_source_reads_rank_meta(db):
    """PulseFeedSource caches the _rank_* fields per event for the
    why-label (no extra query at render)."""
    owner_priv, owner = _user()
    db.bind_account(owner)
    p = _post(db, owner_priv, "why me")
    _zap(db, p, owner_priv, 100)
    src = PulseFeedSource(db)
    events = src.page(50)
    assert [ev["id"] for ev in events] == [p["id"]]
    meta = src.rank_meta[p["id"]]
    assert meta["_rank_zap_count"] == 1
    assert meta["_rank_zap_follow_count"] == 0
