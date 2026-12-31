"""Article-goal binding tests (spec nipw2026-1210-article-goals-v1).

Byte-exact bindings to the spec's test vector (computed with gnostr's own
nostr_utils.compute_event_id + BIP-340 signer):
  * fixed key sk=11..11 -> pk=4f35..71aa, created_at=1765382400,
    address 30023:4f35..71aa:gnostr-fund-me
  * build_goal_event + sign reproduces id 4f0c6802e05c...3ca6 and sig
    71efdfca...b2a9 EXACTLY (tag order amount, relays, closed_at, a)
  * parse_goal on the vector: amount_msat=50000000, closed_at=1767225600,
    malformed=False, a == the article address
  * a-tag naming another kind prefix (30009:...) parses but is NEVER
    offered as an article goal (article_address is None)
  * deletion is YakiHonne's exact kind-5 form ["e", goal_id], ["k", "9041"]
  * REQ shape {"kinds":[9041],"#a":[addr]} + client-side a-tag match
    (a relay that accepts-but-ignores #a must not leak other goals)
  * UI never signs: the reader hands the UNSIGNED 9041 to
    client.publish_article_goal (sign-then-gate lives in the client)
"""

import ast
import calendar
import json
import os
import time
import types

import pytest

from gnostr import goals
from gnostr.nostr_utils import compute_event_id, get_public_key, sign_event
from gnostr.zaps.request import verify_event_sig

_HERE = os.path.dirname(__file__)
_CLIENT_PATH = os.path.join(_HERE, "..", "src", "gnostr", "client.py")
_PAGE_PATH = os.path.join(_HERE, "..", "src", "gnostr", "ui", "articles_page.py")
_ZAPS_UI_PATH = os.path.join(_HERE, "..", "src", "gnostr", "zaps", "ui.py")

# --- spec vector (verbatim from nipw2026-1210-article-goals-v1) -------------

SPEC_SK = "11" * 32
SPEC_PK = "4f355bdcb7cc0af728ef3cceb9615d90684bb5b2ca5f859ab0f0b704075871aa"
SPEC_ADDR = f"30023:{SPEC_PK}:gnostr-fund-me"
SPEC_GOAL_ID = "4f0c6802e05c456baedeacf82bda80658a1670fa392e66b61dc42223bc493ca6"
SPEC_GOAL_SIG = (
    "71efdfcabad4c01e3ecf6de9563f80ec1d3b97e3fb2511c022d0c1da64ab9cf1"
    "a2872cf22e06aa8980fcf6c417e1b155ba7d23ce6740ad8f50d4a4862a8db2a9"
)

SPEC_GOAL = {
    "id": SPEC_GOAL_ID,
    "pubkey": SPEC_PK,
    "created_at": 1765382400,
    "kind": 9041,
    "tags": [
        ["amount", "50000000"],
        ["relays", "wss://relay.damus.io", "wss://nos.lol"],
        ["closed_at", "1767225600"],
        ["a", SPEC_ADDR],
    ],
    "content": "Fund gnostr long-form mode",
    "sig": SPEC_GOAL_SIG,
}


def test_spec_vector_keypair():
    assert get_public_key(SPEC_SK) == SPEC_PK


def test_spec_vector_id_and_sig_recompute():
    # a serialization regression changes the recomputed id and fails here
    assert compute_event_id(SPEC_GOAL) == SPEC_GOAL_ID
    assert verify_event_sig(SPEC_GOAL)


def test_spec_vector_parses_per_acceptance():
    card = goals.parse_goal(dict(SPEC_GOAL), now=1766000000)
    assert card is not None
    assert card.amount_msat == 50000000
    assert card.closed_at == 1767225600
    assert card.malformed is False
    assert card.closed is False
    assert card.a == SPEC_ADDR
    assert card.article_address == SPEC_ADDR
    assert card.zappable is True


