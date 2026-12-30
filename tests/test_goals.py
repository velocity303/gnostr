"""Zap-goals tests (spec nipw2026-11-zap-goals-v1 §P3, NIP-75 kind 9041).

Byte-exact bindings to the spec's test vectors:
  * canonical goal event id == ba8e9b23...8a05 (gnostr's event-id impl)
  * zap-request relays tag == goal relays copied VERBATIM, order preserved
  * malformed goals (missing amount OR relays tag) -> GoalCard(closed=None,
    no zap action), no crash on the vendored nos.lol 26-goal live sample
  * closed_at cutoff: receipts at closed_at±1s -> only the earlier counts

Opt-in posture is asserted too: the goals section is its own 9041 sub
(never a broadened kind-1 feed), the sidebar row gate reveals only on
followed-author 9041 evidence, and the progress tally defaults ON since the
live goal-zap E2E settled 2026-12-10 (goals.py evidence block);
GNOSTR_GOALS_TALLY survives as the kill-switch.
"""

import ast
import json
import os
import types

import pytest

from gnostr import goals
from gnostr.nostr_utils import compute_event_id, sign_event
from gnostr.service.feed_pagination import backfill_filter, make_source
from gnostr.zaps.request import verify_event_sig

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")
_HERE = os.path.dirname(__file__)
_CLIENT_PATH = os.path.join(_HERE, "..", "src", "gnostr", "client.py")
_MAIN_PATH = os.path.join(_HERE, "..", "src", "gnostr", "main.py")
_SIDEBAR_PATH = os.path.join(_HERE, "..", "src", "gnostr", "ui", "sidebar.py")
_GOALS_PAGE_PATH = os.path.join(_HERE, "..", "src", "gnostr", "ui", "goals_page.py")

# --- spec vector (verbatim from nipw2026-11-zap-goals-v1) ------------------

A_PUB = "f6408d34bc5dfb8e5f3e9ae7033450dc9d904f8359da2fae12f1fbdc96d5d812"
CANON_ID = "ba8e9b23d6981ff0af42e513ced96aec1dbf8bfa577c8b4a66bac66f2a248a05"
CANON_RELAYS = ["wss://relay.damus.io", "wss://nostr.net"]

CANON_GOAL = {
    "id": "",
    "pubkey": A_PUB,
    "created_at": 1780000000,
    "kind": 9041,
    "tags": [
        ["relays", "wss://relay.damus.io", "wss://nostr.net"],
        ["amount", "210000"],
        ["summary", "10000 sats goal vector"],
    ],
    "content": "Deterministic NIP-75 goal test vector: 210000 msats",
}

# zap-test-vectors deterministic keys (tests/fixtures/zap_test_vectors.json)
with open(os.path.join(FIXTURES, "zap_test_vectors.json")) as _f:
    ZAP_VECTORS = json.load(_f)
SENDER_PUB = ZAP_VECTORS["keys"]["sender_pub"]
SENDER_SEC = ZAP_VECTORS["keys"]["sender_sec"]
BOLT11_1000 = ZAP_VECTORS["bolt11_hrp_1000_sats"]


def _goal(**over):
    ev = {
        "id": "",
        "pubkey": A_PUB,
        "created_at": 1780000000,
        "kind": 9041,
        "tags": [
            ["relays", "wss://relay.damus.io", "wss://nostr.net"],
            ["amount", "210000"],
        ],
        "content": "goal",
    }
    ev.update(over)
    return ev


def _canon_card(now=1781000000):
    card = goals.parse_goal(dict(CANON_GOAL, id=CANON_ID), now=now)
    assert card is not None
    return card


def _receipt(goal_id, created_at, amount_msat=None, kind=9735):
    """Observed 9735 receipt form: goal id top-level e tag, amount inside
    the nested 9734 JSON in the description tag (probe 2026-11-26, 61/61)."""
    inner = {"kind": 9734, "tags": [["amount", str(amount_msat)]]}
    tags = [["e", goal_id], ["description", json.dumps(inner)]]
    return {"id": "r" * 64, "kind": kind, "created_at": created_at, "tags": tags}


