"""nipw-bot-guard-v1 (NIPW1207-P2): Trust Shield reply-timing rung.

Spec: Briefcase/gnostr-scopes/nipw-2026-12-07-proposals.md §P2.
Vectors: vectors_20261207.json v2 (evidence bundle on t_4f0f1e10), copied
byte-for-byte into tests/fixtures/nipw1207_p2_bot_guard_vectors.json.

The rung: AFTER E2 (follows) and BEFORE the rank-None rung, so unknown-rank
bot spam still collapses. Parent resolved via the e-tag chain ->
database.get_event_by_id; kinds 4/44 and non-replies never gated; parent
unresolvable -> NOT gated (cost-safe). Flag 'trust-shield-bot-guard'
DEFAULTS TRUE (James 2026-12-08 override); flag-off keeps the ladder
byte-for-byte identical — pinned by the identity matrix below.
Same ast-extraction pattern as test_trust_shield.py (client.py imports gi).
"""

import ast
import json
import os
import types

import pytest

from gnostr import trust_settings
from gnostr import trust_shield

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(REPO, "tests", "fixtures", "nipw1207_p2_bot_guard_vectors.json")
PARENT_CREATED_AT = 1764900000  # spec body: parent created_at
PROVIDER = "a" * 64
RELAY = "wss://trust.example"
AUTHOR = "b" * 64
SELF = "c" * 64
PARENT_ID = "d" * 64


def _vectors():
    with open(FIXTURE) as f:
        return json.load(f)


def _reply(case, parent_created_at=PARENT_CREATED_AT):
    ev = {
        "kind": case["kind"],
        "created_at": PARENT_CREATED_AT + case["delta"],
        "pubkey": AUTHOR,
        "tags": [["e", PARENT_ID]],
    }
    return ev


# ---------------------------------------------------------------------------
# pure helper: clamp_bot_window
# ---------------------------------------------------------------------------


def test_window_clamp():
    assert trust_shield.clamp_bot_window(5) == 5
    assert trust_shield.clamp_bot_window(-5) == 0
    assert trust_shield.clamp_bot_window(999) == 60
    assert trust_shield.clamp_bot_window(0) == 0
    assert trust_shield.clamp_bot_window(60) == 60
    assert trust_shield.clamp_bot_window(None) == 5  # junk -> default
    assert trust_shield.clamp_bot_window("x") == 5  # junk -> default


# ---------------------------------------------------------------------------
# pure helper: parent_event_id (last e-tag = direct parent, house NIP-10)
# ---------------------------------------------------------------------------


def test_parent_event_id_last_etag_wins():
    assert (
        trust_shield.parent_event_id({"tags": [["e", "root"], ["e", "par"]]}) == "par"
    )
    assert trust_shield.parent_event_id({"tags": [["e", "only"]]}) == "only"
    assert trust_shield.parent_event_id({"tags": [["p", "x"]]}) is None
    assert trust_shield.parent_event_id({"tags": []}) is None
    assert trust_shield.parent_event_id({}) is None
    assert trust_shield.parent_event_id("not-a-dict") is None


# ---------------------------------------------------------------------------
# pure helper: bot_candidate — the five v2 vector cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", _vectors()["cases"], ids=lambda c: c["case"])
def test_bot_candidate_vectors(case):
    parent_ts = PARENT_CREATED_AT if case["parent_resolved"] else None
    got = trust_shield.bot_candidate(
        _reply(case), parent_ts, case["window_s"], case["followed"]
    )
    assert got is case["expect_collapse"], case["case"]


