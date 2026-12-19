"""GNOSTR-RELAY-ROLES: search role + NIP-65 markers + NIP-50 search routing.

Tier-1 coverage of the card's acceptance criteria:
- kind-10002 fixture test: relay10002_tags emits NIP-65 read/write markers
  per user roles (search is a LOCAL flag, never a marker; a search-only
  relay is never advertised), and parse_10002_tags reads markers back.
- search query hits ONLY search-role relays (fake relays record REQs).
- role toggles persist across restart (set_relay_roles -> save_config ->
  fresh client load_config).
- results fan-in: dedup across search relays, newest-first, emitted exactly
  once on note-search-results (all-EOSE or timeout), watchers cleaned up.
- own kind-10002 ingest merges marker roles; peer lists land in the
  _peer_relay_roles store (newest wins) for the future outbox card.
- Settings UI (AST source scans, house pattern): Search switch in the
  expander, opt-in seed rows, NIP-11 NIP-50 warning, SearchDialog routing
  and the 'no search relays configured' hint.

Client methods are ast-extracted onto the shared FakeClient harness from
test_relay_roles_client.py (conftest mocks gi, so the real class is a Mock).
"""

import ast
import json
import os

import gnostr  # real package; carries the relay_entries attribute
from gnostr import relay_entries as re_

from test_relay_roles_client import (
    BOTH_R,
    DM_R,
    READ_R,
    WRITE_R,
    FakeClient,
    _client_with_entries,
    _persisted,
)

_SRC = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
)
_DIALOGS = os.path.join(_SRC, "gnostr", "dialogs.py")

SEARCH_R = "wss://search.example"
SEARCH2_R = "wss://search2.example"
PARK_SRCH = "wss://search-parked.example"


# ---------------------------------------------------------------------------
# model: search role in relay_entries
# ---------------------------------------------------------------------------


def test_normalize_roles_accepts_search():
    assert re_.normalize_roles(["search", "read"]) == ["read", "search"]
    assert "search" in re_.RELAY_ROLES


def test_default_search_relays_are_the_two_opt_in_seeds():
    assert re_.DEFAULT_SEARCH_RELAYS == [
        "wss://relay.ditto.pub",
        "wss://search.nos.today",
    ]


def test_urls_for_role_filters_enabled_and_parked():
    entries = re_.normalize_entries(
        [
            {"url": SEARCH_R, "roles": ["search"]},
            {"url": PARK_SRCH, "roles": ["search"], "enabled": False},
            {"url": BOTH_R, "roles": ["read", "write"]},
        ]
    )
    assert re_.urls_for_role(entries, "search") == [SEARCH_R]


# -- kind-10002 fixture test (acceptance: correct markers) --------------------


def test_relay10002_tags_search_is_never_a_marker():
    entries = re_.normalize_entries(
        [
            {"url": BOTH_R, "roles": ["read", "write", "search"]},
            {"url": READ_R, "roles": ["read", "search"]},
            {"url": WRITE_R, "roles": ["write"]},
            {"url": SEARCH_R, "roles": ["search"]},  # search-only: omitted
        ]
    )
    assert re_.relay10002_tags(entries) == [
        ["r", BOTH_R],  # read+write -> bare
        ["r", READ_R, "read"],
        ["r", WRITE_R, "write"],
    ]


def test_parse_10002_tags_markers():
    tags = [
        ["r", BOTH_R],  # no marker -> read+write (NIP-65)
        ["r", READ_R, "read"],
        ["r", WRITE_R, "write"],
        ["r", READ_R, "write"],  # same url twice -> union
        ["r", "http://not-ws.example", "read"],  # skipped
        ["p", WRITE_R],  # non-r tag ignored
        ["r"],  # malformed ignored
        ["r", "wss://odd.example", "bogus"],  # unknown marker -> both
    ]
    out = re_.parse_10002_tags(tags)
    assert {e["url"]: e["roles"] for e in out} == {
        BOTH_R: ["read", "write"],
        READ_R: ["read", "write"],
        WRITE_R: ["write"],
        "wss://odd.example": ["read", "write"],
    }
    assert all(e["enabled"] is True for e in out)


def test_10002_marker_roundtrip():
    """publish -> parse -> publish is stable for the NIP-65 half."""
    entries = re_.normalize_entries(
        [
            {"url": BOTH_R, "roles": ["read", "write"]},
            {"url": READ_R, "roles": ["read"]},
            {"url": WRITE_R, "roles": ["write"]},
        ]
    )
    tags = re_.relay10002_tags(entries)
    assert re_.relay10002_tags(re_.parse_10002_tags(tags)) == tags