# --- canonical vector (byte-exact) ------------------------------------------


def test_canonical_goal_id_byte_exact():
    assert compute_event_id(CANON_GOAL) == CANON_ID


def test_parse_goal_canonical_fields():
    card = _canon_card()
    assert card.id == CANON_ID
    assert card.pubkey == A_PUB
    assert card.created_at == 1780000000
    assert card.amount_msat == 210000
    assert card.goal_relays == tuple(CANON_RELAYS)
    assert card.summary == "10000 sats goal vector"
    assert card.closed_at is None
    assert card.closed is False
    assert card.malformed is False
    assert card.multi_beneficiary is False
    assert card.zappable is True


def test_relays_copy_verbatim_order_preserved():
    # spec vector: zap-request relays == exactly ['wss://relay.damus.io',
    # 'wss://nostr.net'] — same strings, same order, no dedupe, no
    # normalization (live goals carry trailing slashes; those MUST survive).
    assert goals.goal_zap_relays(_canon_card()) == CANON_RELAYS
    raw = ["wss://b.example/", "wss://a.example", "wss://b.example/"]
    card = goals.parse_goal(_goal(tags=[["relays"] + raw, ["amount", "5"]]), now=1)
    assert goals.goal_zap_relays(card) == raw  # dupes + slashes intact


# --- zap-to-goal builder (NIP-57 request targeting a 9041) ------------------


def test_goal_zap_request_tags_exact():
    req = goals.build_goal_zap_request(
        SENDER_PUB, _canon_card(), "lnurl1dp68gurn8ghj7", 1000000
    )
    assert req["kind"] == 9734
    assert req["content"] == "Zap!"  # default comment
    tags = req["tags"]
    relays = next(t for t in tags if t[0] == "relays")
    assert relays == ["relays"] + CANON_RELAYS  # VERBATIM, order intact
    e = next(t for t in tags if t[0] == "e")
    assert e[1] == CANON_ID
    k = next(t for t in tags if t[0] == "k")
    assert k[1] == "9041"
    p = next(t for t in tags if t[0] == "p")
    assert p[1] == A_PUB
    amt = next(t for t in tags if t[0] == "amount")
    assert amt[1] == "1000000"


def test_goal_zap_request_signed_and_verifiable():
    req = goals.build_goal_zap_request(
        SENDER_PUB,
        _canon_card(),
        "lnurl1dp68gurn8ghj7",
        1000000,
        content="gg",
        priv_key=SENDER_SEC,
    )
    assert req.get("sig")
    assert verify_event_sig(req) is True
    assert compute_event_id(req) == req["id"]
    assert req["content"] == "gg"


def test_goal_zap_request_rejects_non_zappable():
    malformed = goals.parse_goal(_goal(tags=[["amount", "5"]]), now=1)
    closed_tags = [
        ["relays", "wss://a.relay"],
        ["amount", "5"],
        ["closed_at", "1700000000"],
    ]
    closed = goals.parse_goal(_goal(tags=closed_tags), now=1700000001)
    multi_tags = [
        ["relays", "wss://a.relay"],
        ["amount", "5"],
        ["zap", A_PUB],
    ]
    multi = goals.parse_goal(_goal(tags=multi_tags), now=1)
    assert closed.closed is True and multi.multi_beneficiary is True
    for card in (malformed, closed, multi):
        assert not card.zappable
        with pytest.raises(ValueError):
            goals.build_goal_zap_request(SENDER_PUB, card, "lnurl1x", 1000)


# --- malformed goals: degraded, never crash (spec vector 3) -----------------


def test_malformed_variants_degraded():
    cases = [
        _goal(tags=[["summary", "no amount, no relays"]]),  # both
        _goal(tags=[["relays", "wss://a.relay"]]),  # no amt
        _goal(tags=[["amount", "5"]]),  # no relay
        _goal(tags=[["amount", "abc"], ["relays", "wss://a.relay"]]),  # junk amt
        _goal(tags=[["relays"]]),  # empty relays
        _goal(tags=[["amount", "5"], ["relays", ""]]),  # blank entry
        _goal(tags="not-even-a-list"),  # garbage tags
    ]
    for ev in cases:
        card = goals.parse_goal(ev, now=1)
        assert isinstance(card, goals.GoalCard)
        assert card.malformed is True
        assert card.closed is None  # state unknowable (spec)
        assert card.zappable is False  # no zap action
        # malformed <=> amount missing OR relays missing (parse_goal rule)
        assert card.amount_msat is None or not card.goal_relays