def test_bot_candidate_extra_rules():
    # kind 4 legacy DM never gated (spec: kinds 4/44)
    ev = {"kind": 4, "created_at": PARENT_CREATED_AT + 3, "tags": [["e", PARENT_ID]]}
    assert trust_shield.bot_candidate(ev, PARENT_CREATED_AT, 5, False) is False
    # non-reply (no e-tag) never gated
    ev = {"kind": 1, "created_at": PARENT_CREATED_AT + 3, "tags": []}
    assert trust_shield.bot_candidate(ev, PARENT_CREATED_AT, 5, False) is False
    # reply OLDER than its parent (negative delta) is not a bot burst
    ev = {"kind": 1, "created_at": PARENT_CREATED_AT - 3, "tags": [["e", PARENT_ID]]}
    assert trust_shield.bot_candidate(ev, PARENT_CREATED_AT, 5, False) is False
    # delta exactly at the clamped window edge is a candidate
    ev = {"kind": 1, "created_at": PARENT_CREATED_AT + 60, "tags": [["e", PARENT_ID]]}
    assert trust_shield.bot_candidate(ev, PARENT_CREATED_AT, 999, False) is True
    # junk event shapes never raise, never gate
    assert trust_shield.bot_candidate("nope", PARENT_CREATED_AT, 5, False) is False
    assert trust_shield.bot_candidate({}, PARENT_CREATED_AT, 5, False) is False


# ---------------------------------------------------------------------------
# ladder precedence (policy level): rung AFTER E2, BEFORE rank-None rung
# ---------------------------------------------------------------------------


def _policy(follows=()):
    return trust_shield.TrustShieldPolicy(25, set(follows), SELF)


def test_rung_precedence_rank_none_bot_collapses():
    # v2 rung_precedence vector: rank None + bot_candidate -> collapse
    assert _policy().decide(AUTHOR, None, bot_guarded=True) == "collapse"
    # the rung sits BEFORE the rank rungs entirely: even a high rank loses
    assert _policy().decide(AUTHOR, 90, bot_guarded=True) == "collapse"
    # ...but E1/E2 still win (rung is AFTER them)
    assert _policy().decide(SELF, None, bot_guarded=True) == "normal"
    assert _policy(follows={AUTHOR}).decide(AUTHOR, None, bot_guarded=True) == "normal"


def test_flag_off_ladder_identity_policy_level():
    # bot_guarded=False (flag off => never computed) keeps every rung exact
    for rank in (None, 0, 5, 25, 90):
        for author in (AUTHOR, SELF):
            pol = _policy(follows={AUTHOR} if author == AUTHOR else set())
            assert pol.decide(author, rank) == pol.decide(author, rank, False)


# ---------------------------------------------------------------------------
# GSettings contract: defaults + gschema pin (James override: DEFAULT TRUE)
# ---------------------------------------------------------------------------


def test_bot_guard_defaults_true_per_james_override():
    assert trust_settings.DEFAULT_TRUST_BOT_GUARD is True
    assert trust_settings.DEFAULT_TRUST_BOT_WINDOW == 5
    assert trust_settings.trust_get("trust-shield-bot-guard") is True
    assert trust_settings.trust_get("trust-shield-bot-window") == 5


def test_gschema_bot_guard_keys():
    path = os.path.join(REPO, "data", "tech.livingonlinux.gnostr.gschema.xml")
    with open(path) as f:
        src = f.read()
    assert '<key name="trust-shield-bot-guard" type="b">' in src
    assert '<key name="trust-shield-bot-window" type="i">' in src
    # defaults live inside the two new key blocks
    i = src.index('name="trust-shield-bot-guard"')
    j = src.index("</key>", i)
    assert "<default>true</default>" in src[i:j]
    i = src.index('name="trust-shield-bot-window"')
    j = src.index("</key>", i)
    assert "<default>5</default>" in src[i:j]
    assert 'min="0" max="60"' in src[i:j]


# ---------------------------------------------------------------------------
# client-level integration: ast-extract the real methods onto a FakeClient
# ---------------------------------------------------------------------------

_SRC = open(os.path.join(REPO, "src", "gnostr", "client.py")).read()
_TREE = ast.parse(_SRC)
_CLIENT_CLS = next(
    n for n in _TREE.body if isinstance(n, ast.ClassDef) and n.name == "NostrClient"
)


