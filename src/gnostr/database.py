import sqlite3
import os
import json
import time
import threading
import traceback
from collections import OrderedDict
from gi.repository import GLib

from .feed_classify import is_machine_note

# GNOSTR-FLX2: get_profile LRU bound. A feed window is ~100 widgets with
# far fewer distinct authors, so 512 covers a full scroll session while
# keeping eviction off any hot path.
_PROFILE_CACHE_MAX = 512

# get_profile's column order; get_profiles_bulk prepends pubkey.
_PROFILE_COLUMNS = (
    "name, display_name, about, picture, website, banner, nip05, lud16, "
    "bot, birthday, raw_json"
)


def _profile_dict(row):
    """Build the profile dict from a _PROFILE_COLUMNS row (shared by
    get_profile and get_profiles_bulk so the two can never drift)."""
    return {
        "name": row[0],
        "display_name": row[1],
        "about": row[2],
        "picture": row[3],
        "website": row[4],
        "banner": row[5],
        "nip05": row[6],
        "lud16": row[7],
        "bot": row[8],
        "birthday": row[9],
        "raw_json": row[10],
    }


def _machine_note_sql(hide_machine):
    """FEED-FILTER: shared Global-feed exclusion for machine-generated
    notes (kind-1 posts whose whole content is a JSON heartbeat), the
    sibling of the mute_sql fragments in the ranked queries below.
    Tri-state: None reads the feed-hide-machine GSettings toggle (default
    ON, hard fallback ON); True/False force the exclusion. COALESCE keeps
    pre-migration NULL rows visible. Unqualified column: every query using
    it aliases events as `e` or has no alias, and no joined table carries
    machine_note."""
    if hide_machine is None:
        try:
            from .shield_settings import shield_get

            hide_machine = bool(shield_get("feed-hide-machine"))
        except Exception:
            hide_machine = True
    return "AND COALESCE(machine_note, 0) = 0 " if hide_machine else ""


def _mute_sql(hide_muted):
    """keyword-filter-v1 §8: shared mute exclusion for the feed queries.

    Tri-state: True hides every mute hit (pre-feature behavior); False
    hides nothing; 'reveal-word' (the session reveal chip) relaxes ONLY
    word hits — pubkey/word-domain/hashtag hits stay hard-excluded.
    COALESCE keeps pre-migration NULL rows visible. Qualified `e.`: every
    caller aliases events as `e`.
    """
    if hide_muted == "reveal-word":
        return (
            "AND (COALESCE(e.mute_flag, 0) = 0 "
            "OR COALESCE(e.mute_reason, '') LIKE '%:word') "
        )
    return "AND COALESCE(e.mute_flag, 0) = 0 " if hide_muted else ""