def test_coerce_items_and_merge_imported_keeps_parsed_roles():
    parsed = re_.parse_10002_tags([["r", "wss://new.example", "read"]])
    entries = re_.normalize_entries([{"url": BOTH_R, "roles": ["read", "write"]}])
    added = re_.merge_imported(entries, parsed)
    assert added == ["wss://new.example"]
    assert re_.entry_for(entries, "wss://new.example")["roles"] == ["read"]
    # plain urls land on the default pair (coerce normalizes them)
    assert re_.coerce_items(["wss://plain.example"]) == [
        {"url": "wss://plain.example", "roles": ["read", "write"], "enabled": True}
    ]


# ---------------------------------------------------------------------------
# client: NIP-50 search routing (fake relays record REQs)
# ---------------------------------------------------------------------------


class FakeSearchRelay:
    """Records REQs AND watch_sub registrations (the NIP-50 collector seam)."""

    def __init__(self, url):
        self.url = url
        self.requests = []  # (sub_id, filters, snapshot)
        self._sub_watch = {}

    def subscribe(self, sub_id, filters, snapshot=False, exclusive=True):
        self.requests.append((sub_id, filters, snapshot))

    def watch_sub(self, sub_id, cb):
        self._sub_watch[sub_id] = cb


def _search_client():
    entries = re_.normalize_entries(
        [
            {"url": BOTH_R, "roles": ["read", "write"]},
            {"url": DM_R, "roles": ["dm"]},
            {"url": SEARCH_R, "roles": ["search"]},
            {"url": SEARCH2_R, "roles": ["read", "search"]},
            {"url": PARK_SRCH, "roles": ["search"], "enabled": False},
        ]
    )
    c = FakeClient(entries=entries)
    for u in (BOTH_R, DM_R, SEARCH_R, SEARCH2_R):
        c.active_relays[u] = FakeSearchRelay(u)
    return c


def _note(i, created_at):
    return {
        "id": f"{i:064x}",
        "pubkey": "a" * 64,
        "created_at": created_at,
        "kind": 1,
        "tags": [],
        "content": f"note {i}",
    }


def test_search_text_routes_only_to_search_relays():
    c = _search_client()
    qid = c.search_text("bitcoin")
    assert qid == 1
    for u in (BOTH_R, DM_R):
        assert c.active_relays[u].requests == []  # strict: no pool fallback
    for u in (SEARCH_R, SEARCH2_R):
        reqs = c.active_relays[u].requests
        assert len(reqs) == 1
        sub_id, filters, snapshot = reqs[0]
        # GNOSTR-SEARCH2 §2.2: deterministic gsearch sub_id (query|chips hash)
        assert sub_id.startswith("gsearch:") and sub_id.endswith(":p1")
        assert sub_id == c._search_pending[qid]["sub_id"]
        assert filters == {"kinds": [1], "limit": 30, "search": "bitcoin"}
        assert snapshot is True  # auto-close on EOSE


def test_search_text_none_without_search_relays_or_query():
    c = _client_with_entries()  # no search-role entries at all
    assert c.search_text("hello") is None
    assert all(r.requests == [] for r in c.active_relays.values())
    c2 = _search_client()
    assert c2.search_text("   ") is None
    assert c2.search_text(None) is None


def test_parked_search_relay_never_queried():
    c = _search_client()
    c.search_text("x")
    assert PARK_SRCH not in c.active_relays  # never connected, never queried


def test_search_results_dedup_newest_first_emitted_once():
    c = _search_client()
    qid = c.search_text("note")  # §5.2 verification keeps content with 'note'
    sub_id = c._search_pending[qid]["sub_id"]
    cb1 = c.active_relays[SEARCH_R]._sub_watch[sub_id]
    cb2 = c.active_relays[SEARCH2_R]._sub_watch[sub_id]
    old, new = _note(1, 100), _note(2, 200)
    cb1(old)
    cb1(new)
    cb2(dict(old))  # same event from the second relay -> dedup
    cb2({"kind": 1, "content": "no id"})  # malformed: ignored
    assert not any(e[0] == "note-search-results" for e in c.emitted)
    # first EOSE: one relay still outstanding -> no result yet
    c._search_eose(sub_id)
    assert not any(e[0] == "note-search-results" for e in c.emitted)
    c._search_eose(sub_id)  # all search relays echoed -> settle
    hits = [e for e in c.emitted if e[0] == "note-search-results"]
    assert len(hits) == 1
    assert hits[0][1] == str(qid)
    events = json.loads(hits[0][2])
    assert [e["id"] for e in events] == [new["id"], old["id"]]  # newest first
    # watchers self-cleaned on both relays
    assert c.active_relays[SEARCH_R]._sub_watch == {}
    assert c.active_relays[SEARCH2_R]._sub_watch == {}
    # timeout after settle is a no-op (exactly-once)
    assert c._finish_search(qid) is False
    assert len([e for e in c.emitted if e[0] == "note-search-results"]) == 1


