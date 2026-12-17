"""EMOJI-TALLY (audit t_f330cafe item 3): per-emoji reaction buckets.

Emoji kind-7 reactions used to fold into the heart integer and were never
rendered — while in the wild they OUTNUMBER plain '+' likes (710 vs 678
in the audit's 24h probe). The metrics layer buckets every kind-7
(nostr_utils.reaction_bucket): '' / '+' / free text = like, '-' =
dislike, Unicode-emoji-first codepoint = emoji bucket keyed by the
VS16-normalized glyph (❤ == ❤️; skin-tone modifiers stay distinct —
documented v1 decision). Per-emoji counts ride the DB tally and the
session metrics (merge_engagement_base max-merge, same rule as likes)
and render as a compact chip on cards plus a reactor list in the thread
view (tier-2 harness).

Tier-1 here: the bucket table, the DB per-author netting, merge
semantics, live counter guards (real _handle_event via the
test_unlike_metrics ast harness), and source pins for the UI wiring.
"""

import json
from pathlib import Path

from gnostr import nostr_utils
from gnostr.client import merge_engagement_base
from gnostr.database import Database

# Reuse the live-counter harness (ast-extracted real methods + recording
# FakeClient) from the unlike-metrics tests — same extraction, same fakes.
from test_unlike_metrics import TARGET, FakeClient, _likes, _reaction, _unbound

SRC = Path(__file__).resolve().parent.parent / "src" / "gnostr"

POST = "p" * 64


def _bind(client, method_name):
    """Auto-bound FakeClient methods run in the harness's exec namespace,
    which lacks module-level helpers like merge_engagement_base — inject
    them into the extracted function's globals before binding."""
    fn = _unbound(method_name)
    fn.__globals__["merge_engagement_base"] = merge_engagement_base
    bound = fn.__get__(client)
    object.__setattr__(client, method_name, bound)
    return bound


# --- bucket table (audit item 3 core) ------------------------------------

BUCKET_CASES = [
    ("+", "like"),  # NIP-25 recommendation
    ("", "like"),  # empty content
    (" ", "like"),  # whitespace-only content
    ("-", "dislike"),  # NIP-25 retraction
    ("\U0001f440", "emoji"),  # 👀
    ("\u2764", "emoji"),  # ❤ (bare, U+2764 in the misc-symbols block)
    ("\u2764\ufe0f", "emoji"),  # ❤️ (VS16 form)
    ("\U0001f44d\U0001f3fb", "emoji"),  # 👍🏻 (skin modifier)
    ("\U0001f914", "emoji"),  # 🤔 (NIP-30 example)
    ("\U0001f600", "emoji"),  # 😀
    ("⭐", "emoji"),  # U+2B50 (geometric-shapes block)
    ("thumbs up", "like"),  # free text stays 'like' (documented v1 rule)
    ("Great!", "like"),  # legacy text reaction, unchanged on purpose
    ("\u5f88\u597d", "like"),  # CJK ('很好') — deliberately never emoji
]


def test_reaction_bucket_table():
    for content, want in BUCKET_CASES:
        got = nostr_utils.reaction_bucket(content)
        assert got == want, f"content {content!r}: got {got}, want {want}"


def test_normalize_vs16_collapses_forms():
    # '❤️' and '❤' must aggregate under one key (audit: two emoji forms
    # of the same reaction must never split a tally).
    assert nostr_utils.normalize_reaction_emoji("\u2764\ufe0f") == "\u2764"
    assert nostr_utils.normalize_reaction_emoji("\u2764") == "\u2764"
    assert nostr_utils.normalize_reaction_emoji("\U0001f440") == "\U0001f440"
    assert nostr_utils.normalize_reaction_emoji("") == ""


# --- DB netting (mirrors the P1 per-author netting rule) ------------------

from gi.repository import GLib  # noqa: E402 - resolves to the mock in conftest


def _patch_glib_dirs(monkeypatch, tmp_path):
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
    for e in events:
        db.save_event(e)
    return db


def _rx(pubkey, content, created_at, eid=None):
    eid = eid or f"{pubkey[0]}{created_at}".ljust(64, "0")
    return _ev(eid, pubkey, 7, [["e", POST]], content, created_at=created_at)


