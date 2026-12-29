# bench_db.py — main-thread DB cost during hydration on aarch64.
# Synthesizes a FLX1-shaped DB (54,416 events / 10,012 kind-6+7 / 37,962
# post_stats, 14-day freshness spread) using the SHIPPING Database class
# (schema + WAL + indexes byte-for-byte), then times the shipping query
# methods the widgets call during hydration.
import json
import os
import random
import sqlite3
import sys
import time

os.environ["XDG_DATA_HOME"] = os.path.expanduser("~/hb/dbhome")
os.makedirs(os.environ["XDG_DATA_HOME"], exist_ok=True)

from bench_common import _GLib  # noqa: E402
from bench_common import sys as _s  # noqa: E402

import gnostr.database as gdb  # noqa: E402

R = {}
random.seed(1)
NOW = 1_893_456_000
DAY = 86400
N_NOTES = 44404
N_ENGAGE = 10012
N_ZAPS = 8000
N_STATS = 37962
PUBS = [f"{i:064x}" for i in range(500)]


def main():
    dbfile = os.path.join(os.environ["XDG_DATA_HOME"], "gnostr.db")
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(dbfile + suffix)
        except FileNotFoundError:
            pass
    db = gdb.Database()
    db.init_db()
    conn = db.conn

    def created_spread():
        # FLX1 freshness shape: 55% within 72h, rest over 14 days
        if random.random() < 0.55:
            return NOW - random.randint(0, 72 * 3600)
        return NOW - random.randint(72 * 3600, 14 * DAY)

    note_ids = [f"{1000000 + i:064x}" for i in range(N_NOTES)]
    hot = note_ids[:200]  # popular targets so tallies return rows

    t0 = time.perf_counter()
    rows = []
    for i, eid in enumerate(note_ids):
        tags = [["client", "gnostr"]]
        if i % 5 == 0:
            tags.append(["mention", PUBS[i % 500]])
        rows.append(
            (
                eid,
                PUBS[i % 500],
                created_spread(),
                1,
                json.dumps(tags),
                f"synthetic note {i} " + "x" * random.randint(80, 900),
                "00" * 64,
            )
        )
    conn.executemany(
        "INSERT OR IGNORE INTO events (id,pubkey,created_at,kind,tags,content,sig)"
        " VALUES (?,?,?,?,?,?,?)",
        rows,
    )
    eng_rows = []
    for i in range(N_ENGAGE):
        kind = 6 if i % 2 else 7
        target = random.choice(hot) if i % 3 == 0 else random.choice(note_ids)
        eng_rows.append(
            (
                f"{2000000 + i:064x}",
                PUBS[(i + 7) % 500],
                created_spread(),
                kind,
                json.dumps([["e", target], ["p", PUBS[i % 500]], ["k", "1"]]),
                "+",
                "00" * 64,
            )
        )
    conn.executemany(
        "INSERT OR IGNORE INTO events (id,pubkey,created_at,kind,tags,content,sig)"
        " VALUES (?,?,?,?,?,?,?)",
        eng_rows,
    )
    conn.executemany(
        "INSERT OR IGNORE INTO zaps (event_id,request_id,sender,recipient,"
        "target_event,msat,ts) VALUES (?,?,?,?,?,?,?)",
        [
            (
                f"{3000000 + i:064x}",
                f"{4000000 + i:064x}",
                PUBS[i % 500],
                PUBS[(i + 3) % 500],
                random.choice(hot if i % 2 else note_ids),
                random.randint(1000, 100000),
                created_spread(),
            )
            for i in range(N_ZAPS)
        ],
    )
    stats_ids = note_ids[:N_STATS]
    conn.executemany(
        "INSERT OR IGNORE INTO post_stats (event_id,created_at,zap_count,zap_sats,"
        "zap_follow_count,zap_weighted,reactions,reposts,parent_id,own_score,score,"
        "reply_count,eng_score,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                eid,
                created_spread(),
                random.randint(0, 3),
                random.randint(0, 50000),
                random.randint(0, 2),
                0.0,
                random.randint(0, 6),
                random.randint(0, 2),
                random.choice(note_ids) if random.random() < 0.3 else None,
                0.0,
                random.random() * 40,
                random.randint(1, 5) if random.random() < 0.3 else 0,
                random.random() * 20,
                NOW,
            )
            for eid in stats_ids
        ],
    )
    conn.commit()
    conn.execute("PRAGMA optimize")
    conn.commit()
    R["build_s"] = round(time.perf_counter() - t0, 1)
    counts = {
        t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        for t in ("events", "post_stats", "zaps")
    }
    counts["kind6_7"] = conn.execute(
        "SELECT COUNT(*) FROM events WHERE kind IN (6,7)"
    ).fetchone()[0]
    R["db_shape"] = counts
    print("db shape", counts, flush=True)

    def timed(label, fn, calls, unit="call"):
        best = None
        res = None
        for _ in range(3):
            t0 = time.perf_counter()
            res = fn()
            dt = time.perf_counter() - t0
            best = dt if best is None else min(best, dt)
        R[label] = {
            "calls": calls,
            "burst_ms": round(best * 1000, 1),
            f"ms_per_{unit}": round(best / calls * 1000, 3),
            "rows_returned": len(res) if hasattr(res, "__len__") else res,
        }
        print(label, R[label], flush=True)

    # Q1: per-widget fallback — 30 hydration widgets each asking for their own
    # three tallies (post_widget.py:1737 shape)
    hot_sample = random.sample(hot, 30)
    timed(
        "Q1_tallies_single_30widgets",
        lambda: [db.engagement_tallies_for_events([e]) for e in hot_sample],
        30,
    )
    cold_sample = random.sample(note_ids[10000:], 30)
    timed(
        "Q1b_tallies_single_30cold",
        lambda: [db.engagement_tallies_for_events([e]) for e in cold_sample],
        30,
    )
    # Q2: batched variant the same 30 ids could use
    timed(
        "Q2_tallies_batched_30",
        lambda: db.engagement_tallies_for_events(hot_sample),
        1,
    )

    # Q3: normalized event_targets alternative (candidate design, populated
    # offline from the same tags data)
    conn.execute("DROP TABLE IF EXISTS event_targets")
    conn.execute(
        "CREATE TABLE event_targets (target_id TEXT NOT NULL, event_id TEXT NOT NULL,"
        " kind INTEGER NOT NULL, pubkey TEXT NOT NULL, content TEXT, created_at INTEGER)"
    )
    conn.execute(
        "CREATE INDEX idx_event_targets_target ON event_targets(target_id, kind)"
    )
    t0 = time.perf_counter()
    # populate in Python once (what a real migration would do)
    batch = []
    for eid, kind, tags, pubkey, content, created in conn.execute(
        "SELECT id, kind, tags, pubkey, content, created_at FROM events"
        " WHERE kind IN (1,6,7)"
    ):
        for t in json.loads(tags):
            if t[0] == "e":
                batch.append((t[1], eid, kind, pubkey, content, created))
        if len(batch) >= 5000:
            conn.executemany("INSERT INTO event_targets VALUES (?,?,?,?,?,?)", batch)
            batch = []
    if batch:
        conn.executemany("INSERT INTO event_targets VALUES (?,?,?,?,?,?)", batch)
    conn.commit()
    R["event_targets_populate_s"] = round(time.perf_counter() - t0, 1)
    R["event_targets_rows"] = conn.execute(
        "SELECT COUNT(*) FROM event_targets"
    ).fetchone()[0]

    def et_single(ids):
        out = {}
        qmarks = ",".join("?" * 1)
        for target in ids:
            out[target] = conn.execute(
                "SELECT kind, pubkey, content, created_at FROM event_targets"
                " WHERE target_id = ? AND kind IN (1,6,7)",
                (target,),
            ).fetchall()
        return out

    def et_batch(ids):
        qmarks = ",".join("?" * len(ids))
        return conn.execute(
            f"SELECT target_id, kind, pubkey, content, created_at FROM event_targets"
            f" WHERE target_id IN ({qmarks}) AND kind IN (1,6,7)",
            ids,
        ).fetchall()

    timed("Q3_event_targets_single_30", lambda: et_single(hot_sample), 30)
    timed("Q4_event_targets_batched_30", lambda: et_batch(hot_sample), 1)

    # Q5: get_feed_pulse keyset walk (the synchronous main-thread path during
    # switch_feed): first page + 9 more
    def pulse_walk():
        page = db.get_feed_pulse(limit=50)
        total = len(page)
        while len(page) == 50 and total < 500:
            tail = page[-1]
            page = db.get_feed_pulse(
                limit=50, before=(tail["created_at"], tail["id"])
            )
            total += len(page)
        return total

    timed("Q5_feed_pulse_10_pages", pulse_walk, 10, "page")

    # Q6: has_events existence probe for a 256-event burst (verify pipeline)
    burst_ids = note_ids[:256]
    timed(
        "Q6_has_events_256",
        lambda: db.has_events(burst_ids),
        1,
    )

    # Q7: write burst — shipped save_events with 512 events during ingestion
    corpus = json.load(
        open(os.path.join(os.path.dirname(__file__), "events.json"))
    )[:512]
    timed("Q7_save_events_512", lambda: db.save_events(corpus), 1)

    # EXPLAIN QUERY PLAN for the hot queries (documents full-scan behaviour)
    plans = {}
    cur = conn.cursor()
    cur.execute(
        "EXPLAIN QUERY PLAN SELECT kind, pubkey, content, created_at, tags FROM events"
        " WHERE kind IN (1, 6, 7) AND (tags LIKE ? OR tags LIKE ?)",
        ('%["e","abc"]%', '%["e","def"]%'),
    )
    plans["engagement_tallies"] = [r[3] for r in cur.fetchall()]
    cur.execute(
        "EXPLAIN QUERY PLAN SELECT e.*, ps.score, ps.zap_count, ps.zap_sats,"
        " ps.zap_follow_count, ps.reactions, ps.reposts FROM post_stats ps"
        " JOIN events e ON e.id = ps.event_id WHERE e.kind = 1"
        " ORDER BY ps.score DESC LIMIT 50"
    )
    plans["feed_pulse"] = [r[3] for r in cur.fetchall()]
    cur.execute(
        "EXPLAIN QUERY PLAN SELECT kind, pubkey, content, created_at FROM event_targets"
        " WHERE target_id = ? AND kind IN (1,6,7)",
        (hot_sample[0],),
    )
    plans["event_targets"] = [r[3] for r in cur.fetchall()]
    R["explain"] = plans
    print("explain", json.dumps(plans), flush=True)

    with open(os.path.join(os.path.dirname(__file__), "results_db.json"), "w") as f:
        json.dump(R, f, indent=2)
    print("DONE db")


if __name__ == "__main__":
    main()