def test_search_timeout_path_emits_partial():
    c = _search_client()
    qid = c.search_text("note")
    sub_id = c._search_pending[qid]["sub_id"]
    c.active_relays[SEARCH_R]._sub_watch[sub_id](_note(7, 5))
    # wall-clock cap fires with only one relay answered
    assert c._finish_search(qid) is False
    hits = [e for e in c.emitted if e[0] == "note-search-results"]
    assert len(hits) == 1
    assert [e["id"] for e in json.loads(hits[0][2])] == [f"{7:064x}"]


def test_search_eose_ignores_foreign_subs():
    c = _search_client()
    c._search_eose("feed_1")  # not a search sub
    c._search_eose("search_x")  # non-numeric tail
    c._search_eose("search_99")  # unknown query
    assert not any(e[0] == "note-search-results" for e in c.emitted)


# -- role persistence across restart (acceptance) ------------------------------


def test_search_role_toggle_persists_across_restart():
    c = _search_client()
    assert c.set_relay_roles(BOTH_R, ["read", "write", "search"]) is True
    assert _persisted(c)  # config written
    # fresh client, same config file = app restart: load_config reads the
    # payload, then the account bind swaps in the per-account bucket (the
    # real login flow order, spec nipw-accounts-v1 §2)
    c2 = FakeClient()
    c2.config_file = c.config_file
    c2.load_config()
    c2._apply_account_config(c.my_pubkey)
    assert re_.entry_for(c2.relay_entries, BOTH_R)["roles"] == [
        "read",
        "write",
        "search",
    ]
    # and the restarted client routes search to the newly opted-in relay
    c2.active_relays[BOTH_R] = FakeSearchRelay(BOTH_R)
    qid = c2.search_text("again")
    assert qid is not None
    assert c2.active_relays[BOTH_R].requests  # got the REQ


def test_add_relay_entry_with_search_role_only():
    c = _search_client()
    assert c.add_relay_entry("wss://seed.example", roles=["search"]) is True
    entry = re_.entry_for(c.relay_entries, "wss://seed.example")
    assert entry["roles"] == ["search"]
    assert "wss://seed.example" in c.connected


# -- kind-10002 ingest (own merge + peer store) --------------------------------


def test_own_10002_ingest_merges_marker_roles():
    c = _search_client()
    parsed = re_.parse_10002_tags(
        [["r", "wss://peer-listed.example", "read"], ["r", BOTH_R, "write"]]
    )
    c._merge_relays(parsed)
    assert re_.entry_for(c.relay_entries, "wss://peer-listed.example")["roles"] == [
        "read"
    ]
    # existing entry keeps its own roles (local config wins)
    assert re_.entry_for(c.relay_entries, BOTH_R)["roles"] == ["read", "write"]


def test_peer_10002_store_newest_wins():
    c = _search_client()
    entries = re_.parse_10002_tags([["r", READ_R, "read"]])
    c._store_peer_relay_list("p" * 64, entries, 100)
    assert c.get_peer_relay_roles("p" * 64) == {READ_R: ["read"]}
    # older event must not clobber the newer list
    c._store_peer_relay_list(
        "p" * 64, re_.parse_10002_tags([["r", WRITE_R, "write"]]), 50
    )
    assert c.get_peer_relay_roles("p" * 64) == {READ_R: ["read"]}
    # newer replaces
    c._store_peer_relay_list("p" * 64, re_.parse_10002_tags([["r", WRITE_R]]), 200)
    assert c.get_peer_relay_roles("p" * 64) == {WRITE_R: ["read", "write"]}
    assert c.get_peer_relay_roles("u" * 64) is None


# -- NIP-11 capability helper ---------------------------------------------------


def test_nip11_supports_nip50():
    from gnostr import groups

    assert groups.nip11_supports_nip50({"supported_nips": [0, 11, 50]}) is True
    assert groups.nip11_supports_nip50({"supported_nips": [0, 11]}) is False
    assert groups.nip11_supports_nip50(None) is False


# ---------------------------------------------------------------------------
# Settings + Search UI (AST source scans — gi is mocked in tier-1)
# ---------------------------------------------------------------------------