def test_unrenderable_events_return_none():
    assert goals.parse_goal({"kind": 1, "pubkey": A_PUB}) is None
    assert goals.parse_goal({"kind": 9041, "pubkey": "zz"}) is None
    assert goals.parse_goal(None) is None
    assert goals.parse_goal("junk") is None


def test_live_sample_no_crash():
    # Vendored 2026-11-26 nos.lol pull: 26 live 9041 events, 4 malformed
    # (~15% live): 3 with NEITHER amount nor relays (bare 9041s) and 1
    # zap.stream goal whose amount is a decimal sats string ("0.2878...")
    # instead of NIP-75 integer msat. Gate: parse all 26, zero exceptions,
    # zero drops; malformed == exactly the raw-tag deficits.
    with open(os.path.join(FIXTURES, "goals_noslol_sample.json")) as f:
        events = json.load(f)
    assert len(events) == 26
    raw_deficits = set()
    for ev in events:
        tags = ev.get("tags") or []
        has_amount = any(
            isinstance(t, list) and len(t) >= 2 and t[0] == "amount" and t[1].isdigit()
            for t in tags
        )
        has_relays = any(
            isinstance(t, list) and len(t) >= 2 and t[0] == "relays" for t in tags
        )
        if not has_amount or not has_relays:
            raw_deficits.add(ev["id"])
    cards = [goals.parse_goal(ev, now=1780000001) for ev in events]
    assert all(isinstance(c, goals.GoalCard) for c in cards)  # no crash, no drop
    malformed = {c.id for c in cards if c.malformed}
    assert malformed == raw_deficits
    assert len(malformed) == 4
    for c in cards:
        if c.malformed:
            assert c.closed is None and c.zappable is False


# --- progress tally (flag-gated feature; core unconditional) ---------------


def test_closed_at_cutoff_plus_minus_one_second():
    C = 1781000000
    card_tags = [
        ["relays", "wss://a.relay"],
        ["amount", "10000"],
        ["closed_at", str(C)],
    ]
    card = goals.parse_goal(_goal(tags=card_tags), now=C + 10)
    assert card.closed_at == C and card.closed is True
    receipts = [
        _receipt(CARD_ID(card), C - 1, 3000),  # 1s earlier: counts
        _receipt(CARD_ID(card), C + 1, 5000),  # 1s later: excluded
        _receipt(CARD_ID(card), C, 2000),  # exact closed_at: counts
    ]
    p = goals.tally_goal_progress(card, receipts)
    assert p is not None
    assert p.sum_msat == 5000
    assert p.matched == 2
    assert p.progress_pct == 50


def CARD_ID(card):  # noqa: N802 — tiny helper readability
    return card.id


def test_tally_observed_receipt_form_and_skips():
    card = _canon_card()
    receipts = [
        _receipt(CANON_ID, 1780000001, 100000),  # nested 9734 amount
        _receipt(CANON_ID, 1780000002, 50000),
        {
            "id": "x" * 64,
            "kind": 9735,
            "created_at": 1780000003,
            "tags": [["e", CANON_ID], ["amount", "25000"]],
        },  # lenient fallback
        {
            "id": "y" * 64,
            "kind": 9735,
            "created_at": 1780000004,
            "tags": [["e", "a" * 64]],
        },  # other goal: no match
        {
            "id": "z" * 64,
            "kind": 9734,
            "created_at": 1780000005,
            "tags": [["e", CANON_ID], ["description", "{}"]],
        },  # wrong kind: no match
        {
            "id": "w" * 64,
            "kind": 9735,
            "created_at": 1780000006,
            "tags": [["e", CANON_ID], ["description", "not json"]],
        },  # unparseable
    ]
    p = goals.tally_goal_progress(card, receipts)
    assert p.sum_msat == 175000
    assert p.matched == 3
    assert p.skipped == 1
    assert p.progress_pct == min(100, round(175000 * 100 / 210000))