def test_build_goal_event_reproduces_spec_vector():
    # the composer builder + signer must reproduce the spec event byte-exact:
    # tag order amount, relays, closed_at, a (YakiHonne's exact layout).
    ev = goals.build_goal_event(
        SPEC_PK,
        50000000,
        ["wss://relay.damus.io", "wss://nos.lol"],
        content="Fund gnostr long-form mode",
        closed_at=1767225600,
        a=SPEC_ADDR,
        created_at=1765382400,
    )
    signed = sign_event(ev, SPEC_SK)
    assert signed["id"] == SPEC_GOAL_ID
    assert signed["sig"] == SPEC_GOAL_SIG
    assert signed["tags"] == SPEC_GOAL["tags"]


# --- a-tag semantics ---------------------------------------------------------


def _goal(**over):
    ev = {
        "id": "",
        "pubkey": SPEC_PK,
        "created_at": 1765382400,
        "kind": 9041,
        "tags": [
            ["amount", "210000"],
            ["relays", "wss://relay.damus.io"],
        ],
        "content": "goal",
    }
    ev.update(over)
    return ev


def test_a_tag_other_kind_parsed_never_offered_as_article():
    # spec acceptance: a goal whose a tag names a different kind prefix
    # (e.g. 30009:...) is still parsed but never offered as an article goal.
    addr = f"30009:{SPEC_PK}:badge"
    card = goals.parse_goal(_goal(tags=[*SPEC_GOAL["tags"][0:2], ["a", addr]]))
    assert card is not None
    assert card.malformed is False
    assert card.a == addr
    assert card.article_address is None
    assert card.zappable is True


def test_standalone_goal_no_a_tag_still_works():
    card = goals.parse_goal(_goal())
    assert card.a is None
    assert card.article_address is None
    assert card.zappable is True


def test_build_goal_deletion_yakihamme_form():
    d = goals.build_goal_deletion("c" * 64)
    assert d["kind"] == 5
    assert d["tags"] == [["e", "c" * 64], ["k", "9041"]]
    assert d["content"] == ""


# --- REQ filter + client-side match ------------------------------------------


def test_article_goal_filter_shape():
    assert goals.article_goal_filter(SPEC_ADDR) == {
        "kinds": [9041],
        "#a": [SPEC_ADDR],
        "limit": 10,
    }


def test_article_goal_sub_id_stable_and_distinct():
    a = goals.article_goal_sub_id(SPEC_ADDR)
    assert a == goals.article_goal_sub_id(SPEC_ADDR)
    assert a != goals.article_goal_sub_id(f"30023:{SPEC_PK}:other")
    assert a.startswith("nipw1210_ag_")


def test_event_goal_address():
    assert goals.event_goal_address(SPEC_GOAL) == SPEC_ADDR
    assert goals.event_goal_address(_goal()) == ""
    assert goals.event_goal_address({"kind": 1, "tags": [["a", SPEC_ADDR]]}) == ""
    assert goals.event_goal_address(None) == ""


# --- client wiring (tier-1 ast pattern, mirrors test_goals.py) ---------------