def _extract(name):
    fn = next(
        n for n in _CLIENT_CLS.body if isinstance(n, ast.FunctionDef) and n.name == name
    )
    mod = ast.Module(body=[fn], type_ignores=[])
    ast.fix_missing_locations(mod)
    from gi.repository import GLib  # conftest-mocked; _trust_note_pending needs it

    ns = {
        "trust_shield": trust_shield,
        "trust_settings": trust_settings,
        "textnorm": __import__("gnostr.textnorm", fromlist=["textnorm"]),
        "time": __import__("time"),
        "GLib": GLib,
    }
    exec(compile(mod, "<client-extract>", "exec"), ns)
    return ns[name]


_decide = _extract("trust_shield_decide")
_parent_ts = _extract("_trust_parent_created_at")
_follows_set = _extract("_trust_follows_set")
_note_pending = _extract("_trust_note_pending")
_active = _extract("_trust_active")


class FakeDB:
    def __init__(self, rank=None, parent=None):
        self._rank = rank
        self._parent = parent
        self.parent_lookups = 0

    def get_trust_rank(self, provider, pubkey):
        return self._rank

    def get_event_by_id(self, event_id):
        self.parent_lookups += 1
        return self._parent


class FakeClient:
    """Binds the real trust_shield_decide / _trust_parent_created_at /
    _trust_follows_set / _trust_note_pending / _trust_active."""

    trust_shield_decide = _decide
    _trust_parent_created_at = _parent_ts
    _trust_follows_set = _follows_set
    _trust_note_pending = _note_pending
    _trust_active = _active

    def __init__(self, db, follows=()):
        self.db = db
        self.my_pubkey = SELF
        self._trust_dead = False
        self._trust_follows = set(follows)
        self._trust_revealed = set()
        self._trust_pending = set()
        self._trust_pending_batch = set()
        self._rank_ttl = trust_shield.RankTTLCache()
        self._trust_batch_inflight = False
        self._trust_flush_source = None
        self._trust_dup_window = trust_shield.DuplicateWindow()

    def _trust_flush(self):  # batching plumbing is not under test here
        self._trust_pending_batch = set(self._trust_pending)
        self._trust_pending.clear()

    def _trust_flush_tick(self):  # never actually fires (mocked GLib)
        return False


@pytest.fixture
def shield_on(monkeypatch):
    """Shield active (flag/provider/relay set) + bot-guard flag ON (default)."""
    vals = {
        "trust-shield": True,
        "trust-shield-provider": PROVIDER,
        "trust-shield-relay": RELAY,
        "trust-shield-threshold": 25,
        "trust-shield-max-age-days": 7,
        "trust-shield-bot-guard": True,
        "trust-shield-bot-window": 5,
    }
    monkeypatch.setattr(
        trust_settings,
        "trust_get",
        lambda key, fallback=None: vals[key] if key in vals else fallback,
    )
    return vals


def test_client_vector_case1_fast_reply_unfollowed_collapses(shield_on):
    db = FakeDB(rank=None, parent={"created_at": PARENT_CREATED_AT})
    c = FakeClient(db)
    ev = {"kind": 1, "created_at": PARENT_CREATED_AT + 3, "tags": [["e", PARENT_ID]]}
    assert c.trust_shield_decide(AUTHOR, event=ev) == "collapse"


def test_client_vector_case2_followed_normal(shield_on):
    db = FakeDB(rank=None, parent={"created_at": PARENT_CREATED_AT})
    c = FakeClient(db, follows={AUTHOR})
    ev = {"kind": 1, "created_at": PARENT_CREATED_AT + 3, "tags": [["e", PARENT_ID]]}
    assert c.trust_shield_decide(AUTHOR, event=ev) == "normal"


def test_client_vector_case3_window_clamp_normal(shield_on):
    shield_on["trust-shield-bot-window"] = 60
    db = FakeDB(rank=None, parent={"created_at": PARENT_CREATED_AT})
    c = FakeClient(db)
    ev = {"kind": 1, "created_at": PARENT_CREATED_AT + 61, "tags": [["e", PARENT_ID]]}
    assert c.trust_shield_decide(AUTHOR, event=ev) == "normal"


def test_client_vector_case4_dm_kind44_normal(shield_on):
    db = FakeDB(rank=None, parent={"created_at": PARENT_CREATED_AT})
    c = FakeClient(db)
    ev = {"kind": 44, "created_at": PARENT_CREATED_AT + 3, "tags": [["e", PARENT_ID]]}
    assert c.trust_shield_decide(AUTHOR, event=ev) == "normal"