def test_tally_met_goal_caps_at_100_and_malformed_none():
    card = _canon_card()
    p = goals.tally_goal_progress(card, [_receipt(CANON_ID, 1780000001, 999_999_999)])
    assert p.progress_pct == 100 and p.sum_msat > card.amount_msat
    malformed = goals.parse_goal(_goal(tags=[["summary", "x"]]), now=1)
    assert goals.tally_goal_progress(malformed, []) is None


def test_tally_flag_defaults_on_kill_switch_off(monkeypatch):
    """Default flipped ON 2026-12-10 when the live goal-zap E2E settled
    (goals.py evidence block, nipw2026-1210-article-goals-v1); the env var
    survives as the kill-switch (0|false|no|off)."""
    monkeypatch.delenv(goals.TALLY_ENV_VAR, raising=False)
    assert goals.tally_enabled() is True
    monkeypatch.setenv(goals.TALLY_ENV_VAR, "1")
    assert goals.tally_enabled() is True
    for off in ("0", "false", "no", "off"):
        monkeypatch.setenv(goals.TALLY_ENV_VAR, off)
        assert goals.tally_enabled() is False


# --- F1 tally wiring: verified-zaps table is the candidate source ----------
# Gate finding (t_0c6e7ca1): kind 9735 NEVER reaches the events feed table
# (NostrClient._handle_event routes every 9735 to the verification queue
# and returns; the verified receipt persists only in `zaps` via
# Database.save_zap), so the shipped get_feed_kind(9735) query was
# provably empty and the flag-gated bar could never show progress.


def test_tally_verified_zaps_sums_cutoff_and_skips():
    card = _canon_card()
    rows = [
        {"sender": SENDER_PUB, "msat": 100000, "comment": "", "ts": 1780000001},
        {"sender": SENDER_PUB, "msat": 50000, "comment": "", "ts": 1780000002},
        {"sender": SENDER_PUB, "msat": 0, "comment": "", "ts": 1780000003},
    ]
    p = goals.tally_verified_zaps(card, rows)
    assert p is not None
    assert p.goal_id == CANON_ID
    assert p.sum_msat == 150000
    assert p.matched == 2
    assert p.skipped == 1  # never silently zeroed
    assert p.progress_pct == min(100, round(150000 * 100 / 210000))

    closed = goals.parse_goal(
        _goal(
            id=CANON_ID,
            tags=[
                ["relays", "wss://a.relay"],
                ["amount", "10000"],
                ["closed_at", "1781000000"],
            ],
        ),
        now=1781000010,
    )
    p2 = goals.tally_verified_zaps(
        closed,
        [
            {"msat": 3000, "ts": 1780999999},  # 1s earlier: counts
            {"msat": 2000, "ts": 1781000000},  # exact closed_at: counts
            {"msat": 5000, "ts": 1781000001},  # 1s later: excluded
        ],
    )
    assert p2 is not None and p2.sum_msat == 5000 and p2.matched == 2
    assert goals.tally_verified_zaps(_malformed_card(), rows) is None


def _malformed_card():
    return goals.parse_goal(_goal(tags=[["summary", "x"]]), now=1)