def _client_ns():
    src = open(_CLIENT_PATH, encoding="utf-8").read()
    ns = {"__name__": "gnostr.client", "__package__": "gnostr"}
    exec(compile(ast.parse(src), _CLIENT_PATH, "exec"), ns)
    ns["GLib"] = types.SimpleNamespace(
        idle_add=lambda fn, *a: fn(*a),
        timeout_add=lambda ms, fn, *a: None,
        timeout_add_seconds=lambda s, fn, *a: None,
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


class _Card:
    def __init__(self, address=SPEC_ADDR, pubkey=SPEC_PK, ev_id="b" * 64):
        self.address = address
        self.pubkey = pubkey
        self.id = ev_id


class FakeFetchClient:
    def __init__(self, relays=("wss://r1.example", "wss://r2.example")):
        self._longform_fetches = {}
        self._relays = {u: object() for u in relays}
        self.requests = []
        self.settled = []

    def _read_relays(self):
        return self._relays

    def request_once(self, sub_id, filt):
        self.requests.append((sub_id, filt))

    def _arm_longform_timeout(self, sub_id):
        pass

    def _settle_longform_fetch(self, sub_id):
        self.settled.append(sub_id)

    fetch_article_goals = _client_method("fetch_article_goals")
    _longform_note = _client_method("_longform_note")
    publish_article_goal = _client_method("publish_article_goal")
    delete_article_goal = _client_method("delete_article_goal")
    _goal_write_relays = _client_method("_goal_write_relays")


def test_fetch_article_goals_req_shape_and_join():
    c = FakeFetchClient()
    calls = []
    c.fetch_article_goals(_Card(), lambda evs, meta: calls.append(evs))
    assert len(c.requests) == 1
    sub_id, filt = c.requests[0]
    assert sub_id == goals.article_goal_sub_id(SPEC_ADDR)
    assert filt == {"kinds": [9041], "#a": [SPEC_ADDR], "limit": 10}
    # concurrent call for the same address JOINS (no second REQ)
    c.fetch_article_goals(_Card(), lambda evs, meta: calls.append(evs))
    assert len(c.requests) == 1
    st = c._longform_fetches[sub_id]
    assert len(st["callbacks"]) == 2
    assert st["kind"] == "goals" and st["address"] == SPEC_ADDR


def test_fetch_article_goals_empty_address_settles_immediately():
    c = FakeFetchClient()
    got = []
    c.fetch_article_goals(_Card(address=""), lambda evs, meta: got.append(evs))
    assert got == [[]]
    assert c.requests == []


def test_longform_note_client_side_a_tag_match_blocks_leaks():
    # a relay that accepts-but-ignores the #a filter must not leak other
    # goals into this article's view
    c = FakeFetchClient()
    sub_id = goals.article_goal_sub_id(SPEC_ADDR)
    st = {
        "kind": "goals",
        "address": SPEC_ADDR,
        "active_sub": sub_id,
        "phase": "primary",
        "relay_count": 2,
        "phase_seen": set(),
        "events": [],
        "event_ids": set(),
        "callbacks": [],
        "settled": False,
    }
    c._longform_fetches[sub_id] = st
    c._longform_note(dict(SPEC_GOAL), "wss://r1.example")
    assert [e["id"] for e in st["events"]] == [SPEC_GOAL_ID]
    # duplicate echo ignored
    c._longform_note(dict(SPEC_GOAL), "wss://r2.example")
    assert len(st["events"]) == 1
    # goal for a DIFFERENT article: rejected client-side
    other = dict(SPEC_GOAL, id="d" * 64, tags=[["a", f"30023:{SPEC_PK}:other"]])
    c._longform_note(other, "wss://r1.example")
    # goal with no a tag at all: rejected
    c._longform_note(_goal(id="e" * 64), "wss://r1.example")
    assert len(st["events"]) == 1


class FakePubClient:
    def __init__(self, write_relays=("wss://write.example",)):
        self._write = set(write_relays)
        self.published = []

    def _goal_write_relays(self):
        return set(self._write)

    def _sign(self, ev):
        # mirrors the real signing funnel: _sign fills a missing pubkey
        # from my_pubkey (build_goal_deletion ships without one)
        return sign_event({**ev, "pubkey": SPEC_PK}, SPEC_SK)

    def _publish_comment_targets(self, signed, targets, label):
        self.published.append((signed, set(targets), label))
        return True

    publish_article_goal = _client_method("publish_article_goal")
    delete_article_goal = _client_method("delete_article_goal")


def test_publish_article_goal_signs_then_fans_write_union_goal_relays():
    c = FakePubClient()
    template = goals.build_goal_event(
        SPEC_PK,
        1000000,
        ["wss://goal.example/", "wss://nos.lol"],
        a=SPEC_ADDR,
    )
    assert c.publish_article_goal(template) is True
    assert len(c.published) == 1
    signed, targets, _label = c.published[0]
    assert signed["kind"] == 9041
    assert verify_event_sig(signed)  # what went on the wire is signed
    # goal relays copied verbatim minus trailing slash (client normalize),
    # union the author's write relays
    assert targets == {
        "wss://write.example",
        "wss://goal.example",
        "wss://nos.lol",
    }


def test_publish_article_goal_no_targets_refuses():
    c = FakePubClient(write_relays=())
    template = goals.build_goal_event(SPEC_PK, 1000000, [], a=SPEC_ADDR)
    assert c.publish_article_goal(template) is False
    assert c.published == []


def test_delete_article_goal_kind5_on_wire():
    c = FakePubClient()
    assert c.delete_article_goal("a" * 64, goal_relays=("wss://goal.example",))
    signed, targets, _label = c.published[0]
    assert signed["kind"] == 5
    assert isinstance(signed.get("created_at"), int) and signed["created_at"] > 0
    assert signed["tags"] == [["e", "a" * 64], ["k", "9041"]]
    assert verify_event_sig(signed)
    assert "wss://goal.example" in targets


# --- reader UI wiring (ast-bound methods on a fake self) ---------------------


class _Widget:
    def __init__(self, label=""):
        self.label = label
        self.css = []
        self.handlers = {}
        self.props = {}
        self._box = None

    def add_css_class(self, c):
        self.css.append(c)

    def connect(self, sig, fn):
        self.handlers[sig] = fn

    def get_next_sibling(self):
        if self._box is None or self not in self._box.children:
            return None
        i = self._box.children.index(self)
        return self._box.children[i + 1] if i + 1 < len(self._box.children) else None

    def __getattr__(self, name):
        if name.startswith("set_"):

            def _s(v):
                self.props[name] = v

            return _s
        raise AttributeError(name)


class _Box(_Widget):
    def __init__(self):
        super().__init__()
        self.children = []

    def append(self, w):
        w._box = self
        self.children.append(w)

    def remove(self, w):
        if w in self.children:
            self.children.remove(w)
            w._box = None

    def get_first_child(self):
        return self.children[0] if self.children else None


class _LevelBar(_Widget):
    pass


_FakeGtk = types.SimpleNamespace(
    Box=_Box,
    Button=lambda label="": _Widget(label),
    Label=lambda label="": _Widget(label),
    LevelBar=_LevelBar,
    Align=types.SimpleNamespace(START=0),
)


def _page_method(name):
    cls = next(
        n
        for n in ast.parse(open(_PAGE_PATH, encoding="utf-8").read()).body
        if isinstance(n, ast.ClassDef) and n.name == "ArticleReaderPage"
    )
    fns = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name]
    if not fns:
        raise AssertionError(f"{name} not found in ArticleReaderPage")
    ns = {"goals": goals, "time": time, "Gtk": _FakeGtk}
    exec(compile(ast.Module(body=fns, type_ignores=[]), _PAGE_PATH, "exec"), ns)
    return ns[name]


