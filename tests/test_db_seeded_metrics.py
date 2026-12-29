"""DB-SEEDED-METRICS (audit t_f330cafe Q3): durable feed-card counts.

Feed metrics used to be session memory only (client.metrics dict + labels
starting at 0), so a boot-loaded post with 50 historical likes showed 0 and
counts vanished on restart. The fix computes per-post tallies from stored
kind-6/7/1 events (Database.engagement_tallies_for_events), seeds the
widget at creation (zap-chip lazy-seed pattern), and backfills kinds [6,7]
for the feed window from the relays.

Tier-1 here: the REAL Database against a temp SQLite file (GLib dirs
mocked) exercises the tally SQL, plus the pure merge helper imported from
gnostr.client, plus source pins for the wiring (widget seed block, client
seed/backfill methods, unlike fix, feed_view trigger). Tier-2
(test_db_seeded_metrics_gtk_real.py) builds a REAL PostWidget over a DB
with stored engagement and asserts the labels before any thread open.
"""

import re
from pathlib import Path

from gi.repository import GLib  # noqa: E402 - resolves to the mock in conftest

from gnostr.client import merge_engagement_base
from gnostr.database import Database

SRC = Path(__file__).resolve().parent.parent / "src" / "gnostr"

POST = "p" * 64
OTHER = "q" * 64


def _patch_glib_dirs(monkeypatch, tmp_path):
    # Database resolves GLib.get_user_data_dir at construction.
    monkeypatch.setattr(
        GLib, "get_user_data_dir", lambda: str(tmp_path / "data"), raising=False
    )


def _ev(eid, pubkey, kind, tags, content="", created_at=1763000000):
    return {
        "id": eid,
        "pubkey": pubkey,
        "created_at": created_at,
        "kind": kind,
        "content": content,
        "tags": tags,
        "sig": "s",
    }


def _mkdb(tmp_path, monkeypatch, events):
    _patch_glib_dirs(monkeypatch, tmp_path)
    db = Database()
    db.save_event(_ev(POST, "a" * 64, 1, []))
    db.save_event(_ev(OTHER, "b" * 64, 1, []))
    for i, e in enumerate(events):
        db.save_event(e)
    return db


# -- Database.engagement_tallies_for_events ---------------------------------


def test_tallies_count_likes_reposts_replies(tmp_path, monkeypatch):
    events = [
        _ev("1" * 64, "c" * 64, 7, [["e", POST], ["p", "a" * 64]], "+"),
        _ev("2" * 64, "d" * 64, 7, [["e", POST], ["p", "a" * 64]], "+"),
        _ev("3" * 64, "e" * 64, 6, [["e", POST], ["p", "a" * 64]]),
        _ev("4" * 64, "f" * 64, 1, [["e", POST], ["p", "a" * 64]], "reply"),
        _ev("5" * 64, "9" * 64, 1, [["e", POST], ["p", "a" * 64]], "reply 2"),
    ]
    db = _mkdb(tmp_path, monkeypatch, events)
    t = db.engagement_tallies_for_events([POST])
    assert t[POST] == {"likes": 2, "reposts": 1, "replies": 2}


def test_unlike_nets_to_zero_per_author(tmp_path, monkeypatch):
    # Author c likes then unlikes (nets 0); author d unlikes then likes
    # (counts); author e reacts ❤ (emoji bucket, NOT a like — audit item
    # 3 supersedes the interim 'emoji counts as likes' parity).
    events = [
        _ev("1" * 64, "c" * 64, 7, [["e", POST]], "+", created_at=100),
        _ev("2" * 64, "c" * 64, 7, [["e", POST]], "-", created_at=200),
        _ev("3" * 64, "d" * 64, 7, [["e", POST]], "-", created_at=100),
        _ev("4" * 64, "d" * 64, 7, [["e", POST]], "+", created_at=200),
        _ev("5" * 64, "e" * 64, 7, [["e", POST]], "❤", created_at=150),
    ]
    db = _mkdb(tmp_path, monkeypatch, events)
    t = db.engagement_tallies_for_events([POST])
    assert t[POST]["likes"] == 1
    assert t[POST]["reactions"] == {"❤": 1}


def test_only_first_etag_is_the_target(tmp_path, monkeypatch):
    # NIP-01 root-first convention (same as client.get_ref_id): the FIRST
    # e-tag is the tally target, not a later branch/mention tag.
    events = [
        _ev("1" * 64, "c" * 64, 7, [["e", OTHER], ["e", POST]], "+"),
    ]
    db = _mkdb(tmp_path, monkeypatch, events)
    t = db.engagement_tallies_for_events([POST, OTHER])
    assert POST not in t
    assert t[OTHER]["likes"] == 1