def test_reactions_for_event_nets_per_author(tmp_path, monkeypatch):
    # Author c likes then eyes (latest reaction stands); author d likes.
    db = _mkdb(
        tmp_path,
        monkeypatch,
        [
            _rx("c" * 64, "+", 100),
            _rx("c" * 64, "\U0001f440", 200),
            _rx("d" * 64, "+", 150),
        ],
    )
    rows = db.reactions_for_event(POST)
    assert len(rows) == 2
    by = {r["pubkey"]: r["content"] for r in rows}
    assert by["c" * 64] == "\U0001f440"
    assert by["d" * 64] == "+"


def test_reactions_for_event_missing_root_is_empty(tmp_path, monkeypatch):
    _patch_glib_dirs(monkeypatch, tmp_path)
    db = Database()  # thread root never stored
    assert db.reactions_for_event("f" * 64) == []


def test_engagement_tallies_reaction_buckets(tmp_path, monkeypatch):
    # c '+', d '👀', e '👀', f '❤️' (VS16), g '+' then '-' (net 0).
    # Likes counts ONLY authors whose netted latest is like-bucket
    # (the DB-SEEDED per-author netting rule, kept identical here).
    db = _mkdb(
        tmp_path,
        monkeypatch,
        [
            _rx("c" * 64, "+", 100),
            _rx("d" * 64, "\U0001f440", 101),
            _rx("e" * 64, "\U0001f440", 102),
            _rx("f" * 64, "\u2764\ufe0f", 103),
            _rx("g" * 64, "+", 104),
            _rx("g" * 64, "-", 200),
        ],
    )
    t = db.engagement_tallies_for_events([POST])[POST]
    assert t["likes"] == 1
    assert t["reactions"] == {"\U0001f440": 2, "\u2764": 1}


def test_engagement_tallies_reactions_absent_at_zero(tmp_path, monkeypatch):
    # 'reactions' appears ONLY when the post has stored emoji reactions
    # (absent-at-zero contract, same as likes/reposts/replies).
    # POST gets a plain like; OTHER gets only an emoji reaction.
    db = _mkdb(
        tmp_path,
        monkeypatch,
        [
            _rx("c" * 64, "+", 100),
            _ev(
                "ee" + "0" * 62,
                "d" * 64,
                7,
                [["e", "q" * 64]],
                "\U0001f440",
                created_at=101,
            ),
        ],
    )
    tallies = db.engagement_tallies_for_events([POST, "q" * 64])
    t = tallies[POST]
    assert "reactions" not in t
    t2 = tallies["q" * 64]
    assert t2["likes"] == 0
    assert t2["reactions"] == {"\U0001f440": 1}


# --- merge semantics (in-place max-merge into the session map) -----------


def test_merge_max_per_key_across_buckets():
    metrics = {
        POST: {
            "likes": 2,
            "reposts": 0,
            "replies": 0,
            "reactions": {"\u2764": 1, "\U0001f349": 1},
        }
    }
    tallies = {
        POST: {
            "likes": 5,
            "reposts": 1,
            "replies": 2,
            "reactions": {"\u2764": 3, "\U0001f440": 2},
        }
    }
    merge_engagement_base(metrics, tallies)
    assert metrics[POST]["likes"] == 5
    assert metrics[POST]["reactions"] == {
        "\u2764": 3,
        "\U0001f440": 2,
        "\U0001f349": 1,
    }


def test_merge_never_lowers_live_emoji_tally():
    # A re-seed with a stale DB value must not clobber a live increment.
    metrics = {
        POST: {"likes": 0, "reposts": 0, "replies": 0, "reactions": {"\U0001f440": 3}}
    }
    merge_engagement_base(
        metrics,
        {
            POST: {
                "likes": 2,
                "reposts": 0,
                "replies": 0,
                "reactions": {"\U0001f440": 2},
            }
        },
    )
    assert metrics[POST]["reactions"]["\U0001f440"] == 3


def test_merge_never_aliases_the_tally_dict():
    # Live per-emoji increments mutate metrics[...]["reactions"] — a seeded
    # dict must never be the caller's tallies dict itself.
    tallies = {
        POST: {"likes": 1, "reposts": 0, "replies": 0, "reactions": {"\U0001f440": 2}}
    }
    metrics = {}
    merge_engagement_base(metrics, tallies)
    metrics[POST]["reactions"]["\U0001f440"] += 1
    assert tallies[POST]["reactions"]["\U0001f440"] == 2