class FakeReader:
    _on_goals_done = _page_method("_on_goals_done")
    _render_goal_affordance = _page_method("_render_goal_affordance")
    _render_goal_progress = _page_method("_render_goal_progress")
    _clear_goal_box = _page_method("_clear_goal_box")
    _create_goal = _page_method("_create_goal")
    _on_goal_remove = _page_method("_on_goal_remove")

    def _on_goal_add(self, *_):
        # opens ArticleGoalDialog in the real page (GObject seam); the
        # dialog's validation is tested separately below
        self.add_clicked = getattr(self, "add_clicked", 0) + 1

    def __init__(self, pub_key=SPEC_PK, rows=(), client=None):
        self.card = _Card()
        self.main_window = types.SimpleNamespace(pub_key=pub_key)
        self.db = types.SimpleNamespace(zaps_for_event=lambda gid: list(rows))
        self.client = client
        self.goal_box = _Box()
        self._goal_card = None


class FakeReaderClient:
    def __init__(self):
        self.goals_published = []
        self.goals_deleted = []

    def _goal_write_relays(self):
        return {"wss://write.example"}

    def publish_article_goal(self, event):
        self.goals_published.append(event)
        return True

    def delete_article_goal(self, goal_id, goal_relays=()):
        self.goals_deleted.append((goal_id, tuple(goal_relays)))
        return True


def _labels(box):
    return [w.label for w in box.children if w.label]