def test_client_vector_case5_parent_unresolvable_normal(shield_on):
    db = FakeDB(rank=None, parent=None)  # get_event_by_id -> None
    c = FakeClient(db)
    ev = {"kind": 1, "created_at": PARENT_CREATED_AT + 3, "tags": [["e", PARENT_ID]]}
    assert c.trust_shield_decide(AUTHOR, event=ev) == "normal"


def test_client_vector_case6_rank_none_bot_precedence(shield_on):
    # rank None + bot_candidate -> collapse (rung before the rank-None rung)
    db = FakeDB(rank=None, parent={"created_at": PARENT_CREATED_AT})
    c = FakeClient(db)
    ev = {"kind": 1, "created_at": PARENT_CREATED_AT + 3, "tags": [["e", PARENT_ID]]}
    assert c.trust_shield_decide(AUTHOR, event=ev) == "collapse"


def test_client_reveal_beats_bot_rung(shield_on):
    # 'Show post' is user intent: it wins over the bot rung (session reveal
    # returns before the rung is consulted)
    db = FakeDB(rank=None, parent={"created_at": PARENT_CREATED_AT})
    c = FakeClient(db)
    c._trust_revealed.add(AUTHOR)
    ev = {"kind": 1, "created_at": PARENT_CREATED_AT + 3, "tags": [["e", PARENT_ID]]}
    assert c.trust_shield_decide(AUTHOR, event=ev) == "normal"


def test_client_no_event_means_no_parent_lookup(shield_on):
    db = FakeDB(rank=None, parent={"created_at": PARENT_CREATED_AT})
    c = FakeClient(db)
    assert c.trust_shield_decide(AUTHOR) == "normal"  # E3, pre-rung behavior
    assert db.parent_lookups == 0


# ---------------------------------------------------------------------------
# flag-off byte-identical guarantee: with 'trust-shield-bot-guard' False,
# decide(author, event=...) == decide(author) for EVERY ladder input, and
# the rung never touches the DB.
# ---------------------------------------------------------------------------


def test_flag_off_ladder_identity_client_level(shield_on, monkeypatch):
    shield_on["trust-shield-bot-guard"] = False
    cases = _vectors()["cases"]
    for rank in (None, 5, 50):
        for followed in (False, True):
            for case in cases + [{"kind": 4, "delta": 3, "parent_resolved": True}]:
                parent = (
                    {"created_at": PARENT_CREATED_AT}
                    if case["parent_resolved"]
                    else None
                )
                db = FakeDB(
                    rank=(
                        None if rank is None else {"rank": rank, "rank_updated": 2**31}
                    ),
                    parent=parent,
                )
                c = FakeClient(db, follows={AUTHOR} if followed else set())
                ev = _reply(case)
                with_event = c.trust_shield_decide(AUTHOR, event=ev)
                db2 = FakeDB(rank=db._rank, parent=parent)
                c2 = FakeClient(db2, follows={AUTHOR} if followed else set())
                without = c2.trust_shield_decide(AUTHOR)
                assert with_event == without, (rank, followed, case["case"])
                assert db.parent_lookups == 0  # flag off => zero extra DB cost


# ---------------------------------------------------------------------------
# settings UI wiring (source-level; real-GTK flip lives in the gtk_real lane)
# ---------------------------------------------------------------------------


def test_settings_ui_has_bot_guard_rows():
    src = open(os.path.join(REPO, "src", "gnostr", "dialogs.py")).read()
    assert 'ts.trust_set("trust-shield-bot-guard"' in src
    assert 'ts.trust_set("trust-shield-bot-window"' in src
    assert 'ts.trust_get("trust-shield-bot-guard")' in src
    assert 'ts.trust_get("trust-shield-bot-window")' in src
    # spin bounded 0..60 per spec
    seg = src[src.index("trust_bot_spin") :]
    assert "lower=0" in seg[:800] and "upper=60" in seg[:800]