class Database:
    def __init__(self):
        self.data_dir = GLib.get_user_data_dir()
        self.db_path = os.path.join(self.data_dir, "gnostr.db")
        self.conn = None
        self.lock = threading.Lock()
        # GNOSTR-FLX2: in-process profile LRU (see get_profile). Separate
        # lock from self.lock: cache hits must never touch the db lock.
        self._profile_cache = OrderedDict()
        self._profile_cache_lock = threading.Lock()
        # Account scoping (spec nipw-accounts-v1 §2): the pubkey of the
        # signed-in account. "" = unbound (legacy/device bucket).
        self._acct = ""
        self.init_db()

    def init_db(self):
        try:
            if not os.path.exists(self.data_dir):
                os.makedirs(self.data_dir)

            self.conn = sqlite3.connect(self.db_path, check_same_thread=False)

            # gnostr-startup-2 (startup hang fix #2): journal_mode=WAL lets
            # readers — the main thread's switch_feed feed queries — run
            # CONCURRENTLY with the relay ingestion writes; the legacy
            # rollback journal serialized every read behind every INSERT.
            # synchronous=NORMAL is safe under WAL (only checkpoints fsync;
            # a crash loses at most the un-checkpointed WAL tail, and any
            # lost event is simply re-fetched from the relays). busy_timeout
            # rides out write contention with the DM gateway's second
            # connection to this file. journal_mode is PERSISTENT (stored in
            # the DB header), so every later connection — gateway included —
            # gets WAL without re-setting the pragma.
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA busy_timeout=5000")

            cursor = self.conn.cursor()

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS events (
                    id TEXT PRIMARY KEY,
                    pubkey TEXT,
                    created_at INTEGER,
                    kind INTEGER,
                    content TEXT,
                    tags TEXT,
                    sig TEXT,
                    mute_flag INTEGER,
                    mute_reason TEXT,
                    mute_ver INTEGER,
                    machine_note INTEGER DEFAULT 0
                )
            """)

            # GNOSTR-FLX3 A: precomputed mute verdicts. mute_flag (NULL =
            # never computed, 0 = visible, 1 = muted) + mute_reason + the
            # mute-set version it was computed at ride the row so the feed
            # filter reads a flag instead of re-normalizing post text on
            # the main thread per appended row (FLX1 stall dumps: 13.5 s).
            ev_cols = {r[1] for r in cursor.execute("PRAGMA table_info(events)")}
            for col, decl in (
                ("mute_flag", "INTEGER"),
                ("mute_reason", "TEXT"),
                ("mute_ver", "INTEGER"),
                # FEED-FILTER: machine-generated kind-1 notes (JSON
                # heartbeats) flagged at ingestion; Global queries skip
                # them behind the feed-hide-machine toggle.
                ("machine_note", "INTEGER DEFAULT 0"),
            ):
                if col not in ev_cols:
                    cursor.execute(f"ALTER TABLE events ADD COLUMN {col} {decl}")

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS profiles (
                    pubkey TEXT PRIMARY KEY,
                    name TEXT,
                    display_name TEXT,
                    about TEXT,
                    picture TEXT,
                    website TEXT,
                    banner TEXT,
                    nip05 TEXT,
                    lud16 TEXT,
                    bot INTEGER,
                    birthday TEXT,
                    raw_json TEXT,
                    updated_at INTEGER
                )
            """)

            # Migrate pre-existing profiles tables (CREATE IF NOT EXISTS won't
            # add columns to an existing table). NIP-01/NIP-24 metadata fields.
            cols = {r[1] for r in cursor.execute("PRAGMA table_info(profiles)")}
            for col, decl in (
                ("website", "TEXT"),
                ("banner", "TEXT"),
                ("nip05", "TEXT"),
                ("lud16", "TEXT"),
                ("bot", "INTEGER"),
                ("birthday", "TEXT"),
                ("raw_json", "TEXT"),
                # NIP-39 external identities + NIP-58 profile badges (JSON lists)
                ("external_identities", "TEXT"),
                ("profile_badges", "TEXT"),
            ):
                if col not in cols:
                    cursor.execute(f"ALTER TABLE profiles ADD COLUMN {col} {decl}")

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS following (
                    owner_pubkey TEXT,
                    followed_pubkey TEXT,
                    UNIQUE(owner_pubkey, followed_pubkey)
                )
            """)

            # NIP-58 badge definitions (kind 30009), keyed by addressable coordinate
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS badge_definitions (
                    coordinate TEXT PRIMARY KEY,
                    pubkey TEXT,
                    d_tag TEXT,
                    name TEXT,
                    image TEXT,
                    thumb TEXT,
                    description TEXT,
                    updated_at INTEGER
                )
            """)
            # thumb arrived with spec badges-ux-v1 (P0): existing DBs predate
            # the column — same try/except ALTER migration pattern as the
            # profiles columns above.
            bd_cols = [
                r[1]
                for r in cursor.execute(
                    "PRAGMA table_info(badge_definitions)"
                ).fetchall()
            ]
            if "thumb" not in bd_cols:
                try:
                    cursor.execute(
                        "ALTER TABLE badge_definitions ADD COLUMN thumb TEXT"
                    )
                except Exception:
                    pass

            # NIP-58 badge awards (kind 8): when a user earned a badge, for
            # the dialog's "awarded <date>" line (spec badges-ux-v1 P1).
            # Keyed by (awarded-pubkey, definition coordinate) — a re-award
            # replaces the older date.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS badge_awards (
                    pubkey TEXT,
                    coordinate TEXT,
                    award_id TEXT,
                    awarded_at INTEGER,
                    PRIMARY KEY(pubkey, coordinate)
                )
            """)

            # GNOSTR-REP (Miku proposal P3): addressable reputation feedback
            # (Mostro kind 38384 snapshots + gnostr-native kind 38386
            # endorsements) keyed per SUBJECT pubkey. One row per event id;
            # re-ingest replaces in place (relay replay / snapshot updates).
            # Aggregation (latest-per-source + weighted mean) lives in
            # reputation.aggregate so this table stays append-shaped.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS reputation_events (
                    event_id TEXT PRIMARY KEY,
                    subject TEXT NOT NULL,
                    source TEXT NOT NULL,
                    kind INTEGER NOT NULL,
                    reviews INTEGER NOT NULL DEFAULT 0,
                    avg REAL,
                    last_rating INTEGER,
                    created_at INTEGER NOT NULL,
                    comment TEXT NOT NULL DEFAULT '',
                    etype TEXT NOT NULL DEFAULT ''
                )
            """)
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_reputation_subject "
                "ON reputation_events(subject)"
            )

            # Zaps (spec zaps-payments-v1 §3.3/§2.5): paid-invoice set for the
            # double-pay guard, and the append-only monthly budget ledger.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS paid_invoices (
                    bolt11 TEXT PRIMARY KEY,
                    paid_at INTEGER,
                    amount_msat INTEGER
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS zap_ledger (
                    month TEXT,
                    bolt11 TEXT,
                    sats INTEGER
                )
            """)
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_zap_ledger_month "
                "ON zap_ledger(month)"
            )
            # GNOSTR-MONEY-BUDGET: pending reservations — a row inserted
            # BEFORE pay_invoice goes out, inside the SAME BEGIN IMMEDIATE
            # transaction that re-checks the month sum (settled ledger +
            # outstanding pending). Closes the check_budget -> pay_invoice
            # TOCTOU window (two concurrent zaps to different invoices both
            # seeing the same `spent`) and the crash/power-off desync (a pay
            # that settled but died before _record_paid stays visible to the
            # budget as pending until the stale-pending sweep reconciles it).
            # A parallel table (not a zap_ledger status column) keeps the
            # ledger append-only and needs no ALTER migration.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS zap_pending (
                    bolt11 TEXT PRIMARY KEY,
                    month TEXT,
                    sats INTEGER,
                    created_at INTEGER
                )
            """)

            # Zaps-B (spec zaps-payments-v1 §1.4): verified 9735 receipts.
            # event_id PK dedupes relay echoes (same event id); split
            # payments are distinct rows summed by the aggregate queries.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS zaps (
                    event_id TEXT PRIMARY KEY,
                    bolt11 TEXT,
                    request_id TEXT,
                    sender TEXT,
                    recipient TEXT,
                    target_event TEXT,
                    msat INTEGER,
                    comment TEXT,
                    ts INTEGER
                )
            """)
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_zaps_target "
                "ON zaps(target_event)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_zaps_recipient "
                "ON zaps(recipient, ts)"
            )
            # Rule 6 dedupe key: one receipt per bolt11 even if a relay
            # re-echoed it as a differently-signed event.
            cursor.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_zaps_bolt11 "
                "ON zaps(bolt11)"
            )

            # algofeed-v1 §3: per-post engagement aggregates backing the
            # ranked Global feed. One row per kind-1 post, created at ingest
            # with zero aggregates; only ever UPDATEd after that. own_score is
            # the author-agnostic base (reply inheritance is added in P2);
            # score is the final value the page query orders on.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS post_stats (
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
                    reply_count INTEGER NOT NULL DEFAULT 0,
                    eng_score REAL NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL
                )
            """)
            # engfeed-v1: engagement-max aggregates. ALTER for pre-existing
            # DBs (same shape as the events column migration above).
            _ps_cols = {
                r[1] for r in cursor.execute("PRAGMA table_info(post_stats)")
            }
            for _col, _decl in (
                ("reply_count", "INTEGER NOT NULL DEFAULT 0"),
                ("eng_score", "REAL NOT NULL DEFAULT 0"),
            ):
                if _col not in _ps_cols:
                    cursor.execute(
                        f"ALTER TABLE post_stats ADD COLUMN {_col} {_decl}"
                    )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_post_stats_score "
                "ON post_stats(score DESC, created_at DESC)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_post_stats_eng "
                "ON post_stats(eng_score DESC, created_at DESC)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_post_stats_react "
                "ON post_stats(reactions DESC, created_at DESC)"
            )
            # engfeed-v1 hotfix: the rank_sweep reply_count self-heal runs a
            # correlated COUNT(*) over c.parent_id for EVERY post_stats row.
            # Without this index that is a full scan per row - O(N^2); measured
            # 46 s vs 0.03 s at 30k rows, holding self.lock and freezing the
            # main thread's first post-login DB read (welcome-screen hang).
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_post_stats_parent "
                "ON post_stats(parent_id)"
            )

            # trust-shield-v1 §5.2: NIP-85 kind-30382 provider ranks.
            # rank_updated = the rank event's created_at (provider's clock,
            # R6 selection key); fetched_at = our wall clock (staleness).
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS trust_ranks (
                    provider TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    rank INTEGER NOT NULL CHECK (rank BETWEEN 0 AND 100),
                    rank_updated INTEGER NOT NULL,
                    fetched_at INTEGER NOT NULL,
                    PRIMARY KEY (provider, subject)
                )
                """
            )

            # NIPW1126-P1 list-guard state (spec nipw1126-p1-list-guard-v1
            # §database_seam_additions). One tiny key-value table instead of a
            # column per field: list planning state is a handful of small JSON
            # blobs and a new table costs no migration for existing DBs.
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS client_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )

            # NIPW-UA 3.7 DEVICE QUEUE (spec legible-failures-v1 §3). When no
            # sync server takes a signed event, the event stays HERE — that is
            # what makes the card sentence "Post saved to this device" a fact
            # instead of a hope. `event` is the full signed event JSON (it is
            # re-published verbatim later; re-signing would move created_at
            # and change the event id, breaking threads and dedupe).
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS outbox (
                    id TEXT PRIMARY KEY,
                    label TEXT,
                    event TEXT NOT NULL,
                    queued_at INTEGER,
                    attempts INTEGER DEFAULT 0,
                    last_error TEXT
                )
                """
            )

            # Indexes for feed queries (JOIN on pubkey + ORDER BY created_at).
            # Without these, feed loads full-table-scan on a growing DB.
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_feed "
                "ON events(pubkey, kind, created_at)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_created " "ON events(created_at)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_following_owner "
                "ON following(owner_pubkey)"
            )

            # ACCOUNT SCOPING (spec nipw-accounts-v1 §2): outbox rows carry
            # the pubkey that queued them, so a post queued under account A
            # can never flush under account B. Legacy rows keep "" and are
            # backfilled to the first account that binds.
            try:
                cursor.execute(
                    "ALTER TABLE outbox ADD COLUMN pubkey TEXT NOT NULL DEFAULT ''"
                )
            except sqlite3.OperationalError:
                pass  # column already present

            self.conn.commit()
            print(f"✅ Database initialized at: {self.db_path}")
        except Exception as e:
            print(f"❌ Database Init Error: {e}")
            traceback.print_exc()

    def save_event(self, event):
        """Persist a single event. Thin wrapper over save_events so every
        existing caller (publish echo, DM rumor row, backfill helpers) keeps
        its exact behavior; the batching lives in client._buffer_event."""
        self.save_events([event])

    def save_events(self, events):
        """Persist a batch of events with ONE executemany + ONE commit
        (gnostr-startup-2: the relay ingestion burst used to mean one
        fsync per event while the main thread's feed read waited on the
        same lock — the startup hang). INSERT OR IGNORE dedupes both relay
        echoes inside a batch and rows already in the table. Atomic: a
        mid-batch failure rolls the whole batch back rather than leaving a
        partial transaction for the next commit to publish. Malformed rows
        (missing keys) are skipped with a log line, same as save_event."""
        if not self.conn or not events:
            return
        # RANKSWEEP-FIX ingest guard: relays carry spam stamped years in
        # the future, and a future created_at poisons the decay sweep
        # (see rank_sweep). Mainstream relays reject kind-1 events stamped
        # ahead of the clock; we match that at save time with 600 s of
        # clock-skew slack. The event is simply not stored - relays keep
        # serving it, so it lands normally once its stamp ages - and no
        # post_stats row is ever created for it (this is the single
        # persistence gate, so relay re-delivery/reconcile paths cannot
        # resurrect a skipped row). Stamp-normalizing is NOT done: the
        # stored event must stay byte-identical to its id/sig.
        now = int(time.time())
        kept = []
        skipped_future = 0
        for event in events:
            try:
                if (
                    isinstance(event, dict)
                    and event.get("kind") == 1
                    and int(event.get("created_at") or 0) > now + 600
                ):
                    skipped_future += 1
                    continue
            except (TypeError, ValueError):
                pass  # malformed stamp falls into the malformed-row skip
            kept.append(event)
        if skipped_future:
            print(
                f"⚠️ DB Save Events skipped {skipped_future} "
                f"future-dated kind-1 event(s)"
            )
        events = kept
        if not events:
            return
        rows = []
        for event in events:
            try:
                rows.append(
                    (
                        event["id"],
                        event["pubkey"],
                        event["created_at"],
                        event["kind"],
                        event["content"],
                        json.dumps(event["tags"]),
                        event["sig"],
                        # GNOSTR-FLX3 A: verdict stamped by the verify
                        # worker (absent = NULL = never computed).
                        event.get("_mute_flag"),
                        event.get("_mute_reason"),
                        event.get("_mute_ver"),
                        # FEED-FILTER: classifier verdict stamped at
                        # ingestion (same path as post_stats) so every
                        # Global ranking page can filter on the flag.
                        (
                            1
                            if event["kind"] == 1 and is_machine_note(event["content"])
                            else 0
                        ),
                    )
                )
            except Exception as e:
                print(f"⚠️ DB Save Events skipped malformed event: {e}")
        if not rows:
            return
        with self.lock:
            try:
                cur = self.conn.cursor()
                # algofeed-v1 §4.1 echo gate: capture which kind-6/7 ids are
                # already stored BEFORE the INSERT, so a relay echo of an
                # already-counted reaction never inflates the counters
                # (INSERT OR IGNORE swallows echoes silently; §4.2's receipt
                # gate is the precedent).
                react_ids = [
                    ev["id"]
                    for ev in events
                    if isinstance(ev, dict) and ev.get("kind") in (6, 7)
                ]
                pre_existing = set()
                if react_ids:
                    marks = ",".join("?" * len(react_ids))
                    pre_existing = {
                        r[0]
                        for r in cur.execute(
                            f"SELECT id FROM events WHERE id IN ({marks})",
                            react_ids,
                        ).fetchall()
                    }
                cur.executemany(
                    """
                    INSERT OR IGNORE INTO events (
                        id, pubkey, created_at, kind, content, tags, sig,
                        mute_flag, mute_reason, mute_ver, machine_note
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                    rows,
                )
                self._save_events_post_stats(cur, events, pre_existing)
                self.conn.commit()
            except Exception as e:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
                print(f"⚠️ DB Save Events Error: {e}")

    def _save_events_post_stats(self, cur, events, pre_existing=frozenset()):
        """algofeed-v1 §4.1: keep post_stats in step with the events batch,
        inside the SAME transaction as the event INSERT. Kind-1 posts get a
        zero-aggregate row (INSERT OR IGNORE - batched), with parent_id =
        first e-tag target stamped for replies (§9.4 P2 - the decay sweep's
        inheritance step reads it); kind-6/7 events
        apply a first-e-tag delta (reposts +1 per kind-6; reactions +1 per
        kind-7 '+', -1 per '-', other emoji no-op). Echoes (ids in
        pre_existing) and in-batch repeats contribute no delta. The delta
        UPDATE only touches existing rows, so a reaction for a not-yet-
        ingested post is a no-op - the §12 backfill covers the historical
        case."""
        now = int(time.time())
        post_rows = []
        stamp_rows = []
        deltas = {}
        seen_react_ids = set()
        for event in events:
            kind = event.get("kind")
            if kind == 1:
                try:
                    parent_id = None
                    for tag in event.get("tags") or []:
                        if (
                            isinstance(tag, (list, tuple))
                            and len(tag) >= 2
                            and tag[0] == "e"
                        ):
                            parent_id = tag[1]
                            break
                    post_rows.append((event["id"], event["created_at"], parent_id, now))
                    if parent_id is not None:
                        stamp_rows.append((parent_id, event["id"]))
                except Exception:
                    continue
            elif kind in (6, 7):
                if event.get("id") in pre_existing or event.get("id") in seen_react_ids:
                    continue
                seen_react_ids.add(event.get("id"))
                target = None
                for tag in event.get("tags") or []:
                    if (
                        isinstance(tag, (list, tuple))
                        and len(tag) >= 2
                        and tag[0] == "e"
                    ):
                        target = tag[1]
                        break
                if not target:
                    continue
                d = deltas.setdefault(target, [0, 0])
                if kind == 6:
                    d[1] += 1
                else:
                    content = (event.get("content") or "").strip()
                    if content == "+":
                        d[0] += 1
                    elif content == "-":
                        d[0] -= 1
        if post_rows:
            cur.executemany(
                "INSERT OR IGNORE INTO post_stats "
                "(event_id, created_at, parent_id, updated_at) "
                "VALUES (?, ?, ?, ?)",
                post_rows,
            )
        if stamp_rows:
            # Self-heal for the P1->P2 upgrade: a reply re-ingested after
            # P2 gets its parent_id stamped even though the row (and the
            # event) already existed without it. Never overwrites.
            cur.executemany(
                "UPDATE post_stats SET parent_id = ? "
                "WHERE event_id = ? AND parent_id IS NULL",
                stamp_rows,
            )
        if deltas:
            cur.executemany(
                "UPDATE post_stats SET reactions = reactions + ?, "
                "reposts = reposts + ?, updated_at = ? WHERE event_id = ?",
                [
                    (d[0], d[1], now, target)
                    for target, d in deltas.items()
                ],
            )

    def is_invoice_paid(self, bolt11):
        """Double-pay guard (spec zaps-payments-v1 §3.3): True when this
        bolt11 was already paid through this app."""
        if not self.conn:
            return False
        with self.lock:
            try:
                cur = self.conn.cursor()
                cur.execute("SELECT 1 FROM paid_invoices WHERE bolt11 = ?", (bolt11,))
                return cur.fetchone() is not None
            except Exception as e:
                print(f"⚠️ DB is_invoice_paid Error: {e}")
                return False

    def record_zap_payment(self, bolt11, month, sats, amount_msat):
        """Persist a settled pay: paid_invoices set + append-only zap_ledger
        row for the monthly budget (spec §2.5/§3.3). Ledger is append-only:
        a re-record of the same bolt11 updates paid_invoices but never
        double-counts the ledger (guarded by is_invoice_paid upstream; a
        duplicate here is a no-op).

        GNOSTR-MONEY-BUDGET: settling clears the pending reservation in the
        SAME transaction — a settled zap can never be double-counted
        (ledger + stale pending) and a crash after this commit leaves
        nothing behind for the sweep to mis-settle.
        """
        if not self.conn:
            return
        with self.lock:
            try:
                cur = self.conn.cursor()
                cur.execute(
                    "DELETE FROM zap_pending WHERE bolt11 = ?", (bolt11,)
                )
                cur.execute("SELECT 1 FROM paid_invoices WHERE bolt11 = ?", (bolt11,))
                if cur.fetchone() is not None:
                    self.conn.commit()
                    return
                now = int(time.time())
                cur.execute(
                    "INSERT INTO paid_invoices (bolt11, paid_at, amount_msat) "
                    "VALUES (?, ?, ?)",
                    (bolt11, now, amount_msat),
                )
                cur.execute(
                    "INSERT INTO zap_ledger (month, bolt11, sats) VALUES (?, ?, ?)",
                    (month, bolt11, sats),
                )
                self.conn.commit()
            except Exception as e:
                print(f"⚠️ DB record_zap_payment Error: {e}")

    def zap_month_spent(self, month):
        """Sats paid this month (GNOSTR-MONEY-BUDGET: settled ledger PLUS
        outstanding pending reservations — a crash/timeout between pay and
        settle must keep the spend budget-visible)."""
        if not self.conn:
            return 0
        with self.lock:
            try:
                cur = self.conn.cursor()
                cur.execute(
                    "SELECT COALESCE(SUM(sats), 0) FROM ("
                    "SELECT sats FROM zap_ledger WHERE month = ? "
                    "UNION ALL "
                    "SELECT sats FROM zap_pending WHERE month = ?)",
                    (month, month),
                )
                return int(cur.fetchone()[0])
            except Exception as e:
                print(f"⚠️ DB zap_month_spent Error: {e}")
                return 0

    def _begin_immediate(self, cur):
        """Explicit BEGIN IMMEDIATE with one retry. A leftover open
        transaction from an earlier failed write (legacy isolation_level)
        would otherwise make BEGIN fail; the rollback clears it — safe
        because callers hold self.lock, so nobody else is mid-write."""
        try:
            cur.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            self.conn.rollback()
            cur.execute("BEGIN IMMEDIATE")

    def reserve_zap_payment(self, bolt11, month, sats, budget):
        """Atomic budget check + pending reservation (GNOSTR-MONEY-BUDGET).

        ONE BEGIN IMMEDIATE transaction re-checks the month sum (settled
        ledger + outstanding pending) and inserts the pending row, so two
        concurrent zaps to DIFFERENT invoices can no longer both see the
        same `spent` and double-spend the monthly cap (the old
        check_budget -> pay_invoice window was a TOCTOU).

        Raises QuotaExceededError when the cap would be exceeded (no row
        written); returns False when the invoice is already recorded paid
        (no reservation made); True when the reservation is live. The pay
        path settles via record_zap_payment (same-tx clear) or clears the
        row on definitive terminal errors; timeouts/crash leave it pending
        for the stale-pending sweep.
        """
        if not self.conn:
            return True
        from gnostr.wallet.backend import QuotaExceededError
        with self.lock:
            cur = self.conn.cursor()
            self._begin_immediate(cur)
            try:
                cur.execute(
                    "SELECT 1 FROM paid_invoices WHERE bolt11 = ?", (bolt11,)
                )
                if cur.fetchone() is not None:
                    self.conn.commit()
                    return False
                spent = 0
                cur.execute(
                    "SELECT COALESCE(SUM(sats), 0) FROM zap_ledger WHERE month = ?",
                    (month,),
                )
                spent += int(cur.fetchone()[0])
                cur.execute(
                    "SELECT COALESCE(SUM(sats), 0) FROM zap_pending WHERE month = ?",
                    (month,),
                )
                spent += int(cur.fetchone()[0])
                if budget is not None and spent + sats > budget:
                    self.conn.rollback()
                    raise QuotaExceededError(
                        f"monthly zap budget exhausted ({spent} + {sats} > {budget} sats)",
                        code="QUOTA_EXCEEDED",
                    )
                cur.execute(
                    "INSERT OR REPLACE INTO zap_pending "
                    "(bolt11, month, sats, created_at) VALUES (?, ?, ?, ?)",
                    (bolt11, month, sats, int(time.time())),
                )
                self.conn.commit()
                return True
            except QuotaExceededError:
                raise
            except Exception:
                self.conn.rollback()
                raise

    def has_pending_reservation(self, bolt11):
        """True when a pending reservation row exists — the reconcile-first
        gate for a failed pre-pay lookup (GNOSTR-MONEY-BUDGET Guard 3)."""
        if not self.conn:
            return False
        with self.lock:
            try:
                cur = self.conn.cursor()
                cur.execute("SELECT 1 FROM zap_pending WHERE bolt11 = ?", (bolt11,))
                return cur.fetchone() is not None
            except Exception as e:
                print(f"⚠️ DB has_pending_reservation Error: {e}")
                return False

    def get_pending_reservations(self):
        """Outstanding pending reservations as (bolt11, month, sats) —
        input for the stale-pending sweep on next connect."""
        if not self.conn:
            return []
        with self.lock:
            try:
                cur = self.conn.cursor()
                cur.execute(
                    "SELECT bolt11, month, sats FROM zap_pending ORDER BY created_at"
                )
                return [(r[0], r[1], int(r[2] or 0)) for r in cur.fetchall()]
            except Exception as e:
                print(f"⚠️ DB get_pending_reservations Error: {e}")
                return []

    def clear_zap_reservation(self, bolt11):
        """Drop a pending reservation (definitive terminal pay error, or a
        confirmed-unknown row on the stale-pending sweep)."""
        if not self.conn:
            return
        with self.lock:
            try:
                cur = self.conn.cursor()
                cur.execute("DELETE FROM zap_pending WHERE bolt11 = ?", (bolt11,))
                self.conn.commit()
            except Exception as e:
                print(f"⚠️ DB clear_zap_reservation Error: {e}")

    # --- received zaps (Zaps-B, spec zaps-payments-v1 §1.4) --------------

    def save_zap(self, info):
        """Persist a *verified* 9735 receipt (verify_9735 output dict).
        INSERT OR IGNORE on both dedupe keys: event_id (relay echo of the
        same event) and bolt11 (rule 6: one receipt per zap request)."""
        if not self.conn:
            return
        # A self-signed 9735 request can carry a negative amount_msat; a
        # negative zap must never subtract from a score (log() domain →
        # NULL → NOT NULL violation freezes the rank sweep). Clamp at the
        # boundary so both the zaps row and the inline aggregate stay >= 0.
        try:
            info = {**info, "amount_msat": max(0, int(info["amount_msat"]))}
        except (KeyError, TypeError, ValueError):
            pass
        with self.lock:
            try:
                cur = self.conn.cursor()
                cur.execute(
                    """
                    INSERT OR IGNORE INTO zaps
                        (event_id, bolt11, request_id, sender, recipient,
                         target_event, msat, comment, ts)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        info["event_id"],
                        info.get("bolt11"),
                        info["request_id"],
                        info["sender"],
                        info["recipient"],
                        info.get("target_e"),
                        info["amount_msat"],
                        info.get("comment", ""),
                        int(info.get("ts") or 0) or int(time.time()),
                    ),
                )
                if cur.rowcount > 0 and info.get("target_e"):
                    # algofeed-v1 §4.2: dedupe gate passed - a relay echo of
                    # the same 9735 never double-counts. Aggregate increment
                    # (per-zap CAP_SATS=250 cap, FOLLOW_WEIGHT=2.0) plus the
                    # inline single-row score recompute, same transaction.
                    now = int(time.time())
                    msat = int(info["amount_msat"])
                    sender = info["sender"]
                    me = self._acct
                    target = info["target_e"]
                    cur.execute(
                        """
                        UPDATE post_stats SET
                            zap_count        = zap_count + 1,
                            zap_sats         = zap_sats + CAST(? AS INTEGER),
                            zap_follow_count = zap_follow_count + (
                                SELECT COUNT(*) FROM following
                                WHERE owner_pubkey = ?
                                  AND followed_pubkey = ?),
                            zap_weighted     = zap_weighted
                                + MAX(0.0, MIN(? / 1000.0, 250.0))
                                * (CASE WHEN EXISTS(SELECT 1 FROM following
                                       WHERE owner_pubkey = ?
                                         AND followed_pubkey = ?)
                                       THEN 2.0 ELSE 1.0 END),
                            updated_at       = ?
                        WHERE event_id = ?
                        """,
                        (
                            round(msat / 1000),
                            me,
                            sender,
                            msat,
                            me,
                            sender,
                            now,
                            target,
                        ),
                    )
                    # RANKSWEEP-FIX: clamp the decay age at 0 (a future
                    # created_at makes ? - created_at negative; exp()
                    # overflows to Inf, 0.0 * Inf is NaN, SQLite stores
                    # NaN as NULL -> NOT NULL violation) + COALESCE belt;
                    # same treatment as rank_sweep.
                    cur.execute(
                        """
                        UPDATE post_stats SET
                            own_score = COALESCE(CASE
                                WHEN ? - created_at > 604800 THEN 0.0
                                ELSE log(2.718281828459045, 1.0 + MAX(0.0, zap_weighted))
                                     * exp(-0.6931471805599453
                                           * MAX(? - created_at, 0.0) / 43200.0)
                            END, 0.0),
                            score = COALESCE(CASE
                                WHEN ? - created_at > 604800 THEN 0.0
                                ELSE log(2.718281828459045, 1.0 + MAX(0.0, zap_weighted))
                                     * exp(-0.6931471805599453
                                           * MAX(? - created_at, 0.0) / 43200.0)
                            END, 0.0)
                            + 0.25 * COALESCE((SELECT pp.own_score
                                                FROM post_stats pp
                                                WHERE pp.event_id =
                                                      post_stats.parent_id),
                                               0.0),
                            eng_score = COALESCE(CASE
                                WHEN ? - created_at > 604800 THEN 0.0
                                ELSE log(2.718281828459045, 1.0 + MAX(0.0,
                                     3.0 * reply_count + 2.0 * reposts
                                     + reactions + zap_weighted))
                                     * exp(-0.6931471805599453
                                           * MAX(? - created_at, 0.0) / 43200.0)
                            END, 0.0),
                            updated_at = ?
                        WHERE event_id = ?
                    """,
                        (now, now, now, now, now, now, now, target),
                    )
                self.conn.commit()
            except Exception as e:
                print(f"⚠️ DB save_zap Error: {e}")

    def zap_totals_for_events(self, event_ids):
        """{event_id: msat} over verified receipts (split receipts summed).
        Events with no zaps are absent from the map."""
        if not self.conn or not event_ids:
            return {}
        with self.lock:
            try:
                cur = self.conn.cursor()
                marks = ",".join("?" * len(event_ids))
                cur.execute(
                    f"SELECT target_event, SUM(msat) FROM zaps "
                    f"WHERE target_event IN ({marks}) GROUP BY target_event",
                    list(event_ids),
                )
                return {row[0]: int(row[1]) for row in cur.fetchall()}
            except Exception as e:
                print(f"⚠️ DB zap_totals_for_events Error: {e}")
                return {}

    def user_zapped_event(self, event_id, pubkey):
        """True if a verified 9735 receipt exists with sender=pubkey for
        target_event=event_id. Drives the zap-button highlight (consolidated
        zap button: highlighted once you've zapped, per zaps-payments-v1 UX)."""
        if not self.conn or not event_id or not pubkey:
            return False
        with self.lock:
            try:
                row = self.conn.execute(
                    "SELECT 1 FROM zaps WHERE target_event=? AND sender=? LIMIT 1",
                    (event_id, pubkey),
                ).fetchone()
                return row is not None
            except Exception as e:
                print(f"⚠️ DB user_zapped_event Error: {e}")
                return False

    def engagement_tallies_for_events(self, event_ids):
        """{event_id: {"likes": n, "reposts": n, "replies": n[, "reactions":
        {emoji: n}]}} computed from stored events (DB-SEEDED-METRICS, audit
        t_f330cafe Q3; EMOJI-TALLY item 3).

        Feed cards seed their counters from this so counts survive restarts
        instead of living only in session memory while a thread sub is open.
        Tallies mirror the live client.metrics semantics so the seeded base
        and live increments agree:
          * kind 7 -> bucketed on the FIRST e-tag target (same root convention
            as client.get_ref_id) via nostr_utils.reaction_bucket; latest
            reaction per author wins, so a like followed by an unlike ('-')
            nets to zero (audit item 1). Like-bucket content ('', '+', plain
            text) feeds 'likes'; emoji content feeds a per-emoji 'reactions'
            tally keyed by the variation-selector-normalized emoji (❤ == ❤️),
            so emoji stop folding into the heart integer (item 3);
          * kind 6 -> repost;
          * kind 1 -> reply.
        Events with no stored engagement are absent from the map (same
        "absent at zero" contract as zap_totals_for_events); a 'reactions'
        key appears only when that post has emoji reactions.
        """
        from . import nostr_utils

        ids = [i for i in event_ids if i]
        if not self.conn or not ids:
            return {}
        want = set(ids)
        with self.lock:
            try:
                cur = self.conn.cursor()
                clauses = " OR ".join("tags LIKE ?" for _ in want)
                cur.execute(
                    f"SELECT kind, pubkey, content, created_at, tags "
                    f"FROM events WHERE kind IN (1, 6, 7) AND ({clauses})",
                    [f"%{i}%" for i in want],
                )
                rows = cur.fetchall()
            except Exception as e:
                print(f"⚠️ DB engagement_tallies_for_events Error: {e}")
                return {}
        tallies = {i: {"likes": 0, "reposts": 0, "replies": 0} for i in want}
        # kind 7 needs per-author resolution (like -> unlike nets to zero),
        # keyed by (target, author) keeping the newest content.
        latest_rx = {}
        for kind, pubkey, content, created_at, tags_json in rows:
            try:
                tags = json.loads(tags_json or "[]")
            except Exception:
                continue
            target = None
            for t in tags:
                if t and t[0] == "e" and len(t) > 1:
                    target = t[1]
                    break
            if target not in want:
                continue
            if kind == 7:
                key = (target, pubkey)
                prev = latest_rx.get(key)
                if prev is None or (created_at or 0) >= prev[0]:
                    latest_rx[key] = (created_at or 0, content)
            elif kind == 6:
                tallies[target]["reposts"] += 1
            else:
                tallies[target]["replies"] += 1
        # EMOJI-TALLY (audit item 3): emoji-bucket content tallies per emoji in
        # its own map so it never folds into the 'likes' int; attached to the
        # tallies afterwards (key present only when non-empty, matching the
        # absent-at-zero contract).
        reaction_tally = {}  # target -> {normalized emoji: count}
        for (target, _pk), (_ts, content) in latest_rx.items():
            bucket = nostr_utils.reaction_bucket(content)
            if bucket == "emoji":
                rx = reaction_tally.setdefault(target, {})
                em = nostr_utils.normalize_reaction_emoji(content)
                rx[em] = rx.get(em, 0) + 1
            elif bucket == "like":
                tallies[target]["likes"] += 1
            # 'dislike' (a retraction left standing as the author's latest)
            # nets nothing — audit item 1.
        for target, rx in reaction_tally.items():
            tallies[target]["reactions"] = rx
        return {i: t for i, t in tallies.items() if any(t.values())}

    def reactions_for_event(self, event_id):
        """EMOJI-TALLY (audit t_f330cafe item 3): kind-7 reactions targeting
        event_id, netted per author (latest reaction wins, mirroring
        engagement_tallies_for_events) and newest-first:
        [{"pubkey", "content", "created_at"}]. The display layer groups and
        buckets them (nostr_utils.reaction_bucket); the DB stays generic.
        First-'e'-tag target matching is shared with the tally path so a
        reaction on a reply counts against its thread root, not a wrong id.
        """
        if not self.conn or not event_id:
            return []
        latest = {}
        with self.lock:
            try:
                cur = self.conn.execute(
                    "SELECT pubkey, content, created_at, tags FROM events "
                    "WHERE kind = 7 AND tags LIKE ?",
                    (f"%{event_id}%",),
                )
                rows = cur.fetchall()
            except Exception as e:
                print(f"⚠️ DB reactions_for_event Error: {e}")
                return []
        for pubkey, content, created_at, tags_json in rows:
            try:
                tags = json.loads(tags_json or "[]")
            except Exception:
                continue
            target = None
            for t in tags:
                if t and t[0] == "e" and len(t) > 1:
                    target = t[1]
                    break
            if target != event_id:
                continue
            prev = latest.get(pubkey)
            ts = created_at or 0
            if prev is None or ts >= prev[2]:
                latest[pubkey] = (pubkey, content, ts)
        return [
            {"pubkey": pk, "content": c, "created_at": ts}
            for pk, c, ts in sorted(latest.values(), key=lambda r: r[2], reverse=True)
        ]

    def zap_totals_for_profiles(self, pubkeys):
        """{recipient_pubkey: msat} over verified receipts."""
        if not self.conn or not pubkeys:
            return {}
        with self.lock:
            try:
                cur = self.conn.cursor()
                marks = ",".join("?" * len(pubkeys))
                cur.execute(
                    f"SELECT recipient, SUM(msat) FROM zaps "
                    f"WHERE recipient IN ({marks}) GROUP BY recipient",
                    list(pubkeys),
                )
                return {row[0]: int(row[1]) for row in cur.fetchall()}
            except Exception as e:
                print(f"⚠️ DB zap_totals_for_profiles Error: {e}")
                return {}

    def zaps_for_event(self, event_id):
        """Receipt rows for one target event, newest first:
        [{sender, msat, comment, ts}, ...] — the tap-through list."""
        if not self.conn:
            return []
        with self.lock:
            try:
                cur = self.conn.cursor()
                cur.execute(
                    "SELECT sender, msat, comment, ts FROM zaps "
                    "WHERE target_event = ? ORDER BY ts DESC",
                    (event_id,),
                )
                return [
                    {
                        "sender": r[0],
                        "msat": int(r[1]),
                        "comment": r[2] or "",
                        "ts": int(r[3]),
                    }
                    for r in cur.fetchall()
                ]
            except Exception as e:
                print(f"⚠️ DB zaps_for_event Error: {e}")
                return []

    def zaps_received(self, pubkey, limit=50):
        """Recent incoming zaps to `pubkey` (own-received view, newest
        first): [{sender, msat, comment, ts, target_event}, ...]."""
        if not self.conn:
            return []
        with self.lock:
            try:
                cur = self.conn.cursor()
                cur.execute(
                    "SELECT sender, msat, comment, ts, target_event FROM zaps "
                    "WHERE recipient = ? ORDER BY ts DESC LIMIT ?",
                    (pubkey, limit),
                )
                return [
                    {
                        "sender": r[0],
                        "msat": int(r[1]),
                        "comment": r[2] or "",
                        "ts": int(r[3]),
                        "target_event": r[4],
                    }
                    for r in cur.fetchall()
                ]
            except Exception as e:
                print(f"⚠️ DB zaps_received Error: {e}")
                return []

    def save_profile(self, pubkey, content_json, created_at):
        if not self.conn:
            return
        try:
            data = json.loads(content_json)
            name = data.get("name", "")
            display_name = data.get("display_name", "")
            about = data.get("about", "")
            picture = data.get("picture", "")
            website = data.get("website", "")
            banner = data.get("banner", "")
            nip05 = data.get("nip05", "")
            lud16 = data.get("lud16", "")
            bot = 1 if data.get("bot") else 0
            birthday = (
                json.dumps(data["birthday"])
                if isinstance(data.get("birthday"), dict)
                else ""
            )

            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute(
                    """
                    INSERT INTO profiles (pubkey, name, display_name, about, picture,
                        website, banner, nip05, lud16, bot, birthday, raw_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(pubkey) DO UPDATE SET
                        name=excluded.name,
                        display_name=excluded.display_name,
                        about=excluded.about,
                        picture=excluded.picture,
                        website=excluded.website,
                        banner=excluded.banner,
                        nip05=excluded.nip05,
                        lud16=excluded.lud16,
                        bot=excluded.bot,
                        birthday=excluded.birthday,
                        raw_json=excluded.raw_json,
                        updated_at=excluded.updated_at
                    WHERE excluded.updated_at > profiles.updated_at
                """,
                    (
                        pubkey,
                        name,
                        display_name,
                        about,
                        picture,
                        website,
                        banner,
                        nip05,
                        lud16,
                        bot,
                        birthday,
                        content_json,
                        created_at,
                    ),
                )
                self.conn.commit()
        except Exception as e:
            print(f"⚠️ DB Save Profile Error: {e}")
        # GNOSTR-FLX2: this is the only writer of the profiles table, so
        # dropping the cache entry here keeps every get_profile reader
        # fresh without waiting for the profile-updated signal hop.
        self.invalidate_profile_cache(pubkey)

    def get_profile(self, pubkey):
        if not self.conn:
            return None
        # GNOSTR-FLX2: profiles change only via kind-0, but every PostWidget
        # build read one from SQLite — on the FLX1 a relay write burst made
        # those reads queue behind the db lock and froze the main loop for
        # seconds (STALL dumps 1+3). Serve from an LRU; save_profile drops
        # the entry on every write and MainWindow.on_profile_updated drops
        # it on the client signal. Misses (None) are cached too so a cold
        # author costs one query per batch, not one per widget. Returned
        # dicts are copies: callers must not be able to poison the cache.
        with self._profile_cache_lock:
            if pubkey in self._profile_cache:
                self._profile_cache.move_to_end(pubkey)
                cached = self._profile_cache[pubkey]
                return dict(cached) if cached is not None else None
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                f"SELECT {_PROFILE_COLUMNS} FROM profiles WHERE pubkey = ?",
                (pubkey,),
            )
            row = cursor.fetchone()
            result = _profile_dict(row) if row else None
            self._profile_cache_put(pubkey, result)
            return dict(result) if result is not None else None

    def _profile_cache_put(self, pubkey, value):
        with self._profile_cache_lock:
            self._profile_cache[pubkey] = value
            self._profile_cache.move_to_end(pubkey)
            while len(self._profile_cache) > _PROFILE_CACHE_MAX:
                self._profile_cache.popitem(last=False)

    def invalidate_profile_cache(self, pubkey=None):
        """GNOSTR-FLX2: drop profile cache entries (one pubkey, or all when
        None). save_profile calls it on every write; MainWindow.
        on_profile_updated calls it on the client signal."""
        with self._profile_cache_lock:
            if pubkey is None:
                self._profile_cache.clear()
            else:
                self._profile_cache.pop(pubkey, None)

    def get_profiles_bulk(self, pubkeys):
        """GNOSTR-FLX2: batch profile fetch for widget batches — one chunked
        IN query per batch (same pattern as has_events). Warm entries come
        from the get_profile LRU; every miss is cached (found rows and None
        alike) so the per-widget get_profile fallback adds no further query.
        Returns only the found {pubkey: profile} entries."""
        out = {}
        ordered = []
        seen = set()
        for p in pubkeys or []:
            if p and p not in seen:
                seen.add(p)
                ordered.append(p)
        if not ordered:
            return out
        misses = []
        with self._profile_cache_lock:
            for p in ordered:
                if p in self._profile_cache:
                    self._profile_cache.move_to_end(p)
                    if self._profile_cache[p] is not None:
                        out[p] = dict(self._profile_cache[p])
                else:
                    misses.append(p)
        if not misses or not self.conn:
            return out
        found = {}
        try:
            with self.lock:
                cursor = self.conn.cursor()
                for i in range(0, len(misses), 500):
                    chunk = misses[i : i + 500]
                    marks = ",".join("?" * len(chunk))
                    rows = cursor.execute(
                        f"SELECT pubkey, {_PROFILE_COLUMNS} FROM profiles "
                        f"WHERE pubkey IN ({marks})",
                        chunk,
                    ).fetchall()
                    for row in rows:
                        found[row[0]] = _profile_dict(row[1:])
                for p in misses:
                    self._profile_cache_put(p, found.get(p))
        except Exception as e:
            print(f"⚠️ DB get_profiles_bulk Error: {e}")
            return out
        for p, prof in found.items():
            out[p] = dict(prof)
        return out

    def save_external_identities(self, pubkey, identities):
        """Store NIP-39 external identities (list of dicts) as JSON in the
        dedicated external_identities column. Creates the row if absent."""
        if not self.conn:
            return
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute(
                    "INSERT INTO profiles (pubkey, updated_at) VALUES (?, 0) "
                    "ON CONFLICT(pubkey) DO NOTHING",
                    (pubkey,),
                )
                cursor.execute(
                    "UPDATE profiles SET external_identities = ? WHERE pubkey = ?",
                    (json.dumps(identities), pubkey),
                )
                self.conn.commit()
            except Exception as e:
                print(f"⚠️ DB External Identities Error: {e}")

    def get_external_identities(self, pubkey):
        """Return the stored NIP-39 external identities for a pubkey."""
        if not self.conn:
            return []
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT external_identities FROM profiles WHERE pubkey = ?",
                (pubkey,),
            )
            row = cursor.fetchone()
            if not row or not row[0]:
                return []
            try:
                data = json.loads(row[0])
                return data if isinstance(data, list) else []
            except Exception:
                return []

    def save_profile_badges(self, pubkey, badges):
        """Store NIP-58 profile badges (list of (a,e) pairs) as JSON in the
        dedicated profile_badges column. Creates the row if absent."""
        if not self.conn:
            return
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute(
                    "INSERT INTO profiles (pubkey, updated_at) VALUES (?, 0) "
                    "ON CONFLICT(pubkey) DO NOTHING",
                    (pubkey,),
                )
                cursor.execute(
                    "UPDATE profiles SET profile_badges = ? WHERE pubkey = ?",
                    (json.dumps(badges), pubkey),
                )
                self.conn.commit()
            except Exception as e:
                print(f"⚠️ DB Profile Badges Error: {e}")

    def get_profile_badges(self, pubkey):
        """Return the stored NIP-58 profile badges for a pubkey."""
        if not self.conn:
            return []
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT profile_badges FROM profiles WHERE pubkey = ?", (pubkey,)
            )
            row = cursor.fetchone()
            if not row or not row[0]:
                return []
            try:
                data = json.loads(row[0])
                return data if isinstance(data, list) else []
            except Exception:
                return []

    def save_reputation_event(self, row):
        """Store one normalized reputation feedback row (reputation.py
        parse_feedback_event output). Idempotent: re-ingesting the same event
        id replaces it in place (GNOSTR-REP reader-only card)."""
        if not self.conn or not row:
            return
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute(
                    """
                    INSERT INTO reputation_events (event_id, subject, source, kind,
                        reviews, avg, last_rating, created_at, comment, etype)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(event_id) DO UPDATE SET
                        reviews=excluded.reviews, avg=excluded.avg,
                        last_rating=excluded.last_rating,
                        created_at=excluded.created_at,
                        comment=excluded.comment, etype=excluded.etype
                    """,
                    (
                        row["event_id"],
                        row["subject"],
                        row["source"],
                        row["kind"],
                        row["reviews"],
                        row["avg"],
                        row["last_rating"],
                        row["created_at"],
                        row.get("comment", ""),
                        row.get("etype", ""),
                    ),
                )
                self.conn.commit()
            except Exception as e:
                print(f"⚠️ DB Reputation Event Error: {e}")

    def get_reputation_events(self, subject):
        """All stored feedback rows for a SUBJECT pubkey (d-tag), oldest
        first. Normalization/aggregation is reputation.aggregate's job."""
        if not self.conn:
            return []
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT event_id, subject, source, kind, reviews, avg, last_rating,"
                " created_at, comment, etype FROM reputation_events"
                " WHERE subject = ? ORDER BY created_at ASC",
                (subject,),
            )
            return [
                {
                    "event_id": r[0],
                    "subject": r[1],
                    "source": r[2],
                    "kind": r[3],
                    "reviews": r[4],
                    "avg": r[5],
                    "last_rating": r[6],
                    "created_at": r[7],
                    "comment": r[8],
                    "etype": r[9],
                }
                for r in cursor.fetchall()
            ]

    def save_badge_definition(self, event):
        """Store a NIP-58 badge definition (kind 30009) so badge images can be
        resolved later. Keyed by its addressable coordinate (kind:pubkey:d-tag)."""
        if not self.conn:
            return
        d_tag = ""
        for t in event.get("tags", []):
            if len(t) >= 2 and t[0] == "d":
                d_tag = t[1]
                break
        if not d_tag:
            return
        coordinate = f"30009:{event['pubkey']}:{d_tag}"
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute(
                    "INSERT INTO badge_definitions (coordinate, pubkey, d_tag, "
                    "name, image, thumb, description, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(coordinate) DO UPDATE SET "
                    "name=excluded.name, image=excluded.image, "
                    "thumb=excluded.thumb, "
                    "description=excluded.description, updated_at=excluded.updated_at",
                    (
                        coordinate,
                        event["pubkey"],
                        d_tag,
                        self._tag_value(event, "name"),
                        self._tag_value(event, "image"),
                        self._tag_value(event, "thumb"),
                        self._tag_value(event, "description"),
                        event["created_at"],
                    ),
                )
                self.conn.commit()
            except Exception as e:
                print(f"⚠️ DB Badge Definition Error: {e}")

    def get_badge_definition(self, coordinate):
        """Return a stored NIP-58 badge definition by coordinate, or None."""
        if not self.conn:
            return None
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT coordinate, pubkey, d_tag, name, image, thumb, description "
                "FROM badge_definitions WHERE coordinate = ?",
                (coordinate,),
            )
            row = cursor.fetchone()
            if row:
                return {
                    "coordinate": row[0],
                    "pubkey": row[1],
                    "d_tag": row[2],
                    "name": row[3],
                    "image": row[4],
                    "thumb": row[5],
                    "description": row[6],
                }
            return None

    def save_badge_award(self, event):
        """Store a NIP-58 kind-8 award date. The awardee is the first `p`
        tag, the definition coordinate is the `a` tag; either missing means
        the award cannot be attributed and is skipped."""
        if not self.conn:
            return
        awardee = self._tag_value(event, "p")
        coordinate = self._tag_value(event, "a")
        if not awardee or not coordinate:
            return
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute(
                    "INSERT INTO badge_awards (pubkey, coordinate, award_id, "
                    "awarded_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(pubkey, coordinate) DO UPDATE SET "
                    "award_id=excluded.award_id, awarded_at=excluded.awarded_at",
                    (
                        awardee,
                        coordinate,
                        event.get("id", ""),
                        event.get("created_at", 0),
                    ),
                )
                self.conn.commit()
            except Exception as e:
                print(f"⚠️ DB Badge Award Error: {e}")

    def get_badge_award(self, pubkey, coordinate):
        """Return {'award_id', 'awarded_at'} for a (pubkey, coord) award, or
        None when the award date is unknown."""
        if not self.conn:
            return None
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT award_id, awarded_at FROM badge_awards "
                "WHERE pubkey = ? AND coordinate = ?",
                (pubkey, coordinate),
            )
            row = cursor.fetchone()
            if row:
                return {"award_id": row[0], "awarded_at": row[1]}
            return None

    @staticmethod
    def _tag_value(event, key):
        for t in event.get("tags", []):
            if len(t) >= 2 and t[0] == key:
                return t[1]
        return ""

    def has_event(self, event_id):
        """GNOSTR-VERIFY (t_74ae6ce2): cheap PK lookup for the verify-on-
        ingest skip — an event already persisted was admitted by a valid
        verdict (this gate or an earlier trust-boundary check), so the
        worker skips re-verification on relay re-delivery."""
        if not self.conn:
            return False
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute("SELECT 1 FROM events WHERE id = ? LIMIT 1", (event_id,))
            return cursor.fetchone() is not None

    def has_events(self, event_ids):
        """Set of ids present in events (GNOSTR-MAINSTALL). The verify
        worker used to call has_event PER EVENT, one shared-lock acquisition
        each; during a relay write burst that saturated the lock and starved
        main-thread reads for seconds. One chunked IN query per batch takes
        the lock once. Chunks of 500 stay under SQLite's host-parameter
        cap on every runtime."""
        out = set()
        ids = [str(i).lower() for i in (event_ids or [])]
        if not self.conn or not ids:
            return out
        with self.lock:
            cursor = self.conn.cursor()
            for i in range(0, len(ids), 500):
                chunk = ids[i : i + 500]
                marks = ",".join("?" * len(chunk))
                cursor.execute(
                    f"SELECT id FROM events WHERE id IN ({marks})", chunk
                )
                out.update(row[0] for row in cursor.fetchall())
        return out

    def get_event_by_id(self, event_id):
        """Fetch a single event by ID."""
        if not self.conn:
            return None
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute("SELECT * FROM events WHERE id = ?", (event_id,))
            rows = cursor.fetchall()
            events = self._rows_to_events(rows)
            return events[0] if events else None

    def get_events_by_ids(self, event_ids):
        """Batch fetch events by id -> {id: event}.

        VID-FLX1-FREEZE: hydration used one get_event_by_id per widget;
        during the relay write burst every read paid WAL read-side
        contention, and the FLX1 stall watchdog caught the main loop in
        fetchall. One IN-query replaces N lock+statement cycles.
        """
        out = {}
        if not self.conn or not event_ids:
            return out
        ids = list(event_ids)
        with self.lock:
            cursor = self.conn.cursor()
            # SQLite variable limit is 999; stay well under it.
            for i in range(0, len(ids), 400):
                chunk = ids[i : i + 400]
                marks = ",".join("?" * len(chunk))
                cursor.execute(
                    f"SELECT * FROM events WHERE id IN ({marks})", chunk
                )
                for ev in self._rows_to_events(cursor.fetchall()):
                    out[ev["id"]] = ev
        return out

    def get_event_by_a(self, kind, pubkey, d_tag):
        """Fetch the latest addressable event by its 'a'-tag coordinate
        (kind:pubkey:d-tag, NIP-33). Tags are stored as JSON text, so the
        kind+pubkey index narrows candidates, then the d-tag is matched in
        Python. Returns the newest match (addressable events are replaceable)."""
        if not self.conn:
            return None
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT * FROM events WHERE kind = ? AND pubkey = ? ORDER BY created_at DESC",
                (kind, pubkey),
            )
            events = self._rows_to_events(cursor.fetchall())
            for ev in events:
                for t in ev.get("tags", []):
                    if len(t) >= 2 and t[0] == "d" and t[1] == d_tag:
                        return ev
            return None

    def get_feed_for_user(self, pubkey, limit=50):
        if not self.conn:
            return []
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                """
                SELECT * FROM events
                WHERE pubkey = ? AND kind = 1
                ORDER BY created_at DESC LIMIT ?
            """,
                (pubkey, limit),
            )
            return self._rows_to_events(cursor.fetchall())

    def get_feed_following(self, owner_pubkey, limit=50, before=None, after=None):
        """Feed events from authors the owner follows, newest first.

        `before=None, after=None` fetches the first (newest) page. Pass
        `before=(created_at, id)` of the last event from the previous page
        to fetch the next page OLDER: keyset pagination on `(created_at,
        id)` — never OFFSET, which both degrades with depth and double-
        serves rows when new events arrive mid-scroll. The `id` tiebreaker
        keeps pages stable when two events share a created_at. A page
        shorter than `limit` signals end-of-DB.

        Pass `after=(created_at, id)` to fetch the page NEWER than a
        given event (the reverse direction, used for the sliding window's
        re-pull when the user scrolls back up to the top). Mutually
        exclusive with `before`; if both are set, `after` wins.
        """
        if not self.conn:
            return []
        with self.lock:
            cursor = self.conn.cursor()
            if after is not None:
                after_created_at, after_id = after
                cursor.execute(
                    """
                    SELECT e.* FROM events e
                    INNER JOIN following f ON e.pubkey = f.followed_pubkey
                    WHERE f.owner_pubkey = ? AND e.kind = 1
                      AND (e.created_at, e.id) > (?, ?)
                    ORDER BY e.created_at DESC, e.id DESC LIMIT ?
                """,
                    (owner_pubkey, after_created_at, after_id, limit),
                )
            elif before is None:
                cursor.execute(
                    """
                    SELECT e.* FROM events e
                    INNER JOIN following f ON e.pubkey = f.followed_pubkey
                    WHERE f.owner_pubkey = ? AND e.kind = 1
                    ORDER BY e.created_at DESC, e.id DESC LIMIT ?
                """,
                    (owner_pubkey, limit),
                )
            else:
                before_created_at, before_id = before
                cursor.execute(
                    """
                    SELECT e.* FROM events e
                    INNER JOIN following f ON e.pubkey = f.followed_pubkey
                    WHERE f.owner_pubkey = ? AND e.kind = 1
                      AND (e.created_at, e.id) < (?, ?)
                    ORDER BY e.created_at DESC, e.id DESC LIMIT ?
                """,
                    (owner_pubkey, before_created_at, before_id, limit),
                )
            return self._rows_to_events(cursor.fetchall())

    def get_feed_global(
        self, limit=50, before=None, after=None, pubkey=None, hide_machine=None
    ):
        """All kind-1 events newest first (optionally one author's only).

        Delegates to get_feed_kind(1, ...) — same keyset-pagination
        contract as get_feed_following (see its docstring). `pubkey`
        narrows to a single author (the "me" feed); None means every
        author (global feed).

        FEED-FILTER: machine-generated notes (machine_note=1) are hidden
        from the GLOBAL view (pubkey=None) behind the feed-hide-machine
        toggle; `hide_machine=None` reads the toggle, True/False force
        it. The 'me' feed (pubkey set) shows everything - author intent
        there is the user's own.
        """
        machine_sql = "" if pubkey is not None else _machine_note_sql(hide_machine)
        return self.get_feed_kind(
            1, limit=limit, before=before, after=after, pubkey=pubkey,
            machine_sql=machine_sql,
        )

    def has_kind_from_authors(self, kind, pubkeys):
        """Gate evidence probe: does the DB hold at least one event of
        `kind` authored by ANY of `pubkeys`? One indexed query, no cap.

        The sidebar section gates (Articles/Goals) must NOT use a capped
        newest-N global scan: on a busy relay set, stranger-flood events
        fill the newest rows and bury the followed authors' evidence, so
        the gate never opens even though the DB proves it should (observed
        live 2026-12-29: 970 stored 30023s, followed-author hits existed
        but all sat below the newest-100 cut)."""
        if not self.conn or not pubkeys:
            return False
        with self.lock:
            cursor = self.conn.cursor()
            marks = ",".join("?" * len(pubkeys))
            cursor.execute(
                f"SELECT 1 FROM events WHERE kind = ? AND pubkey IN ({marks})"
                " LIMIT 1",
                (kind, *pubkeys),
            )
            return cursor.fetchone() is not None

    def get_feed_kind(
        self, kind, limit=50, before=None, after=None, pubkey=None, machine_sql=""
    ):
        """Events of one kind newest first (NIPW P1 longform: the opt-in
        30023 article section — the main feed's kind-1 subscriptions are
        never broadened, agentic-flood posture).

        Same keyset-pagination contract as get_feed_following:
        (created_at, id) tuple comparison, `before` = older page, `after`
        = newer re-pull, short page = end-of-DB, never OFFSET. No JOIN, so
        idx_events_created carries the ORDER BY; the kind filter runs on
        the fetched rows' window and stays cheap at our row counts.
        """
        if not self.conn:
            return []
        with self.lock:
            cursor = self.conn.cursor()
            author_sql = " AND pubkey = ?" if pubkey is not None else ""
            author_args = (pubkey,) if pubkey is not None else ()
            if after is not None:
                after_created_at, after_id = after
                cursor.execute(
                    f"""
                    SELECT * FROM events
                    WHERE kind = ?{author_sql}{machine_sql}
                      AND (created_at, id) > (?, ?)
                    ORDER BY created_at DESC, id DESC LIMIT ?
                """,
                    (kind,) + author_args + (after_created_at, after_id, limit),
                )
            elif before is None:
                cursor.execute(
                    f"""
                    SELECT * FROM events
                    WHERE kind = ?{author_sql}{machine_sql}
                    ORDER BY created_at DESC, id DESC LIMIT ?
                """,
                    (kind,) + author_args + (limit,),
                )
            else:
                before_created_at, before_id = before
                cursor.execute(
                    f"""
                    SELECT * FROM events
                    WHERE kind = ?{author_sql}{machine_sql}
                      AND (created_at, id) < (?, ?)
                    ORDER BY created_at DESC, id DESC LIMIT ?
                """,
                    (kind,) + author_args + (before_created_at, before_id, limit),
                )
            return self._rows_to_events(cursor.fetchall())

    # --- algofeed-v1: ranked Global feed ---------------------------------
    # Constants (spec §5.1, do not retune): HALF_LIFE_S=43200, CAP_SATS=250
    # (any cap >= 500 breaks the agreed whale property), FOLLOW_WEIGHT=2.0,
    # DECAY_FLOOR_S=604800, LN2=0.6931471805599453 written literally in SQL.

    # First-page keyset bound: a tuple above every real row, so the page
    # query is ONE statement in every case and the planner always takes
    # idx_post_stats_score (row-value range scan, early LIMIT termination).
    _RANK_TOP = (1e18, 9223372036854775807, "~")

    def get_feed_pulse(
        self, limit=50, before=None, after=None, hide_muted=True, hide_machine=None
    ):
        """Community Pulse page (spec §7.1): kind-1 posts ordered by
        post_stats.score DESC, created_at DESC, id DESC with keyset
        pagination on the same triple. `before`/`after` are the tail
        (created_at, id) of the previous page; the tail's score is resolved
        at page time (missing row -> 0; drift between pages accepted, §7.3).
        Returned event dicts carry `_rank_*` fields for the why-label (§11).
        Mute hard-exclusion (§9.1) when hide_muted. FEED-FILTER: machine
        notes excluded per the feed-hide-machine toggle (hide_machine=None)."""
        if not self.conn:
            return []
        with self.lock:
            cursor = self.conn.cursor()
            if before is not None or after is not None:
                cursor_tuple = before if before is not None else after
                if cursor_tuple is None:
                    return []
                created_at, event_id = cursor_tuple
                row = cursor.execute(
                    "SELECT score FROM post_stats WHERE event_id = ?",
                    (event_id,),
                ).fetchone()
                cs = float(row[0]) if row else 0.0
                bound = (cs, created_at, event_id)
                op = "<" if before is not None else ">"
            else:
                bound = self._RANK_TOP
                op = "<"
            mute_sql = _mute_sql(hide_muted)
            machine_sql = _machine_note_sql(hide_machine)
            cursor.execute(
                f"""
                SELECT e.*, ps.score, ps.zap_count, ps.zap_sats,
                       ps.zap_follow_count, ps.reactions, ps.reposts
                FROM post_stats ps JOIN events e ON e.id = ps.event_id
                WHERE e.kind = 1
                  {mute_sql}
                  {machine_sql}
                  AND (ps.score, ps.created_at, ps.event_id) {op} (?, ?, ?)
                ORDER BY ps.score DESC, ps.created_at DESC,
                         ps.event_id DESC
                LIMIT ?
                """,
                bound + (limit,),
            )
            rows = cursor.fetchall()
        # FEED-FILTER: e.* grew a column (machine_note) - resolve the
        # trailing six ps.* columns from the cursor shape instead of a
        # hard-coded offset, so the next events column cannot shift these
        # reads silently again.
        base = len(cursor.description) - 6
        events = self._rows_to_events(rows)
        for ev, row in zip(events, rows):
            ev["_rank_score"] = float(row[base] or 0.0)
            ev["_rank_zap_count"] = int(row[base + 1] or 0)
            ev["_rank_zap_sats"] = int(row[base + 2] or 0)
            ev["_rank_zap_follow_count"] = int(row[base + 3] or 0)
            ev["_rank_reactions"] = int(row[base + 4] or 0)
            ev["_rank_reposts"] = int(row[base + 5] or 0)
        return events

    def get_feed_engagement(
        self, limit=50, before=None, after=None, hide_muted=True, hide_machine=None
    ):
        """Engagement-max page (engfeed-v1): kind-1 posts ordered by the
        stored post_stats.eng_score (log2(1 + 3*replies + 2*reposts +
        reactions + zap_weighted) with the v1 decay constants), keyset on
        the same (score, created_at, event_id) triple as get_feed_pulse -
        the tail's stored row is the cursor, no OFFSET, no re-ranking at
        render time. Mute and machine exclusions are retained: anti-bot
        posture is a precondition for engagement ranking, not optional.
        Returned dicts carry _rank_* fields for the why-label, including
        _rank_replies (the signal this ranking exists for)."""
        if not self.conn:
            return []
        with self.lock:
            cursor = self.conn.cursor()
            if before is not None or after is not None:
                cursor_tuple = before if before is not None else after
                if cursor_tuple is None:
                    return []
                created_at, event_id = cursor_tuple
                row = cursor.execute(
                    "SELECT eng_score FROM post_stats WHERE event_id = ?",
                    (event_id,),
                ).fetchone()
                cs = float(row[0]) if row else 0.0
                bound = (cs, created_at, event_id)
                op = "<" if before is not None else ">"
            else:
                bound = self._RANK_TOP
                op = "<"
            mute_sql = _mute_sql(hide_muted)
            machine_sql = _machine_note_sql(hide_machine)
            cursor.execute(
                f"""
                SELECT e.*, ps.eng_score, ps.reply_count, ps.reactions,
                       ps.reposts, ps.zap_count, ps.zap_sats,
                       ps.zap_follow_count
                FROM post_stats ps JOIN events e ON e.id = ps.event_id
                WHERE e.kind = 1
                  {mute_sql}
                  {machine_sql}
                  AND (ps.eng_score, ps.created_at, ps.event_id) {op} (?, ?, ?)
                ORDER BY ps.eng_score DESC, ps.created_at DESC,
                         ps.event_id DESC
                LIMIT ?
                """,
                bound + (limit,),
            )
            rows = cursor.fetchall()
        # Resolve the trailing ps.* columns from the cursor shape (same
        # lesson as get_feed_pulse: events columns can grow).
        base = len(cursor.description) - 7
        events = self._rows_to_events(rows)
        for ev, row in zip(events, rows):
            ev["_rank_score"] = float(row[base] or 0.0)
            ev["_rank_replies"] = int(row[base + 1] or 0)
            ev["_rank_reactions"] = int(row[base + 2] or 0)
            ev["_rank_reposts"] = int(row[base + 3] or 0)
            ev["_rank_zap_count"] = int(row[base + 4] or 0)
            ev["_rank_zap_sats"] = int(row[base + 5] or 0)
            ev["_rank_zap_follow_count"] = int(row[base + 6] or 0)
        return events

    def get_feed_filtered(
        self, limit=50, before=None, after=None, hide_muted=True, hide_machine=None
    ):
        """Global-filtered page (spec §5.5): chronological like
        get_feed_global minus the spam heuristic - bot-flagged profiles
        (unknown profile is NOT a bot) and authors with zero stored follows
        AND zero received zaps. Same keyset contract as get_feed_kind.
        FEED-FILTER: machine notes excluded per the feed-hide-machine
        toggle (hide_machine=None)."""
        if not self.conn:
            return []
        with self.lock:
            cursor = self.conn.cursor()
            mute_sql = _mute_sql(hide_muted)
            machine_sql = _machine_note_sql(hide_machine)
            keyset_sql = ""
            args: tuple = ()
            if after is not None:
                keyset_sql = "AND (e.created_at, e.id) > (?, ?) "
                args = (after[0], after[1])
            elif before is not None:
                keyset_sql = "AND (e.created_at, e.id) < (?, ?) "
                args = (before[0], before[1])
            cursor.execute(
                f"""
                SELECT e.* FROM events e
                LEFT JOIN profiles p ON p.pubkey = e.pubkey
                WHERE e.kind = 1
                  {mute_sql}
                  {machine_sql}
                  AND COALESCE(p.bot, 0) = 0
                  AND ( EXISTS(SELECT 1 FROM following f
                               WHERE f.owner_pubkey = e.pubkey)
                     OR EXISTS(SELECT 1 FROM zaps z
                               WHERE z.recipient = e.pubkey) )
                  {keyset_sql}
                ORDER BY e.created_at DESC, e.id DESC LIMIT ?
                """,
                args + (limit,),
            )
            return self._rows_to_events(cursor.fetchall())

    def get_feed_liked(
        self, limit=50, before=None, after=None, hide_muted=True, hide_machine=None
    ):
        """Most Liked page (spec §5.3): kind-1 posts ordered by
        post_stats.reactions DESC, created_at DESC, id DESC via
        idx_post_stats_react, keyset on (reactions, created_at, id)
        resolved from the tail's stored row at page time (missing row
        -> 0; drift between pages accepted, §7.3). Reposts are NOT
        counted (documented in §5.3). Returned event dicts carry
        `_rank_reactions` for the why-label (§11). Mute hard-exclusion
        (§9.1) when hide_muted. FEED-FILTER: machine notes excluded per
        the feed-hide-machine toggle (hide_machine=None)."""
        if not self.conn:
            return []
        with self.lock:
            cursor = self.conn.cursor()
            if before is not None or after is not None:
                cursor_tuple = before if before is not None else after
                if cursor_tuple is None:
                    return []
                created_at, event_id = cursor_tuple
                row = cursor.execute(
                    "SELECT reactions FROM post_stats WHERE event_id = ?",
                    (event_id,),
                ).fetchone()
                cr = int(row[0]) if row else 0
                bound = (cr, created_at, event_id)
                op = "<" if before is not None else ">"
            else:
                bound = self._RANK_TOP
                op = "<"
            mute_sql = _mute_sql(hide_muted)
            machine_sql = _machine_note_sql(hide_machine)
            cursor.execute(
                f"""
                SELECT e.*, ps.reactions
                FROM post_stats ps JOIN events e ON e.id = ps.event_id
                WHERE e.kind = 1
                  {mute_sql}
                  {machine_sql}
                  AND (ps.reactions, ps.created_at, ps.event_id) {op} (?, ?, ?)
                ORDER BY ps.reactions DESC, ps.created_at DESC,
                         ps.event_id DESC
                LIMIT ?
                """,
                bound + (limit,),
            )
            rows = cursor.fetchall()
        events = self._rows_to_events(rows)
        for ev, row in zip(events, rows):
            ev["_rank_reactions"] = int(row[-1] or 0)
        return events

    def get_feed_circle(
        self,
        owner_pubkey,
        limit=50,
        before=None,
        after=None,
        hide_muted=True,
        hide_machine=None,
    ):
        """Trusted Circle page (spec §5.4): posts by authors the owner does
        NOT follow but whose followers include at least one of the owner's
        follows (follows-of-follows), ranked by bridge count DESC with the
        recency tie-break — no decay (agreed rule, §17.3). The §5.4 query
        verbatim, extended with e.* for hydration and the
        (bridges, created_at, id) keyset: the tail's bridge count is
        resolved at page time with the same expression (a tail that no
        longer qualifies yields 0 -> empty page; drift accepted, §7.3).
        Returned event dicts carry `_rank_bridges` for the why-label (§11).
        Mute hard-exclusion (§9.1) when hide_muted."""
        if not self.conn or not owner_pubkey:
            return []
        with self.lock:
            cursor = self.conn.cursor()
            mute_sql = _mute_sql(hide_muted)
            machine_sql = _machine_note_sql(hide_machine)
            having_sql = ""
            args: list = [owner_pubkey, owner_pubkey]
            if before is not None or after is not None:
                cursor_tuple = before if before is not None else after
                if cursor_tuple is None:
                    return []
                created_at, event_id = cursor_tuple
                tail = cursor.execute(
                    """
                    SELECT COUNT(DISTINCT mid.owner_pubkey)
                    FROM events e
                    JOIN following mid ON mid.followed_pubkey = e.pubkey
                    WHERE e.id = ?
                      AND mid.owner_pubkey IN (SELECT followed_pubkey
                          FROM following WHERE owner_pubkey = ?)
                      AND e.pubkey NOT IN (SELECT followed_pubkey
                          FROM following WHERE owner_pubkey = ?)
                    """,
                    (event_id, owner_pubkey, owner_pubkey),
                ).fetchone()[0]
                op = "<" if before is not None else ">"
                having_sql = f"HAVING (bridges, e.created_at, e.id) {op} (?, ?, ?) "
                args.extend([int(tail or 0), created_at, event_id])
            args.append(limit)
            cursor.execute(
                f"""
                SELECT e.*, COUNT(DISTINCT mid.owner_pubkey) AS bridges
                FROM events e
                JOIN following mid ON mid.followed_pubkey = e.pubkey
                WHERE e.kind = 1
                  AND mid.owner_pubkey IN (SELECT followed_pubkey
                      FROM following WHERE owner_pubkey = ?)
                  AND e.pubkey NOT IN (SELECT followed_pubkey
                      FROM following WHERE owner_pubkey = ?)
                  {mute_sql}
                  {machine_sql}
                GROUP BY e.id
                {having_sql}
                ORDER BY bridges DESC, e.created_at DESC, e.id DESC
                LIMIT ?
                """,
                args,
            )
            rows = cursor.fetchall()
        events = self._rows_to_events(rows)
        for ev, row in zip(events, rows):
            ev["_rank_bridges"] = int(row[-1] or 0)
        return events

    def count_word_muted_recent(self, limit=200, pubkey=None, owner_pubkey=None):
        """keyword-filter-v1 §8: how many kind-1 rows in the newest `limit`
        rows are currently hidden by a WORD hit (mute_reason ending
        ':word', own or set origin).

        Excludes what reveal cannot show: p/e/t hits (hard-excluded even
        under reveal-word) and machine-note rows (not 'posts'). Scope
        mirrors the three core feed kinds: `pubkey` for the 'me' feed,
        `owner_pubkey` for 'following', neither for 'global'. The chip
        uses this to decide whether there is anything to reveal.
        """
        with self.lock:
            cursor = self.conn.cursor()
            scope = ""
            args: list = []
            if pubkey:
                scope = "AND e.pubkey = ? "
                args.append(pubkey)
            elif owner_pubkey:
                scope = (
                    "AND e.pubkey IN (SELECT followed_pubkey FROM following "
                    "WHERE owner_pubkey = ?) "
                )
                args.append(owner_pubkey)
            args.append(int(limit))
            row = cursor.execute(
                f"""
                SELECT COUNT(*) FROM (
                    SELECT e.mute_flag, e.mute_reason, e.machine_note
                    FROM events e
                    WHERE e.kind = 1 {scope}
                    ORDER BY e.created_at DESC, e.id DESC LIMIT ?
                ) WHERE COALESCE(mute_flag, 0) = 1
                  AND COALESCE(mute_reason, '') LIKE '%:word'
                  AND COALESCE(machine_note, 0) = 0
                """,
                args,
            ).fetchone()
        return int(row[0]) if row else 0

    def rank_backfill_pending(self):
        """§12 first-creation detection: post_stats empty while kind-1
        events exist means the table was just introduced - a one-time
        backfill is owed. Cheap: one COUNT + one EXISTS."""
        if not self.conn:
            return False
        with self.lock:
            try:
                row = self.conn.execute(
                    "SELECT (SELECT COUNT(*) FROM post_stats) = 0 "
                    "AND EXISTS(SELECT 1 FROM events WHERE kind = 1)"
                ).fetchone()
                return bool(row and row[0])
            except Exception as e:
                print(f"⚠️ DB rank_backfill_pending Error: {e}")
                return False

    def rank_backfill(self, chunk=500, owner_pubkey=""):
        """§12 one-time backfill, OFF-THREAD ONLY (AGENTS.md startup rule):
        create the post_stats rows for every stored kind-1 post, aggregate
        received zaps, then count reactions/reposts per target from stored
        kind-6/7 first-e-tags.
        Chunked 500 rows with a 0.05 s sleep between chunks (the
        mute-recheck shape) so feed reads keep the DB lock between chunks.
        The kind-6/7 pass is bounded to the rowids present at entry: events
        ingested mid-pass already got their live §4.1 delta and must not be
        counted twice. Returns rows touched.

        The zap-aggregation UPDATE is not spelled out in §12's illustrative
        SQL but is REQUIRED by its binding rule 'Backfilled aggregates must
        equal live-path aggregates (test V9)': the live path fills
        zap_count/zap_sats/zap_follow_count per receipt and the sweep only
        self-heals zap_weighted, so without this pass V9 parity fails on
        those three columns."""
        if not self.conn:
            return 0
        with self.lock:
            max_rowid = self.conn.execute(
                "SELECT COALESCE(MAX(rowid), 0) FROM events"
            ).fetchone()[0]
            now = int(time.time())
            self.conn.execute(
                "INSERT OR IGNORE INTO post_stats "
                "(event_id, created_at, updated_at) "
                "SELECT id, created_at, ? FROM events WHERE kind = 1",
                (now,),
            )
            self.conn.commit()
            self.conn.execute(
                """
                UPDATE post_stats SET
                  zap_count = COALESCE((SELECT COUNT(*) FROM zaps z
                        WHERE z.target_event = post_stats.event_id), 0),
                  zap_sats = COALESCE((SELECT CAST(ROUND(SUM(z.msat / 1000.0))
                        AS INTEGER) FROM zaps z
                        WHERE z.target_event = post_stats.event_id), 0),
                  zap_follow_count = COALESCE((SELECT COUNT(*) FROM zaps z
                        JOIN following f ON f.followed_pubkey = z.sender
                         AND f.owner_pubkey = :me
                        WHERE z.target_event = post_stats.event_id), 0)
                """,
                {"me": owner_pubkey or ""},
            )
            self.conn.commit()
            try:
                # §9.4 P2: stamp parent_id (first e-tag target) on the
                # historical rows so reply inheritance covers pre-existing
                # replies too (live ingest stamps new ones at §4.1). JSON1
                # is core in the bundled SQLite; a runtime without it just
                # skips this pass.
                self.conn.execute("""
                    UPDATE post_stats SET parent_id = (
                        SELECT json_extract(j.value, '$[1]')
                        FROM events e, json_each(e.tags) j
                        WHERE e.id = post_stats.event_id
                          AND json_extract(j.value, '$[0]') = 'e'
                        ORDER BY j.key LIMIT 1
                    )
                    WHERE parent_id IS NULL
                    """)
                self.conn.commit()
            except Exception as e:
                print(f"⚠️ DB rank_backfill parent_id stamp skipped: {e}")
        touched = 0
        last_id = ""
        while True:
            with self.lock:
                rows = self.conn.execute(
                    "SELECT id, kind, tags, content FROM events "
                    "WHERE kind IN (6, 7) AND rowid <= ? AND id > ? "
                    "ORDER BY id LIMIT ?",
                    (max_rowid, last_id, chunk),
                ).fetchall()
            if not rows:
                break
            deltas = {}
            for _eid, kind, tags_json, content in rows:
                try:
                    tags = json.loads(tags_json or "[]")
                except Exception:
                    continue
                target = None
                for tag in tags:
                    if (
                        isinstance(tag, (list, tuple))
                        and len(tag) >= 2
                        and tag[0] == "e"
                    ):
                        target = tag[1]
                        break
                if not target:
                    continue
                d = deltas.setdefault(target, [0, 0])
                if kind == 6:
                    d[1] += 1
                else:
                    c = (content or "").strip()
                    if c == "+":
                        d[0] += 1
                    elif c == "-":
                        d[0] -= 1
            if deltas:
                with self.lock:
                    self.conn.executemany(
                        "UPDATE post_stats SET reactions = reactions + ?, "
                        "reposts = reposts + ?, updated_at = ? "
                        "WHERE event_id = ?",
                        [
                            (d[0], d[1], now, target)
                            for target, d in deltas.items()
                        ],
                    )
                    self.conn.commit()
            touched += len(rows)
            last_id = rows[-1][0]
            time.sleep(0.05)
        return touched

    def rank_sweep(self, owner_pubkey, now=None):
        """§6.2 decay sweep: pure SQL (SQLite math functions - verified in
        the bundled 3.53.1). (a) self-heals owner-relative zap_weighted
        from the zaps table, (b1) recomputes own_score as a pure function
        of aggregates + clock, then (b2 = §9.4 P2 form,
        rank_apply_reply_inheritance) folds in the reply inheritance.
        (b1)/(b2) are separate statements on purpose: SQLite SET reads the
        PRE-update value within one statement (P1 deviation note), and the
        inheritance subquery must see every row's FINAL own_score - one
        combined statement would make the result depend on row scan order.
        Runs on the client rank_sweep_worker, never the main
        thread. Falls back to a chunked Python pass (§6.2 note) only if
        the runtime lacks SQLITE_ENABLE_MATH_FUNCTIONS."""
        if not self.conn:
            return
        now = int(now or time.time())
        me = owner_pubkey or ""
        fallback = False
        with self.lock:
            try:
                cur = self.conn.cursor()
                cur.execute(
                    """
                    UPDATE post_stats SET zap_weighted = COALESCE((
                      SELECT SUM(MAX(0.0, MIN(z.msat / 1000.0, 250.0)) *
                                 CASE WHEN f.followed_pubkey IS NOT NULL
                                      THEN 2.0 ELSE 1.0 END)
                      FROM zaps z LEFT JOIN following f
                        ON f.followed_pubkey = z.sender
                       AND f.owner_pubkey = :me
                      WHERE z.target_event = post_stats.event_id), 0)
                    """,
                    {"me": me},
                )
                # engfeed-v1: reply_count self-heal from parent_id links -
                # idempotent, same philosophy as zap_weighted above, so no
                # incremental increment is needed at ingest and historical
                # replies (live-stamped or §12-backfilled) count alike.
                # Exclusions: self-replies (reply author == parent author)
                # and machine-stamped replies (anti engagement farming).
                cur.execute(
                    """
                    UPDATE post_stats SET reply_count = COALESCE((
                      SELECT COUNT(*) FROM post_stats c
                        JOIN events ce ON ce.id = c.event_id
                       WHERE c.parent_id = post_stats.event_id
                         AND ce.kind = 1
                         AND COALESCE(ce.machine_note, 0) = 0
                         AND ce.pubkey <> COALESCE(
                             (SELECT e2.pubkey FROM events e2
                              WHERE e2.id = post_stats.event_id), '')), 0)
                    """
                )
                # RANKSWEEP-FIX: a future created_at (relay spam, e.g.
                # +5 years) makes :now - created_at negative; the exp()
                # overflows to Inf and 0.0 * Inf is NaN, which SQLite
                # stores as NULL -> NOT NULL violation that aborts the
                # whole sweep (every row's self-heal froze). Clamp the
                # decay age at 0: a future-dated row scores as if just
                # posted (sane, not 0-by-accident) and decays normally
                # once the clock catches up. COALESCE is the belt.
                cur.execute(
                    """
                    UPDATE post_stats SET
                      own_score = COALESCE(CASE
                          WHEN :now - created_at > 604800 THEN 0.0
                          ELSE log(2.718281828459045, 1.0 + MAX(0.0, zap_weighted))
                               * exp(-0.6931471805599453
                                     * MAX(:now - created_at, 0.0) / 43200.0)
                      END, 0.0),
                      updated_at = :now
                    """,
                    {"now": now},
                )
                # engfeed-v1: engagement-max score - replies weighted
                # highest (conversation is the stickiness signal), then
                # reposts, reactions; zap_weighted reused as-is (already
                # capped + follow-weighted). Same decay constants as v1.
                # RANKSWEEP-FIX: same age clamp + COALESCE belt as the
                # own_score statement above.
                cur.execute(
                    """
                    UPDATE post_stats SET
                      eng_score = COALESCE(CASE
                          WHEN :now - created_at > 604800 THEN 0.0
                          ELSE log(2.718281828459045, 1.0 + MAX(0.0,
                               3.0 * reply_count + 2.0 * reposts
                               + reactions + zap_weighted))
                               * exp(-0.6931471805599453
                                     * MAX(:now - created_at, 0.0) / 43200.0)
                      END, 0.0),
                      updated_at = :now
                    """,
                    {"now": now},
                )
                self.conn.commit()
            except Exception as e:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
                if "no such function" not in str(e).lower():
                    print(f"⚠️ DB rank_sweep Error: {e}")
                    return
                fallback = True
        if fallback:
            # Fallback (spec §6.2): math functions missing - chunked Python
            # pass, same formulas, 500-row chunks, 0.05 s between chunks.
            # Sets zap_weighted + own_score only; the inheritance step below
            # is plain SQL and needs no math functions either way.
            import math

            with self.lock:
                # engfeed-v1: reply_count self-heal needs no math functions
                # but was rolled back with the failed SQL path - run it
                # standalone (idempotent either way).
                try:
                    self.conn.execute(
                        """
                        UPDATE post_stats SET reply_count = COALESCE((
                          SELECT COUNT(*) FROM post_stats c
                            JOIN events ce ON ce.id = c.event_id
                           WHERE c.parent_id = post_stats.event_id
                             AND ce.kind = 1
                             AND COALESCE(ce.machine_note, 0) = 0
                             AND ce.pubkey <> COALESCE(
                                 (SELECT e2.pubkey FROM events e2
                                  WHERE e2.id = post_stats.event_id), '')), 0)
                        """
                    )
                    self.conn.commit()
                except Exception as e:
                    print(f"⚠️ DB rank_sweep fallback reply_count Error: {e}")
            with self.lock:
                targets = self.conn.execute(
                    "SELECT event_id FROM post_stats"
                ).fetchall()
            for i in range(0, len(targets), 500):
                chunk_ids = [r[0] for r in targets[i : i + 500]]
                with self.lock:
                    cur = self.conn.cursor()
                    for eid in chunk_ids:
                        row = cur.execute(
                            "SELECT created_at, reply_count, reposts, "
                            "reactions FROM post_stats WHERE event_id = ?",
                            (eid,),
                        ).fetchone()
                        if row is None:
                            continue
                        weighted = cur.execute(
                            "SELECT COALESCE(SUM(MAX(0.0, MIN(z.msat / 1000.0, 250.0)) * "
                            "CASE WHEN f.followed_pubkey IS NOT NULL "
                            "THEN 2.0 ELSE 1.0 END), 0) "
                            "FROM zaps z LEFT JOIN following f "
                            "ON f.followed_pubkey = z.sender "
                            "AND f.owner_pubkey = ? "
                            "WHERE z.target_event = ?",
                            (me, eid),
                        ).fetchone()[0]
                        age = now - row[0]
                        # RANKSWEEP-FIX: same clamp as the SQL path — a
                        # negative age (future created_at) overflows
                        # math.exp (OverflowError) or Inf-poisons the
                        # product.
                        age = max(age, 0.0)
                        own = (
                            0.0
                            if age > 604800
                            else math.log(1.0 + weighted)
                            * math.exp(-0.6931471805599453 * age / 43200.0)
                        )
                        # engfeed-v1: same formula as the SQL path.
                        eng = (
                            0.0
                            if age > 604800
                            else math.log(
                                1.0
                                + max(
                                    0.0,
                                    3.0 * row[1] + 2.0 * row[2]
                                    + row[3] + weighted,
                                )
                            )
                            * math.exp(-0.6931471805599453 * age / 43200.0)
                        )
                        cur.execute(
                            "UPDATE post_stats SET own_score = ?, "
                            "zap_weighted = ?, eng_score = ?, updated_at = ? "
                            "WHERE event_id = ?",
                            (own, weighted, eng, now, eid),
                        )
                    self.conn.commit()
                time.sleep(0.05)
        self.rank_apply_reply_inheritance(now)

    def rank_apply_reply_inheritance(self, now=None):
        """§9.4 (P2): sweep step (b) P2 form - score = own_score +
        REPLY_ALPHA (0.25) * parent's own_score, depth 1 only (the parent's
        OWN score, never the parent's score, so a grandchild inherits from
        the parent's own_score and the chain is cycle-free by construction,
        no recursion). parent_id was stamped at ingest (§4.1) or by the §12
        backfill; a missing parent row contributes 0. Needs no math
        functions, so the SQL path and the Python fallback path share it.
        Split from the own_score recompute because SQLite SET reads the
        pre-update value within one statement - as separate statements the
        result is independent of row scan order (P1 deviation note family).
        """
        if not self.conn:
            return
        now = int(now or time.time())
        with self.lock:
            try:
                self.conn.execute(
                    """
                    UPDATE post_stats SET
                      score = own_score + 0.25 * COALESCE((
                          SELECT pp.own_score FROM post_stats pp
                          WHERE pp.event_id = post_stats.parent_id), 0.0),
                      updated_at = ?
                    """,
                    (now,),
                )
                self.conn.commit()
            except Exception as e:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
                print(f"⚠️ DB rank_apply_reply_inheritance Error: {e}")

    def get_article_comments(self, article_id, address=None, limit=100):
        """Persisted kind-1111 comments bound to one article, newest
        first. Same two-step filter as get_replies (house rule): the JSON
        tags LIKE narrows candidates BEFORE LIMIT so old comments aren't
        silently dropped by a newest-N cut, then longform.comment_matches
        does the precise (uppercase root + lowercase parent) match.
        Returns full event dicts."""
        if not self.conn:
            return []
        from gnostr import longform as _longform
        needles = [n for n in (article_id, address) if n]
        if not needles:
            return []
        with self.lock:
            cursor = self.conn.cursor()
            clause = " OR ".join(["tags LIKE ?"] * len(needles))
            args = tuple(f'%"{n}"%' for n in needles)
            cursor.execute(
                f"""
                SELECT * FROM events
                WHERE kind = 1111 AND ({clause})
                ORDER BY created_at DESC, id DESC LIMIT ?
            """,
                args + (limit,),
            )
            events = self._rows_to_events(cursor.fetchall())
        return [
            ev
            for ev in events
            if _longform.comment_matches(ev, article_id, address)
        ]

    def get_self_drafts(self, pubkey, limit=100):
        """Own kind-31234 draft wraps newest first (NIP-37 read side).
        Returns full event dicts; parsing/decryption is longform's job."""
        if not self.conn or not pubkey:
            return []
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                """
                SELECT * FROM events
                WHERE kind = 31234 AND pubkey = ?
                ORDER BY created_at DESC, id DESC LIMIT ?
            """,
                (pubkey, limit),
            )
            return self._rows_to_events(cursor.fetchall())

    def save_contacts(self, owner_pubkey, followed_pubkeys):
        if not self.conn:
            return
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute(
                    "DELETE FROM following WHERE owner_pubkey = ?", (owner_pubkey,)
                )
                data = [(owner_pubkey, pk) for pk in followed_pubkeys]
                cursor.executemany(
                    "INSERT OR IGNORE INTO following (owner_pubkey, followed_pubkey) VALUES (?, ?)",
                    data,
                )
                self.conn.commit()
            except Exception as e:
                print(f"⚠️ DB Contact Save Error: {e}")

    def get_following_list(self, owner_pubkey):
        if not self.conn:
            return []
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT followed_pubkey FROM following WHERE owner_pubkey = ?",
                (owner_pubkey,),
            )
            return [row[0] for row in cursor.fetchall()]

    def count_own_posts(self, pubkey):
        """Reveal-moment counter (spec nipw-welcome-wizard-v1 §3.2 H4):
        kind-1 events authored by pubkey in the local store. Client-side
        only — no network."""
        if not self.conn:
            return 0
        with self.lock:
            cur = self.conn.execute(
                "SELECT COUNT(*) FROM events WHERE pubkey = ? AND kind = 1",
                (pubkey,),
            )
            return int(cur.fetchone()[0])

    def count_replies_to_mine(self, pubkey, max_posts=500):
        """Reveal-moment counter (spec §3.2 H4, orchestrator Q3): count of
        distinct kind-1 events by others whose tags contain ["e", <one of my
        event ids>] — root-tolerant by design (a generous count is accepted
        for a once-only non-modal card). LIKE pre-filters candidates, the
        e-tag pair is verified in Python against the stored tags JSON."""
        if not self.conn:
            return 0
        with self.lock:
            my_ids = [
                r[0]
                for r in self.conn.execute(
                    "SELECT id FROM events WHERE pubkey = ? AND kind = 1 "
                    "ORDER BY created_at DESC LIMIT ?",
                    (pubkey, max_posts),
                )
            ]
            if not my_ids:
                return 0
            hits = set()
            for eid in my_ids:
                rows = self.conn.execute(
                    "SELECT id, tags FROM events "
                    "WHERE kind = 1 AND pubkey != ? AND tags LIKE ?",
                    (pubkey, f'%"{eid}"%'),
                )
                for rid, tags in rows:
                    try:
                        tags = json.loads(tags or "[]")
                    except Exception:
                        continue
                    if any(
                        len(t) >= 2 and t[0] == "e" and t[1] == eid
                        for t in tags
                        if isinstance(t, list)
                    ):
                        hits.add(rid)
            return len(hits)

    def set_following(self, owner_pubkey, pubkey, following):
        """Add or remove a single followed pubkey for an owner (targeted toggle)."""
        if not self.conn:
            return
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if following:
                    cursor.execute(
                        "INSERT OR IGNORE INTO following (owner_pubkey, followed_pubkey) VALUES (?, ?)",
                        (owner_pubkey, pubkey),
                    )
                else:
                    cursor.execute(
                        "DELETE FROM following WHERE owner_pubkey = ? AND followed_pubkey = ?",
                        (owner_pubkey, pubkey),
                    )
                self.conn.commit()
            except Exception as e:
                print(f"⚠️ DB Following Error: {e}")

    def get_replies(self, parent_event_id, limit=50):
        """Fetch replies to a specific event: kind-1 replies AND kind-1111
        NIP-22 comments (audit item 4 — comments on a regular post are replies
        and render alongside kind-1 in the thread view), both with an 'e' tag
        referencing parent."""
        if not self.conn:
            return []
        with self.lock:
            cursor = self.conn.cursor()
            # Filter by the parent BEFORE applying LIMIT — the old code applied
            # LIMIT to the newest 50 events globally then filtered, so old
            # replies to a thread were silently dropped (thread looked incomplete).
            # tags is stored as JSON text; the parent event id appears verbatim
            # as a JSON string value, so a LIKE match narrows candidates first.
            cursor.execute(
                "SELECT * FROM events "
                "WHERE kind IN (1, 1111) AND tags LIKE ? "
                "ORDER BY created_at DESC LIMIT ?",
                (f"%{parent_event_id}%", limit),
            )
            rows = cursor.fetchall()
            events = self._rows_to_events(rows)
            # Filter precisely for an 'e' tag referencing parent_event_id.
            replies = []
            for ev in events:
                tags = ev.get("tags", [])
                for t in tags:
                    if len(t) >= 2 and t[0] == "e" and t[1] == parent_event_id:
                        replies.append(ev)
                        break
            return replies

    def _rows_to_events(self, rows):
        events = []
        for row in rows:
            try:
                ev = {
                    "id": row[0],
                    "pubkey": row[1],
                    "created_at": row[2],
                    "kind": row[3],
                    "content": row[4],
                    "tags": json.loads(row[5]),
                    "sig": row[6],
                }
                # GNOSTR-FLX3 A: the precomputed mute verdict rides along
                # when present (SELECT * rows carry the trio at positions
                # 7-9). NULL columns stay absent so legacy rows look
                # exactly like old rows to the feed filter's fast path.
                if len(row) > 7 and row[7] is not None:
                    ev["mute_flag"] = row[7]
                    ev["mute_reason"] = row[8]
                    ev["mute_ver"] = row[9]
                # FEED-FILTER: the machine-note flag (position 10, after
                # the mute trio) rides along so the LIVE prepend gate
                # (FeedSource.accepts) sees the same verdict the page
                # queries applied. NULL (pre-migration rows) stays absent:
                # legacy rows read human, matching COALESCE(machine_note,0)=0.
                if len(row) > 10 and row[10] is not None:
                    ev["machine_note"] = row[10]
                events.append(ev)
            except Exception:
                pass
        return events

    def user_reaction(self, target_event_id, pubkey):
        """Return the content ('+'/'-') of `pubkey`'s most recent kind-7
        reaction on `target_event_id`, or None if they haven't reacted. Powers
        the like-toggle: knowing the current user's reaction lets the button
        render filled vs. empty and publish '+' vs '-' to undo."""
        if not self.conn:
            return None
        with self.lock:
            cursor = self.conn.cursor()
            # Narrow with a LIKE on the JSON tag text, then confirm precisely.
            cursor.execute(
                "SELECT content FROM events "
                "WHERE kind = 7 AND pubkey = ? AND tags LIKE ? "
                "ORDER BY created_at DESC LIMIT 1",
                (pubkey, f"%{target_event_id}%"),
            )
            row = cursor.fetchone()
            return row[0] if row else None

    # -- trust-shield-v1 (NIP-85 ranks) ------------------------------------

    def upsert_trust_rank(self, provider, subject, rank, rank_updated):
        """Store/replace one provider rank for one subject (spec §5.2)."""
        if not self.conn:
            return False
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "INSERT INTO trust_ranks "
                "(provider, subject, rank, rank_updated, fetched_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(provider, subject) DO UPDATE SET "
                "rank = excluded.rank, rank_updated = excluded.rank_updated, "
                "fetched_at = excluded.fetched_at",
                (provider, subject, int(rank), int(rank_updated), int(time.time())),
            )
            self.conn.commit()
            return True

    def get_trust_rank(self, provider, subject):
        """The stored rank row for (provider, subject) as a dict, or None.
        Freshness/staleness is the caller's decision (trust_shield.is_stale)."""
        if not self.conn:
            return None
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT rank, rank_updated, fetched_at FROM trust_ranks "
                "WHERE provider = ? AND subject = ?",
                (provider, subject),
            )
            row = cursor.fetchone()
            if not row:
                return None
            return {"rank": row[0], "rank_updated": row[1], "fetched_at": row[2]}

    def trust_rank_count(self, provider):
        """Number of cached ranks for a provider (settings status line)."""
        if not self.conn:
            return 0
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT COUNT(*) FROM trust_ranks WHERE provider = ?", (provider,)
            )
            return cursor.fetchone()[0]

    def trust_last_fetch(self, provider):
        """Latest fetched_at across a provider's rows (epoch seconds) or None."""
        if not self.conn or not provider:
            return None
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT MAX(fetched_at) FROM trust_ranks WHERE provider = ?",
                (provider,),
            )
            row = cursor.fetchone()
            return row[0] if row and row[0] is not None else None

    def purge_other_trust_ranks(self, provider):
        """Provider switch: drop every other provider's rows (spec §5.2 —
        the read set stays bounded to the active provider)."""
        if not self.conn or not provider:
            return
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute("DELETE FROM trust_ranks WHERE provider != ?", (provider,))
            self.conn.commit()

    # --------------------------------------------------------- list-guard state
    # Names pinned by spec nipw1126-p1-list-guard-v1 §database_seam_additions —
    # do not rename. All three ride the client_state key-value table.
    #
    # ACCOUNT SCOPING (spec nipw-accounts-v1 §2): every kv key is account
    # state (follow-list shards, mutes, subscribed sets). Bound accounts read
    # and write under an "acct:<pubkey>:" prefix; unbound access uses the raw
    # legacy key, and the first bind migrates all legacy keys into its bucket
    # (one-time — once any acct: key exists the legacy bucket is inert).

    def bind_account(self, pubkey):
        """Bind the persistence layer to the signed-in account ("" = logout).
        First bind after upgrade: moves legacy kv keys and stamps legacy
        outbox rows so pre-upgrade state follows the first account, not the
        next one that logs in."""
        pubkey = (pubkey or "").strip().lower()
        if pubkey == self._acct:
            return
        self._acct = pubkey
        if not self.conn or not pubkey:
            return
        with self.lock:
            try:
                has_acct = self.conn.execute(
                    "SELECT 1 FROM client_state WHERE key LIKE 'acct:%' LIMIT 1"
                ).fetchone()
                if not has_acct:
                    legacy = self.conn.execute(
                        "SELECT key, value FROM client_state "
                        "WHERE key NOT LIKE 'acct:%'"
                    ).fetchall()
                    for k, v in legacy:
                        self.conn.execute(
                            "INSERT OR REPLACE INTO client_state (key, value) "
                            "VALUES (?, ?)",
                            (f"acct:{pubkey}:{k}", v),
                        )
                        self.conn.execute(
                            "DELETE FROM client_state WHERE key = ?", (k,)
                        )
                self.conn.execute(
                    "UPDATE outbox SET pubkey = ? "
                    "WHERE pubkey = '' OR pubkey IS NULL",
                    (pubkey,),
                )
                self.conn.commit()
            except sqlite3.Error:
                traceback.print_exc()

    def purge_account(self, pubkey):
        """Delete every account-scoped row for pubkey (kv bucket, outbox,
        following). Shared public caches (events/profiles/zaps) stay — they
        are not account data. Returns the number of rows removed."""
        pubkey = (pubkey or "").strip().lower()
        if not self.conn or not pubkey:
            return 0
        removed = 0
        with self.lock:
            try:
                removed += self.conn.execute(
                    "DELETE FROM outbox WHERE pubkey = ?", (pubkey,)
                ).rowcount
                removed += self.conn.execute(
                    "DELETE FROM following WHERE owner_pubkey = ?", (pubkey,)
                ).rowcount
                removed += self.conn.execute(
                    "DELETE FROM client_state WHERE key LIKE ?",
                    (f"acct:{pubkey}:%",),
                ).rowcount
                self.conn.commit()
            except sqlite3.Error:
                traceback.print_exc()
        return removed

    def _kv_key(self, key):
        return f"acct:{self._acct}:{key}" if self._acct else key

    def _kv_get(self, key, default=None):
        if not self.conn:
            return default
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT value FROM client_state WHERE key = ?", (self._kv_key(key),)
            )
            row = cursor.fetchone()
            return row[0] if row else default

    def _kv_set(self, key, value):
        if not self.conn:
            return
        with self.lock:
            try:
                self.conn.execute(
                    "INSERT OR REPLACE INTO client_state (key, value) VALUES (?, ?)",
                    (self._kv_key(key), value),
                )
                self.conn.commit()
            except Exception as e:
                print(f"⚠️ DB client_state Error: {e}")

    def get_list_shard_d_tags(self):
        """Last published gnostr-follows-* d tags (tombstone diff input, TV6)."""
        try:
            raw = json.loads(self._kv_get("list_shard_d_tags", "[]"))
        except Exception:
            return []
        return list(raw) if isinstance(raw, list) else []

    def set_list_shard_d_tags(self, d_tags):
        self._kv_set("list_shard_d_tags", json.dumps(list(d_tags or ())))

    def get_last_list_ts(self):
        """Monotonic lists clock shared by kinds 3 / 10000 / 10021 / 30000."""
        try:
            return int(self._kv_get("last_list_ts", "0") or 0)
        except (TypeError, ValueError):
            return 0

    def set_last_list_ts(self, ts):
        try:
            self._kv_set("last_list_ts", str(int(ts)))
        except (TypeError, ValueError):
            pass

    def get_relay_list_ts(self):
        """Monotonic publish clock floor for kinds 10002 / 10050
        (relay-config-ordering-truth-v1 §4 publish-clock). Same per-account
        kv seam as last_list_ts — the acct: prefix keeps account B from
        inheriting account A's floor."""
        try:
            return int(self._kv_get("relay_list_ts", "0") or 0)
        except (TypeError, ValueError):
            return 0

    def set_relay_list_ts(self, ts):
        try:
            self._kv_set("relay_list_ts", str(int(ts)))
        except (TypeError, ValueError):
            pass

    def get_mute_state(self):
        """MuteState: dict of sets {'p','word','t','e'} (nip51 semantics;
        stored as sorted JSON lists)."""
        try:
            raw = json.loads(self._kv_get("mute_state", "{}"))
        except Exception:
            raw = {}
        return {k: set(raw.get(k) or ()) for k in ("p", "word", "t", "e")}

    def set_mute_state(self, mutes):
        mutes = mutes or {}
        self._kv_set(
            "mute_state",
            json.dumps({k: sorted(mutes.get(k, ())) for k in ("p", "word", "t", "e")}),
        )
        # mute-ux-v1 §2.3: prune the local mute_meta to the current p set on
        # EVERY state write — no orphans. Covers single unmute, unmute-all,
        # and cross-device replaces (entries the new list no longer contains
        # lose their local date/source stamp).
        meta = self.get_mute_meta()
        if meta:
            p_set = set(mutes.get("p", ()))
            pruned = {k: v for k, v in meta.items() if k in p_set}
            if len(pruned) != len(meta):
                self._kv_set("mute_meta", json.dumps(pruned))

    def get_mute_meta(self):
        """Local-only per-entry mute metadata (mute-ux-v1 §2.3):
        {pubkey: {"added_at": int, "source": str}}. NIP-51 kind-10000 has no
        per-tag metadata, so this kv is NEVER published — entries that
        arrived via sync from another device simply have no meta and render
        'date unknown' in the manager."""
        try:
            raw = json.loads(self._kv_get("mute_meta", "{}"))
        except Exception:
            raw = {}
        return raw if isinstance(raw, dict) else {}

    def set_mute_meta_entry(self, pubkey, source="profile", added_at=None):
        """Stamp one mute entry's local metadata (mute-ux-v1 §2.3)."""
        meta = self.get_mute_meta()
        meta[pubkey] = {
            "added_at": int(added_at if added_at is not None else time.time()),
            "source": str(source),
        }
        self._kv_set("mute_meta", json.dumps(meta))

    # ------------------------------------------- GNOSTR-FLX3 mute verdicts
    def get_mute_version(self):
        """Account-scoped mute-set version counter (FLX3 A). Every mute-set
        change bumps it; rows stamped at an older version are re-evaluated
        lazily off-thread. 0 = never changed since install."""
        try:
            return int(self._kv_get("mute_ver", "0") or 0)
        except Exception:
            return 0

    def bump_mute_version(self):
        """Advance the mute-set version (called on every point where the old
        code rebound the feed). Returns the new version."""
        v = self.get_mute_version() + 1
        self._kv_set("mute_ver", str(v))
        return v

    def mute_recheck_candidates(self, ver, limit=200):
        """kind-1 rows whose stored verdict predates `ver` or was never
        computed, newest first (the feed window is the newest rows, so the
        first chunk refreshes what the user is actually looking at)."""
        if not self.conn:
            return []
        with self.lock:
            try:
                rows = self.conn.execute(
                    "SELECT * FROM events WHERE kind = 1 "
                    "AND (mute_ver IS NULL OR mute_ver < ?) "
                    "ORDER BY created_at DESC LIMIT ?",
                    (ver, limit),
                ).fetchall()
            except Exception:
                return []
        return self._rows_to_events(rows)

    def set_mute_verdicts(self, updates):
        """updates: {event_id: (flag, reason, ver)} — one executemany, one
        commit (same batching discipline as save_events)."""
        if not self.conn or not updates:
            return
        rows = [(f, r, v, eid) for eid, (f, r, v) in updates.items()]
        with self.lock:
            try:
                self.conn.executemany(
                    "UPDATE events SET mute_flag = ?, mute_reason = ?, mute_ver = ? "
                    "WHERE id = ?",
                    rows,
                )
                self.conn.commit()
            except Exception as e:
                print(f"⚠️ DB mute verdict update failed: {e}")

    # ------------------------------------------------- community-shield state
    # NIPW Community Shield (NIP-51 10026 -> 30029 overlay). Local state only:
    # the subscription list order, per-set enable toggles, and the resolved
    # set records (provenance + mute state) ride the same client_state table.
    # Nothing here rewrites `mute_state` — a subscribed set can never mutate
    # the user's own kind-10000 payload.

    def get_subscribed_mute_sets(self):
        """Subscription order: list of '30029:<author>:<d>' coordinates the
        user has subscribed to (own kind-10026 'a' tags, plus local adds)."""
        try:
            raw = json.loads(self._kv_get("subscribed_mute_sets", "[]"))
        except Exception:
            return []
        return list(raw) if isinstance(raw, list) else []

    def set_subscribed_mute_sets(self, coords):
        self._kv_set("subscribed_mute_sets", json.dumps(list(coords or ())))

    def get_subscribed_sets_ts(self):
        """Our clock for OUR own kind-10026 list (separate from the 10000
        list clock): the newest accepted 10026 created_at. Replaceable-list
        floor — a lagging relay's stale copy never overwrites a fresher one."""
        try:
            return int(self._kv_get("subscribed_sets_ts", "0") or 0)
        except Exception:
            return 0

    def set_subscribed_sets_ts(self, ts):
        try:
            self._kv_set("subscribed_sets_ts", str(int(ts)))
        except Exception:
            pass

    def get_mute_sets(self):
        """Resolved kind-30029 set records keyed by coordinate (nip51
        parse_shareable_mute_set shape; the mute state's sets are stored as
        sorted lists)."""
        try:
            raw = json.loads(self._kv_get("mute_sets", "{}"))
        except Exception:
            return {}
        return raw if isinstance(raw, dict) else {}

    def set_mute_set(self, record):
        if not record or not record.get("coord"):
            return
        sets = self.get_mute_sets()
        # Replaceable-event upsert (same rule as nip51.merge_mute_set_record):
        # highest created_at wins; a lagging relay's stale copy of a set never
        # overwrites a fresher record.
        old = sets.get(record["coord"])
        if old is not None and int(record.get("created_at") or 0) < int(
            old.get("created_at") or 0
        ):
            return
        stored = dict(record)
        stored["state"] = {
            k: sorted((record.get("state") or {}).get(k, ()))
            for k in ("p", "word", "t", "e")
        }
        sets[record["coord"]] = stored
        self._kv_set("mute_sets", json.dumps(sets))

    def get_disabled_mute_sets(self):
        """Coordinates the user switched OFF locally (default = enabled)."""
        try:
            raw = json.loads(self._kv_get("mute_sets_disabled", "[]"))
        except Exception:
            return []
        return list(raw) if isinstance(raw, list) else []

    def set_mute_set_enabled(self, coord, enabled):
        disabled = {c for c in self.get_disabled_mute_sets() if c != coord}
        if not enabled:
            disabled.add(coord)
        self._kv_set("mute_sets_disabled", json.dumps(sorted(disabled)))

    # --- Mute Carrier Bridge (NIPW-2026-12-07 proposal P3) ------------------
    # Friend kind-10000 lists keyed by list_id 'friend:<pubkey>' (nip51
    # parse_friend_mute_list shape). Same replaceable-upsert rule as
    # set_mute_set: newest created_at wins, a lagging relay's stale copy
    # never overwrites a fresher list.

    def get_friend_mute_lists(self):
        try:
            raw = json.loads(self._kv_get("friend_mute_lists", "{}"))
        except Exception:
            return {}
        return raw if isinstance(raw, dict) else {}

    def set_friend_mute_list(self, record):
        if not record or not record.get("list_id"):
            return
        lists = self.get_friend_mute_lists()
        old = lists.get(record["list_id"])
        if old is not None and int(record.get("created_at") or 0) < int(
            old.get("created_at") or 0
        ):
            return
        stored = dict(record)
        stored["state"] = {
            k: sorted((record.get("state") or {}).get(k, ()))
            for k in ("p", "word", "t", "e")
        }
        lists[record["list_id"]] = stored
        self._kv_set("friend_mute_lists", json.dumps(lists))
    # --- NIPW-UA 3.7 device queue (spec legible-failures-v1 §3) ---
    # The persistence half of "Post saved to this device". Everything here is
    # plain storage: the retry policy (attempt cap, age cap) lives in
    # client.flush_device_queue(), because the client owns relay behaviour.

    def save_outbox(self, event, label="", error=""):
        """Queue a SIGNED event no sync server accepted. Idempotent: re-saving
        the same event id refreshes the error and keeps the attempt count, so
        a flapping relay cannot inflate attempts or duplicate a post."""
        if not self.conn or not event or not event.get("id"):
            return False
        try:
            payload = json.dumps(event)
        except (TypeError, ValueError):
            return False
        with self.lock:
            try:
                self.conn.execute(
                    """
                    INSERT INTO outbox (id, label, event, queued_at, attempts, last_error, pubkey)
                    VALUES (?, ?, ?, ?, 0, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        label = excluded.label,
                        event = excluded.event,
                        last_error = excluded.last_error
                    """,
                    (
                        event["id"],
                        label or "",
                        payload,
                        int(time.time()),
                        error or "",
                        self._acct,
                    ),
                )
                self.conn.commit()
            except sqlite3.Error:
                print(f"❌ outbox save failed: {event['id'][:8]}")
                return False
        return True

    def list_outbox(self, limit=50):
        """Queued events for the BOUND account, oldest-first, as dicts
        {id,label,event(json str),queued_at,attempts,last_error}. Unbound
        reads only the legacy ("" ) bucket — a queued post is never flushed
        under an account that did not queue it (spec nipw-accounts-v1 §2)."""
        if not self.conn:
            return []
        with self.lock:
            try:
                cursor = self.conn.execute(
                    "SELECT id, label, event, queued_at, attempts, last_error "
                    "FROM outbox WHERE pubkey = ? "
                    "ORDER BY queued_at ASC, id ASC LIMIT ?",
                    (self._acct, int(limit)),
                )
                rows = cursor.fetchall()
            except sqlite3.Error:
                return []
        return [
            {
                "id": r[0],
                "label": r[1] or "",
                "event": r[2],
                "queued_at": r[3] or 0,
                "attempts": r[4] or 0,
                "last_error": r[5] or "",
            }
            for r in rows
        ]

    def outbox_count(self):
        if not self.conn:
            return 0
        with self.lock:
            try:
                return int(
                    self.conn.execute(
                        "SELECT COUNT(*) FROM outbox WHERE pubkey = ?",
                        (self._acct,),
                    ).fetchone()[0]
                )
            except sqlite3.Error:
                return 0

    def bump_outbox_attempt(self, event_id, error=""):
        """Record one send attempt; returns the new attempt count (0 when the
        row is gone — the caller then stops tracking it)."""
        if not self.conn or not event_id:
            return 0
        with self.lock:
            try:
                self.conn.execute(
                    "UPDATE outbox SET attempts = attempts + 1, last_error = ? "
                    "WHERE id = ?",
                    (error or "", event_id),
                )
                self.conn.commit()
                row = self.conn.execute(
                    "SELECT attempts FROM outbox WHERE id = ?", (event_id,)
                ).fetchone()
            except sqlite3.Error:
                return 0
        return int(row[0]) if row else 0

    def reset_outbox_attempts(self):
        """Zero every attempt counter: a manual 'Retry now' opens a NEW round
        (the auto giveup cap must not count against rounds the user asked
        for). Returns the number of rows reset."""
        if not self.conn:
            return 0
        with self.lock:
            try:
                cursor = self.conn.execute(
                    "UPDATE outbox SET attempts = 0 WHERE pubkey = ?",
                    (self._acct,),
                )
                self.conn.commit()
            except sqlite3.Error:
                return 0
        return cursor.rowcount or 0

    def delete_outbox(self, event_id):
        """Drop a queued event (confirmed posted, or aged/given up on)."""
        if not self.conn or not event_id:
            return
        with self.lock:
            try:
                self.conn.execute("DELETE FROM outbox WHERE id = ?", (event_id,))
                self.conn.commit()
            except sqlite3.Error:
                pass