def _buttons(box):
    return [w for w in box.children if "suggested-action" in w.css or "flat" in w.css]


def test_on_goals_done_newest_matching_goal_wins():
    r = FakeReader()
    older = goals.build_goal_event(
        SPEC_PK, 1000, ["wss://r.example"], a=SPEC_ADDR, created_at=100
    )
    newer = goals.build_goal_event(
        SPEC_PK, 2000, ["wss://r.example"], a=SPEC_ADDR, created_at=200
    )
    foreign = goals.build_goal_event(
        SPEC_PK, 9000, ["wss://r.example"], a=f"30023:{SPEC_PK}:other", created_at=300
    )
    r._on_goals_done([foreign, older, newer], {})
    assert r._goal_card is not None
    assert r._goal_card.created_at == 200
    assert r._goal_card.amount_msat == 2000


def test_on_goals_done_empty_reveals_add_button_for_author():
    r = FakeReader()
    r._on_goals_done([], {})
    assert r._goal_card is None
    assert "Add funding goal" in _labels(r.goal_box)
    assert r.goal_box.props.get("set_visible") is True


def test_goal_affordance_hidden_for_non_author_without_goal():
    r = FakeReader(pub_key="f" * 64)
    r._on_goals_done([], {})
    assert r.goal_box.children == []
    assert r.goal_box.props.get("set_visible") is not True


def test_progress_card_verified_rows_bar_and_supporters():
    rows = [
        {"msat": 121000, "ts": 1766000000, "sender": "a" * 64},
        {"msat": 5000, "ts": 1766000001, "sender": "b" * 64},
        {"msat": 0, "ts": 1766000002, "sender": "c" * 64},  # skipped
    ]
    r = FakeReader(rows=rows)
    card = goals.parse_goal(dict(SPEC_GOAL), now=1766000000)
    r._render_goal_affordance(card)
    bars = [w for w in r.goal_box.children if isinstance(w, _LevelBar)]
    assert len(bars) == 1
    assert bars[0].props["set_max_value"] == 50000000
    assert bars[0].props["set_value"] == 126000  # 0-msat row skipped
    text = " | ".join(_labels(r.goal_box))
    assert "126 / 50,000 sats" in text
    assert "2 supporters" in text
    assert "ends 2026-01-01" in text  # closed_at 1767225600
    # author sees Remove, not Add
    assert "Remove goal" in _labels(r.goal_box)
    assert "Add funding goal" not in _labels(r.goal_box)


def test_progress_card_kill_switch_hides_bar(monkeypatch):
    monkeypatch.setenv("GNOSTR_GOALS_TALLY", "0")
    r = FakeReader(rows=[{"msat": 121000, "ts": 1, "sender": "a" * 64}])
    card = goals.parse_goal(dict(SPEC_GOAL), now=1766000000)
    r._render_goal_affordance(card)
    assert not [w for w in r.goal_box.children if isinstance(w, _LevelBar)]


def test_create_goal_hands_unsigned_9041_to_client(monkeypatch):
    # UI never signs: the template reaching publish_article_goal carries
    # the a-tag = this article's address and NO sig (sign-then-gate is the
    # client's job).
    monkeypatch.delenv("GNOSTR_GOALS_TALLY", raising=False)
    c = FakeReaderClient()
    r = FakeReader(client=c)
    assert r._create_goal(21000, 1798675200) is True
    assert len(c.goals_published) == 1
    ev = c.goals_published[0]
    assert ev["kind"] == 9041
    assert "sig" not in ev and "id" not in ev
    assert ["a", SPEC_ADDR] in ev["tags"]
    assert ["amount", "21000000"] in ev["tags"]
    assert ["closed_at", "1798675200"] in ev["tags"]
    assert ["relays", "wss://write.example"] in ev["tags"]
    # optimistic render: the author now sees the goal affordance
    assert r._goal_card is not None and r._goal_card.article_address == SPEC_ADDR