# --- live counter guards (real _handle_event on the recording FakeClient) --


def test_like_plus_emoji_not_double_counted():
    c = FakeClient()
    c._handle_event(_reaction("+"))
    c._handle_event(_reaction("\U0001f440"))
    assert _likes(c) == 1  # only the '+' touched the heart integer
    assert c.metrics[TARGET]["reactions"] == {"\U0001f440": 1}


def test_emoji_never_touches_likes():
    c = FakeClient()
    for content in ("\u2764", "\U0001f440", "\U0001f600"):
        c._handle_event(_reaction(content))
    assert _likes(c) == 0
    assert c.metrics[TARGET]["reactions"] == {
        "\u2764": 1,
        "\U0001f440": 1,
        "\U0001f600": 1,
    }


def test_vs16_forms_share_one_tally_key():
    c = FakeClient()
    c._handle_event(_reaction("\u2764"))
    c._handle_event(_reaction("\u2764\ufe0f"))
    assert c.metrics[TARGET]["reactions"] == {"\u2764": 2}


def test_seed_then_live_emoji_max_merge_keeps_base():
    c = FakeClient()
    _bind(c, "seed_engagement_base")
    c.seed_engagement_base(
        [TARGET],
        {
            TARGET: {
                "likes": 4,
                "reposts": 0,
                "replies": 0,
                "reactions": {"\U0001f440": 2},
            }
        },
    )
    assert _likes(c) == 4
    assert c.metrics[TARGET]["reactions"] == {"\U0001f440": 2}
    # A live emoji arrival on top of the seeded base increments only its
    # own bucket (live/DB netting divergence is documented in client.py;
    # the seeded DB tally remains the durable source of truth).
    c._handle_event(_reaction("\U0001f914"))
    assert c.metrics[TARGET]["reactions"] == {"\U0001f440": 2, "\U0001f914": 1}


def test_unlike_after_seed_floors_at_zero():
    c = FakeClient()
    _bind(c, "seed_engagement_base")
    c.seed_engagement_base([TARGET], {TARGET: {"likes": 1, "reposts": 0, "replies": 0}})
    c._handle_event(_reaction("-"))
    assert _likes(c) == 0
    c._handle_event(_reaction("-"))  # lone retraction can never go negative
    assert _likes(c) == 0


def test_dislike_never_lands_in_reaction_tally():
    c = FakeClient()
    c._handle_event(_reaction("-"))
    assert c.metrics[TARGET].get("reactions", {}) == {}


def test_emoji_fires_reactions_updated_not_metrics_updated():
    c = FakeClient()
    c._handle_event(_reaction("\U0001f440"))
    names = [s[0] for s in c.signals]
    assert "reactions-updated" in names
    assert "metrics-updated" not in names  # heart integer untouched
    payload = [s for s in c.signals if s[0] == "reactions-updated"][0]
    assert payload[1] == TARGET
    assert json.loads(payload[2]) == {"\U0001f440": 1}


def test_like_still_fires_metrics_updated_not_reactions():
    c = FakeClient()
    c._handle_event(_reaction("+"))
    names = [s[0] for s in c.signals]
    assert "metrics-updated" in names
    assert "reactions-updated" not in names


# --- UI wiring pins (tier-1 static; tier-2 renders under real GTK) --------


def test_post_widget_renders_reactions_chip():
    src = (SRC / "ui" / "post_widget.py").read_text()
    assert "lbl_reactions" in src
    assert 'self.set_reactions(_t.get("reactions"))' in src
    assert "def set_reactions" in src


def test_main_window_subscribes_reactions_signal():
    src = (SRC / "main.py").read_text()
    assert 'connect("reactions-updated", self.on_reactions_updated)' in src
    assert "def on_reactions_updated" in src


def test_thread_view_has_reactor_dialog():
    src = (SRC / "ui" / "thread_view.py").read_text()
    assert "class _ReactionsDialog" in src
    assert "reactions_for_event" in src
    assert (
        'connect(\n            "reactions-updated"' in src
        or '"reactions-updated"' in src
    )


def test_client_signal_declared():
    src = (SRC / "client.py").read_text()
    assert '"reactions-updated"' in src
    assert "def seed_engagement_base" in src