def test_verified_zap_row_moves_the_bar_f1(tmp_path, monkeypatch):
    """DB-level repro of F1 (gi mocked, real SQLite): save_zap lands the
    verified receipt in `zaps`; get_feed_kind(9735) is provably empty —
    zaps_for_event must answer and produce a NON-ZERO bar fraction."""
    from gi.repository import GLib  # noqa: E402 - conftest mock

    monkeypatch.setattr(GLib, "get_user_data_dir", lambda: str(tmp_path / "data"))
    from gnostr.database import Database

    db = Database()
    goal = dict(CANON_GOAL, id=CANON_ID)
    db.save_event(goal)

    def _zapr(rid, msat, ts):
        return {
            "event_id": f"{rid}" * 64,
            "bolt11": f"lnbc{msat}n1zapr{rid}",
            "request_id": f"q{rid}" * 64,
            "sender": SENDER_PUB,
            "recipient": A_PUB,
            "target_e": CANON_ID,
            "amount_msat": msat,
            "comment": "zap",
            "ts": ts,
        }

    db.save_zap(_zapr("1", 100000, 1780000001))
    db.save_zap(_zapr("2", 50000, 1780000002))
    # relay echo of receipt 1 (same event id): deduped by event_id PK
    db.save_zap(_zapr("1", 100000, 1780000001))

    # F1 ground truth on the real DB: 9735 never reaches the feed table.
    assert db.get_feed_kind(goals.KIND_ZAP_RECEIPT, limit=100) == []

    rows = db.zaps_for_event(CANON_ID)
    assert len(rows) == 2  # echo dedupe holds
    card = _canon_card()
    p_old = goals.tally_goal_progress(card, [])  # the shipped source
    assert p_old is not None and p_old.sum_msat == 0 and p_old.matched == 0
    p = goals.tally_verified_zaps(card, rows)
    assert p is not None and p.sum_msat == 150000 and p.matched == 2
    assert 0.0 < p.progress_pct / 100.0 <= 1.0  # non-zero bar fraction


def test_render_card_bar_wired_to_verified_zaps(monkeypatch):
    """_render_card (ast-bound, fake self + fake widgets) must source the
    bar from db.zaps_for_event(card.id) and NEVER from the feed table."""
    import gnostr.ui.goals_page as gp

    monkeypatch.setenv(goals.TALLY_ENV_VAR, "1")

    tree = ast.parse(open(_GOALS_PAGE_PATH, encoding="utf-8").read())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "GoalsPage"
    )
    fns = [
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "_render_card"
    ]
    assert fns, "_render_card not found in GoalsPage"
    ns = {
        "__name__": "gnostr.ui.goals_page",
        "__package__": "gnostr.ui",
        "goals": goals,
        "nostr_utils": __import__("gnostr.nostr_utils", fromlist=["x"]),
        # REBASE-78: _render_card now resolves the Zap label through the
        # vocabulary layer (technical default = byte-identical "Zap").
        "vocab": __import__("gnostr.vocab", fromlist=["x"]),
        "Gtk": gp.Gtk,
        "Adw": gp.Adw,
        "_ago": lambda ts: "",
        "_short_pk": lambda pk: (pk or "")[:8],
    }
    exec(compile(ast.Module(body=fns, type_ignores=[]), _GOALS_PAGE_PATH, "exec"), ns)

    bars = []
    fake_bar = types.SimpleNamespace(
        set_fraction=bars.append,
        set_show_text=lambda *_: None,
        set_text=lambda *_: None,
    )
    monkeypatch.setattr(gp.Gtk, "ProgressBar", lambda: fake_bar)
    monkeypatch.setattr(
        gp.Gtk,
        "Box",
        lambda **kw: types.SimpleNamespace(
            append=lambda *_: None,
            set_margin_top=lambda *_: None,
            set_margin_bottom=lambda *_: None,
            set_margin_start=lambda *_: None,
            set_margin_end=lambda *_: None,
            add_css_class=lambda *_: None,
            set_halign=lambda *_: None,
        ),
    )
    monkeypatch.setattr(
        gp.Gtk,
        "Label",
        lambda **kw: types.SimpleNamespace(
            add_css_class=lambda *_: None,
            set_wrap=lambda *_: None,
            set_xalign=lambda *_: None,
        ),
    )
    monkeypatch.setattr(
        gp.Gtk,
        "Button",
        lambda **kw: types.SimpleNamespace(
            add_css_class=lambda *_: None, connect=lambda *_: None
        ),
    )
    monkeypatch.setattr(
        gp.Gtk, "ListBoxRow", lambda: types.SimpleNamespace(set_child=lambda *_: None)
    )

    db = types.SimpleNamespace(
        get_profile=lambda pk: None,
        zaps_for_event=lambda goal_id: [
            {"sender": SENDER_PUB, "msat": 150000, "comment": "", "ts": 1780000001}
        ],
    )
    live_cap = next(
        ast.literal_eval(st.value)
        for st in cls.body
        if isinstance(st, ast.Assign)
        and isinstance(st.targets[0], ast.Name)
        and st.targets[0].id == "GOAL_LIVE_CAP"
    )
    page = types.SimpleNamespace(
        db=db,
        list_box=types.SimpleNamespace(append=lambda *_: None, insert=lambda *_: None),
        _row_by_id={},
        _cards={},
        _rows_pooled=0,
        GOAL_LIVE_CAP=live_cap,
    )
    ns["_render_card"](page, _canon_card())
    assert bars == [0.71]  # 150000/210000 -> pct 71 -> non-zero bar fraction

    # The F1 regression guard: the feed-table CALL is gone from the method
    # (AST-based, so explanatory comments never trip it).
    called = {n.attr for n in ast.walk(fns[0]) if isinstance(n, ast.Attribute)}
    assert "zaps_for_event" in called and "get_feed_kind" not in called