def test_on_goal_remove_delegates_and_clears():
    c = FakeReaderClient()
    r = FakeReader(client=c)
    card = goals.parse_goal(dict(SPEC_GOAL), now=1766000000)
    r._render_goal_affordance(card)
    r._on_goal_remove(None)
    assert c.goals_deleted == [(SPEC_GOAL_ID, card.goal_relays)]
    assert r._goal_card is None


# --- ArticleGoalDialog validation (ast-bound on a fake self) -----------------


def _dialog_method(name):
    cls = next(
        n
        for n in ast.parse(open(_ZAPS_UI_PATH, encoding="utf-8").read()).body
        if isinstance(n, ast.ClassDef) and n.name == "ArticleGoalDialog"
    )
    fns = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name]
    if not fns:
        raise AssertionError(f"{name} not found in ArticleGoalDialog")
    ns = {"calendar": calendar, "time": time}
    exec(compile(ast.Module(body=fns, type_ignores=[]), _ZAPS_UI_PATH, "exec"), ns)
    return ns[name]


class FakeDialog:
    _on_create_clicked = _dialog_method("_on_create_clicked")

    def __init__(self, amount_text, date_text, on_create):
        self.amount_row = types.SimpleNamespace(get_text=lambda: amount_text)
        self.date_row = types.SimpleNamespace(get_text=lambda: date_text)
        self.errors = []
        self.closed = False
        outer = self

        self.error_label = types.SimpleNamespace(
            set_text=lambda t: outer.errors.append(t)
        )
        self._on_create = on_create

    def close(self):
        self.closed = True


def test_dialog_rejects_blank_and_zero_amount():
    for raw in ("", "0", "abc"):
        d = FakeDialog(raw, "", lambda s, c: pytest.fail("must not fire"))
        d._on_create_clicked(None)
        assert d.errors == ["Enter the goal amount in sats."]
        assert d.closed is False


def test_dialog_parses_sats_commas_and_end_date():
    got = []
    d = FakeDialog("1,000", "2026-12-31", lambda s, c: got.append((s, c)) or True)
    d._on_create_clicked(None)
    assert got == [(1000, 1798675200)]
    assert d.closed is True


def test_dialog_optional_date_and_bad_date():
    got = []
    d = FakeDialog("500", "", lambda s, c: got.append((s, c)) or True)
    d._on_create_clicked(None)
    assert got == [(500, None)]

    d2 = FakeDialog("500", "tomorrow", lambda s, c: True)
    d2._on_create_clicked(None)
    assert d2.errors == ["End date must look like 2026-12-31."]
    assert d2.closed is False


def test_dialog_stays_open_when_publish_fails():
    d = FakeDialog("500", "", lambda s, c: False)
    d._on_create_clicked(None)
    # the handler clears the error line first, then reports the failure
    assert d.errors[-1] == "Could not publish the goal."
    assert d.closed is False


# --- static wiring guards (house pattern for GObject-class seams) ------------


def test_client_routes_9041_into_longform_note():
    src = open(_CLIENT_PATH, encoding="utf-8").read()
    # 30023 joined the tuple with longform authorship (My Posts / Tracked
    # one-shot fetches capture articles through the same fan-in) — 9041
    # routing itself is unchanged.
    assert "if kind in (1111, 31234, 30024, 9041, 30023)" in src


def test_articles_page_never_signs():
    src = open(_PAGE_PATH, encoding="utf-8").read()
    assert "sign_event(" not in src
    assert "._sign(" not in src


def test_articles_page_goal_wiring_present():
    src = open(_PAGE_PATH, encoding="utf-8").read()
    for needle in (
        "fetch_article_goals",
        "Gtk.LevelBar",
        "Add funding goal",
        "Remove goal",
        "publish_article_goal",
        "delete_article_goal",
        "zaps_for_event",
    ):
        assert needle in src, needle


def test_tally_flag_defaults_on(monkeypatch):
    monkeypatch.delenv("GNOSTR_GOALS_TALLY", raising=False)
    assert goals.tally_enabled() is True
    monkeypatch.setenv("GNOSTR_GOALS_TALLY", "off")
    assert goals.tally_enabled() is False