def _dialogs_class(name):
    tree = ast.parse(open(_DIALOGS, encoding="utf-8").read())
    return next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name)


def _method_src(cls_name, method):
    cls = _dialogs_class(cls_name)
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method
    )
    return ast.unparse(fn)


def test_relay_row_has_search_switch():
    src = _method_src("RelayPreferencesWindow", "_build_relay_row")
    assert "'search'" in src
    assert "Search" in src


def test_role_summary_includes_search():
    src = _method_src("RelayPreferencesWindow", "_role_summary")
    fn = ast.parse(src).body[0]
    fn.decorator_list = []  # @staticmethod object has no __globals__
    ns = {}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), _DIALOGS, "exec"), ns)
    rs = ns["_role_summary"]  # decorators cleared -> plain function
    assert rs(["read", "search"]) == "Read · Search"
    assert rs(["search"]) == "Search"


def test_seed_rows_are_opt_in_only():
    src = _method_src("RelayPreferencesWindow", "_on_add_search_seed")
    assert "add_relay_entry" in src
    assert "roles=['search']" in src  # ast.unparse normalizes quotes
    # the seeds live in their own group and are NEVER auto-added: the only
    # production reference to DEFAULT_SEARCH_RELAYS outside relay_entries.py
    # is the seed-row refresher itself.
    dialogs_src = open(_DIALOGS).read()
    assert dialogs_src.count("DEFAULT_SEARCH_RELAYS") == 1
    client_src = open(os.path.join(_SRC, "gnostr", "client.py")).read()
    assert "DEFAULT_SEARCH_RELAYS" not in client_src


def test_nip50_warning_uses_nip11_cache():
    src = _method_src("RelayPreferencesWindow", "_fill_nip50")
    assert "peek_nip11" in src
    assert "nip11_supports_nip50" in src
    assert "NOT advertised" in src
    # hidden for relays without the search role (no noise)
    assert "set_visible(False)" in src


def test_search_dialog_routes_text_queries():
    src = _method_src("SearchDialog", "on_search")
    assert "resolve_profile_identifier" in src  # identifiers still jump
    assert "search_text" in src  # everything else is a NIP-50 query
    assert "No search relays configured" in src  # graceful empty hint
    results = _method_src("SearchDialog", "_on_search_results")
    assert "_active_qid" in results  # stale-query guard


# ---------------------------------------------------------------------------
# Regression (2026-12-18): the on_msg EVENT path calls self._consume_watch,
# but the method definition was lost when the branch was rebased — every
# EVENT raised AttributeError, dropped the feed and spammed tracebacks.
# The fakes never exercised the real seam, so pin it directly.
# ---------------------------------------------------------------------------


def _relay_method(name):
    src = open(_CLIENT_PATH_FOR_ROLES, encoding="utf-8").read()
    cls = next(
        n
        for n in ast.parse(src).body
        if isinstance(n, ast.ClassDef) and n.name == "NostrRelay"
    )
    fn = next(
        (n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name),
        None,
    )
    if fn is None:
        return None
    ns = {"traceback": __import__("traceback")}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "<relay>", "exec"), ns)
    return ns[name]


_CLIENT_PATH_FOR_ROLES = os.path.join(_SRC, "gnostr", "client.py")


def test_consume_watch_method_exists():
    # The call site in on_msg must have a definition to bind to — an
    # AttributeError here kills every EVENT on every connection.
    assert _relay_method("_consume_watch") is not None


def test_consume_watch_contract():
    import types

    fn = _relay_method("_consume_watch")
    seen = []
    self = types.SimpleNamespace(url="wss://x.example", _sub_watch={"s1": seen.append})
    ev = {"id": "abc"}
    # unconsumed: unknown sub -> False (event takes the normal on_event route)
    assert fn(self, "other", ev) is False
    assert seen == []
    # consumed: watched sub -> True and the collector got the event
    assert fn(self, "s1", ev) is True
    assert seen == [ev]


def test_consume_watch_collector_error_does_not_propagate():
    import types

    def boom(_ev):
        raise RuntimeError("collector exploded")

    fn = _relay_method("_consume_watch")
    self = types.SimpleNamespace(url="wss://x.example", _sub_watch={"s1": boom})
    assert fn(self, "s1", {"id": "abc"}) is True  # consumed, logged, not fatal


def test_consume_watch_missing_attr_guard():
    import types

    fn = _relay_method("_consume_watch")
    # ast-extracted fakes in older suites may lack _sub_watch entirely
    assert fn(types.SimpleNamespace(url="wss://x.example"), "s1", {}) is False