# --- opt-in section wiring (spec filter shape + pagination posture) --------


def test_goal_feed_filter_shape():
    filt = goals.goal_feed_filter([A_PUB, "b" * 64], limit=30)
    assert filt == {"kinds": [9041], "authors": [A_PUB, "b" * 64], "limit": 30}
    assert goals.goal_sub_id() == goals.goal_sub_id()  # stable per session


def test_backfill_and_source_are_9041_only():
    filt = backfill_filter("goals", "o" * 64, [1780000000], 20, None)
    assert filt == {"kinds": [9041], "until": 1780000000, "limit": 20}
    src = make_source("goals", None, "o" * 64)
    assert src.accepts({"kind": 9041}) is True
    assert src.accepts({"kind": 1}) is False  # kind-1 never leaks in
    assert src.accepts({"kind": 30023}) is False  # articles never leak in


# --- client opt-in sub (tier-1 ast pattern, mirrors test_longform) ---------


def _client_ns():
    src = open(_CLIENT_PATH, encoding="utf-8").read()
    ns = {"__name__": "gnostr.client", "__package__": "gnostr"}
    exec(compile(ast.parse(src), _CLIENT_PATH, "exec"), ns)
    ns["GLib"] = types.SimpleNamespace(
        idle_add=lambda fn, *a: fn(*a),
        timeout_add=lambda ms, fn, *a: None,
        timeout_add_seconds=lambda s, fn, *a: 1,
        source_remove=lambda t: None,
        get_user_config_dir=lambda: "/tmp/gnostr-test",
    )
    return ns


_NS = _client_ns()


def _client_method(name):
    cls = next(
        n
        for n in ast.parse(open(_CLIENT_PATH, encoding="utf-8").read()).body
        if isinstance(n, ast.ClassDef) and n.name == "NostrClient"
    )
    fns = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name]
    if not fns:
        raise AssertionError(f"{name} not found in NostrClient")
    ns = dict(_NS)
    exec(compile(ast.Module(body=fns, type_ignores=[]), _CLIENT_PATH, "exec"), ns)
    return ns[name]


class _FakeRecRelay:
    def __init__(self, url):
        self.url = url
        self.subs = []
        self.closes = []

    def subscribe(self, sub_id, filters, snapshot=False, exclusive=True):
        self.subs.append((sub_id, filters, snapshot, exclusive))

    def close_sub(self, sub_id):
        self.closes.append(sub_id)


class FakeGoalsClient:
    def __init__(self, n_relays=2):
        urls = [f"wss://r{i}.example" for i in range(n_relays)]
        self.active_relays = {u: _FakeRecRelay(u) for u in urls}
        self._goal_section_subs = set()

    def _read_relays(self):  # legacy posture: all active relays qualify
        return self.active_relays

    open_goal_section = _client_method("open_goal_section")
    close_goal_section = _client_method("close_goal_section")