def test_absent_when_no_stored_engagement(tmp_path, monkeypatch):
    db = _mkdb(tmp_path, monkeypatch, [])
    assert db.engagement_tallies_for_events([POST]) == {}
    assert db.engagement_tallies_for_events([]) == {}


def test_batch_seeds_many_ids_in_one_call(tmp_path, monkeypatch):
    events = [
        _ev("1" * 64, "c" * 64, 7, [["e", POST]], "+"),
        _ev("2" * 64, "d" * 64, 6, [["e", OTHER]], ""),
    ]
    db = _mkdb(tmp_path, monkeypatch, events)
    t = db.engagement_tallies_for_events([POST, OTHER, "x" * 64])
    assert t[POST]["likes"] == 1
    assert t[OTHER]["reposts"] == 1
    assert "x" * 64 not in t


# -- merge_engagement_base (client module-level helper) ----------------------


def test_merge_creates_entry_when_absent():
    metrics = {}
    merge_engagement_base(metrics, {POST: {"likes": 5, "reposts": 1, "replies": 2}})
    assert metrics[POST] == {"likes": 5, "reposts": 1, "replies": 2}


def test_merge_maxes_per_field_no_double_count():
    # Session already counted 2 live likes; DB says 5 (includes them).
    # max() keeps 5 — replaying the same events after the seed must not
    # double count.
    metrics = {POST: {"likes": 2, "reposts": 0, "replies": 9}}
    merge_engagement_base(metrics, {POST: {"likes": 5, "reposts": 1, "replies": 1}})
    assert metrics[POST] == {"likes": 5, "reposts": 1, "replies": 9}


def test_merge_does_not_alias_tally_dicts():
    tallies = {POST: {"likes": 1, "reposts": 0, "replies": 0}}
    metrics = {}
    merge_engagement_base(metrics, tallies)
    metrics[POST]["likes"] += 10
    assert tallies[POST]["likes"] == 1


# -- source pins (wiring) -----------------------------------------------------


def test_post_widget_seeds_from_db():
    src = (SRC / "ui" / "post_widget.py").read_text()
    assert "engagement_tallies_for_events" in src
    assert "seed_engagement_base" in src
    # The seed must set all three labels.
    for lbl in ("lbl_likes", "lbl_reposts", "lbl_replies"):
        assert re.search(r'self\.%s\.set_label\(str\(_t\["' % lbl, src)


def test_client_has_seed_and_backfill():
    src = (SRC / "client.py").read_text()
    assert "def seed_engagement_base(" in src
    assert "def request_engagement_backfill(" in src
    # UX-STABILITY: the engagement REQ asks for the full card set —
    # replies, reposts, reactions and zaps — scoped by the feed ids.
    assert "ENGAGEMENT_KINDS = [1, 6, 7, 9735]" in src
    backfill = src.split("def request_engagement_backfill(", 1)[1]
    assert '"kinds": self.ENGAGEMENT_KINDS' in backfill
    assert '"#e": ids' in backfill


def test_live_path_treats_dash_as_unlike():
    # Audit item 1: a kind-7 '-' must not inflate the like count.
    # Re-pinned by the EMOJI-TALLY card (t_a13738ef): the live block now
    # buckets via nostr_utils.reaction_bucket; the guarded decrement from
    # the #126×#129 rebase-port survives inside the dislike bucket.
    src = (SRC / "client.py").read_text()
    assert 'gnostr.nostr_utils.reaction_bucket(ev.get("content"))' in src
    assert 'self.metrics[target]["likes"] -= 1' in src


def test_feed_view_triggers_engagement_backfill():
    src = (SRC / "ui" / "feed_view.py").read_text()
    assert "def _maybe_engagement_backfill(" in src
    # FEED-WHEEL re-pin: the call moved into _update_chrome (shared by
    # the full rebuild AND the incremental scroll-delta path), so every
    # feed render — full or incremental — still re-arms it.
    chrome = src.split("def _update_chrome(", 1)[1].split("def ", 1)[0]
    assert "_maybe_engagement_backfill(" in chrome
    sync = src.split("def _sync_window(", 1)[1].split("def ", 1)[0]
    assert "self._update_chrome(backfill=backfill)" in sync