def test_client_goal_section_req_close():
    c = FakeGoalsClient()
    authors = [A_PUB, "b" * 64]
    c.open_goal_section(authors, limit=30)
    for r in c.active_relays.values():
        assert len(r.subs) == 1
        sub_id, filt, _snap, exclusive = r.subs[0]
        assert sub_id == "nipw1123_goals"
        assert filt == {"kinds": [9041], "authors": authors, "limit": 30}
        assert exclusive is False  # shared relay conn: exclusive sub pattern
    assert c._goal_section_subs == {"nipw1123_goals"}
    # no followed authors -> no REQ (empty-section posture)
    c2 = FakeGoalsClient()
    c2.open_goal_section([])
    assert all(not r.subs for r in c2.active_relays.values())
    # close detaches on every relay that opened it
    c.close_goal_section()
    assert c._goal_section_subs == set()
    for r in c.active_relays.values():
        assert r.closes == ["nipw1123_goals"]


# --- MainWindow opt-in row gate (ast-bound methods on a fake self) ---------


def _main_method(name):
    tree = ast.parse(open(_MAIN_PATH, encoding="utf-8").read())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MainWindow"
    )
    fns = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name]
    if not fns:
        raise AssertionError(f"{name} not found in MainWindow")
    ns = {}
    exec(compile(ast.Module(body=fns, type_ignores=[]), _MAIN_PATH, "exec"), ns)
    return ns[name]


class _FakeGateSidebar:
    def __init__(self):
        self.calls = []

    def set_goals_visible(self, visible):
        self.calls.append(bool(visible))


class _FakeGateDB:
    def __init__(self, following, goals_rows):
        self._following = following
        self._goals = goals_rows

    def get_following_list(self, pubkey):
        return list(self._following)

    def has_kind_from_authors(self, kind, pubkeys):
        assert kind == 9041
        return any(r["pubkey"] in set(pubkeys) for r in self._goals)


class _FakeGateWindow:
    def __init__(self, following, goals_rows):
        self.pub_key = "o" * 64
        self.db = _FakeGateDB(following, goals_rows)
        self.sidebar = _FakeGateSidebar()


def test_goals_row_gate_offline_evidence():
    refresh = _main_method("_refresh_goals_row")
    followed = "f" * 64
    # follows an author that has a stored 9041 -> reveal
    w = _FakeGateWindow([followed], [{"pubkey": followed, "kind": 9041}])
    refresh(w)
    assert w.sidebar.calls == [True]
    # stored 9041s but none from a followed author -> stays hidden
    w = _FakeGateWindow([followed], [{"pubkey": "x" * 64, "kind": 9041}])
    refresh(w)
    assert w.sidebar.calls == [False]
    # follows but no stored 9041 -> hidden (no REQ is made here at all)
    w = _FakeGateWindow([followed], [])
    refresh(w)
    assert w.sidebar.calls == [False]
    # no follows at all -> hidden
    w = _FakeGateWindow([], [{"pubkey": followed, "kind": 9041}])
    refresh(w)
    assert w.sidebar.calls == [False]


def test_goals_first_arrival_reveal_only_followed():
    reveal = _main_method("_reveal_goals_for_author")
    followed = "f" * 64
    w = _FakeGateWindow([followed], [])
    reveal(w, followed)
    assert w.sidebar.calls == [True]
    w2 = _FakeGateWindow([followed], [])
    reveal(w2, "x" * 64)  # non-followed arrival never reveals
    assert w2.sidebar.calls == []


# --- goals_page zap wiring (ast-bound _on_zap + patched start_zap) ---------


def test_goals_page_on_zap_calls_start_zap_verbatim(monkeypatch):
    import gnostr.zaps.ui as zaps_ui

    calls = []
    monkeypatch.setattr(zaps_ui, "start_zap", lambda *a, **kw: calls.append((a, kw)))

    tree = ast.parse(open(_GOALS_PAGE_PATH, encoding="utf-8").read())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "GoalsPage"
    )
    fns = [
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_on_zap"
    ]
    assert fns, "_on_zap not found in GoalsPage"
    ns = {
        "__name__": "gnostr.ui.goals_page",
        "__package__": "gnostr.ui",
        "goals": goals,
    }
    exec(compile(ast.Module(body=fns, type_ignores=[]), _GOALS_PAGE_PATH, "exec"), ns)
    page = types.SimpleNamespace(main_window=types.SimpleNamespace())
    card = _canon_card()
    ns["_on_zap"](page, card)
    assert len(calls) == 1
    (mw, pubkey), kw = calls[0]
    assert pubkey == A_PUB  # recipient: the goal author
    assert kw["event"] == (CANON_ID, 9041)  # e target = goal id, kind
    assert kw["goal_relays"] == CANON_RELAYS  # verbatim, order preserved


# --- ZapFlow goal relays override (byte gate into the payment path) --------


def test_zapflow_goal_override_and_default_flow(monkeypatch):
    from gnostr.zaps.send import ZapFlow

    captured = []

    def fake_fetch(callback, signed_event, lnurl, comment=None, settings=None):
        captured.append(signed_event)
        return {"pr": BOLT11_1000, "successAction": None}

    monkeypatch.setattr("gnostr.zaps.send.fetch_invoice", fake_fetch)

    def make_flow(**over):
        kwargs = dict(
            backend=object(),
            db=None,
            write_relays=lambda: ["wss://wallet-write.example"],
            signer=lambda ev: sign_event(ev, SENDER_SEC),
            sender_pubkey=SENDER_PUB,
            recipient_pubkey=A_PUB,
            event=(CANON_ID, 9041),
            settings=None,
            budget_sats=1_000_000,
        )
        kwargs.update(over)
        return ZapFlow(**kwargs)

    meta = {"callback": "https://lnurl.example/api/v1/lud18"}

    # goal zap: 9734 relays tag == the goal's relays VERBATIM (not wallet)
    flow = make_flow(relays_override=list(CANON_RELAYS))
    prepared = flow.prepare("lnurl1dp68gurn8ghj7", meta, 1000000)
    ev = captured[-1]
    relays = next(t for t in ev["tags"] if t[0] == "relays")
    assert relays == ["relays"] + CANON_RELAYS
    assert verify_event_sig(ev) is True
    assert prepared["bolt11"] == BOLT11_1000

    # non-goal flow byte-identical: no override -> wallet write relays
    flow = make_flow()
    flow.prepare("lnurl1dp68gurn8ghj7", meta, 1000000)
    ev = captured[-1]
    relays = next(t for t in ev["tags"] if t[0] == "relays")
    assert relays == ["relays", "wss://wallet-write.example"]


# --- static wiring scans (house pattern for GObject-class seams) -----------


def test_sidebar_goals_entry_and_gate_helpers():
    src = open(_SIDEBAR_PATH, encoding="utf-8").read()
    assert '("goals", "Goals"' in src  # opt-in section entry
    assert 'self.rows["goals"].set_visible(False)' in src  # hidden by default
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Sidebar"
    )
    fns = [
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "set_goals_visible"
    ]
    assert fns, "set_goals_visible missing from Sidebar"
    ns = {}
    exec(compile(ast.Module(body=fns, type_ignores=[]), _SIDEBAR_PATH, "exec"), ns)
    row = types.SimpleNamespace(visible=None)
    row.set_visible = lambda v: setattr(row, "visible", v)
    ns["set_goals_visible"](types.SimpleNamespace(rows={"goals": row}), True)
    assert row.visible is True


def test_main_wires_goals_gate_to_arrival_contacts_login():
    src = open(_MAIN_PATH, encoding="utf-8").read()
    # live 9041 arrival from a followed author reveals (quote-event hook)
    assert "kind == 9041" in src
    assert "_reveal_goals_for_author" in src
    # contacts update re-evaluates the row from DB evidence
    i = src.find("def on_contacts_updated")
    assert i > 0 and "_refresh_goals_row" in src[i : i + 1600]
    # login-time warm-DB evidence scan
    i = src.find("_refresh_goals_row")
    assert "GLib.idle_add(refresh_goals)" in src
    # goals menu route exists
    assert "show_goals" in src
