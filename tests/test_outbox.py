"""GNOSTR-OUTBOX: NIP-65 outbox read model tests (resolve author -> write
relays; follows-feed socket budget; settings toggle).

Tier-1: the real NostrClient methods are ast-extracted from client.py and
bound to a lightweight FakeClient (house pattern — conftest mocks gi, so
the imported class is unusable). Covers the acceptance criteria:

- resolver unit tests on fixture 10002s (read-only / write-only / mixed
  markers) via the REAL relay_entries.parse_10002_tags + outbox
  write_relays_from_roles
- resolve flow: REQ to read relays + fallback indexers, settle on the
  ingested 10002, TTL cache hit (no re-REQ), waiter joining, timeout as
  the negative (never cached), transient indexers closed on settle
- peer-10002 short-circuit: an already-observed 10002 resolves with zero
  network
- fetch_profile demonstrably targets the author's write relays ONLY
  (fake-relay assertion), on-demand connection, flat fan-out unchanged
  with the toggle OFF
- following-feed fan-out budget: 200-author synthetic follow list over a
  50-relay pool -> <= FOLLOW_FANOUT_CAP distinct relays; every author
  covered; unresolved authors ride the general read set
- subscribe_following: OFF = the old flat REQ; ON = per-relay author
  subsets inside the budget + warm-up REQs
- outbox-mode toggle: gschema default false, hard fallback, fake-settings
  round-trip, Mock-gi reads fall back (outbox never ON by accident)
- source guards: _handle_event's 10002 branch feeds the outbox cache;
  dialogs builds + persists the toggle; main.switch_feed routes the
  following feed through subscribe_following

GLib stub must be installed AFTER exec(client.py) — client.py's own
`from gi.repository import GLib` rebinds the name to conftest's Mock.
"""

import ast
import os
import re
import time
import types
from unittest.mock import MagicMock

import gnostr  # real package; carries the relay_entries + outbox attributes

_ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
_CLIENT_PATH = os.path.join(_ROOT, "src", "gnostr", "client.py")
_MAIN_PATH = os.path.join(_ROOT, "src", "gnostr", "main.py")
_DIALOGS_PATH = os.path.join(_ROOT, "src", "gnostr", "dialogs.py")
_GSCHEMA_PATH = os.path.join(_ROOT, "data", "tech.livingonlinux.gnostr.gschema.xml")

READ_R = "wss://read.example"
WRITE_R = "wss://write.example"
OTHER_W = "wss://other-write.example"
INDEX1, INDEX2 = gnostr.outbox.FALLBACK_INDEXERS
PEER = "79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"
PEER2 = "a" * 64


def _client_globals():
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


_NS = _client_globals()


def _unbound_client(method_name):
    src = open(_CLIENT_PATH, encoding="utf-8").read()
    cls = next(
        n
        for n in ast.parse(src).body
        if isinstance(n, ast.ClassDef) and n.name == "NostrClient"
    )
    fns = [
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    ]
    if not fns:
        raise StopIteration(method_name)
    ns = dict(_NS)
    exec(compile(ast.Module(body=list(fns), type_ignores=[]), _CLIENT_PATH, "exec"), ns)
    return ns[method_name]


class FakeRelay:
    def __init__(self, url):
        self.url = url
        self.requests = []  # (sub_id, filters) via request_once
        self.subs = []  # (sub_id, filters) via subscribe
        self.closed = False

    def request_once(self, sub_id, filters):
        self.requests.append((sub_id, dict(filters)))

    def subscribe(self, sub_id, filters, snapshot=False, exclusive=True):
        self.subs.append((sub_id, dict(filters)))

    def close(self):
        self.closed = True

    def all_reqs(self):
        return self.requests + self.subs


class FakeClient:
    """Minimal self for the outbox methods. Unimplemented names auto-bind
    from client.py source (house FakeClient pattern)."""

    def __init__(self, outbox_on=True, read_urls=(READ_R,)):
        self.db = MagicMock()
        self.my_pubkey = "b" * 64
        self.my_privkey = "c" * 64
        self.outbox_on = outbox_on
        self.active_relays = {u: FakeRelay(u) for u in read_urls}
        self._outbox_cache = {}
        self._outbox_waiters = {}
        self._outbox_transient = set()
        self._outbox_inflight = 0
        self._peer_relay_roles = {}
        self.requested_profiles = {}
        self.connected = []
        self.flat_subs = []
        self.relay_entries = None
        self.tor_state = _NS["TorState"].DISABLED

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        try:
            fn = _unbound_client(name)
        except StopIteration:
            raise AttributeError(name)
        if isinstance(fn, property):
            bound = fn.getter.__get__(self)
        else:
            bound = fn.__get__(self)
        object.__setattr__(self, name, bound)
        return bound

    # -- stubs ---------------------------------------------------------------
    def outbox_enabled(self):
        return self.outbox_on

    def request_once(self, sub_id, filters):
        # flat stand-in for the real read-role fan-out
        for r in list(self.active_relays.values()):
            r.request_once(sub_id, filters)

    def subscribe(self, sub_id, filters, snapshot=False):
        self.flat_subs.append((sub_id, dict(filters)))

    def add_relay_connection(self, url):
        self.connected.append(url)
        self.active_relays.setdefault(url, FakeRelay(url))

    def emit(self, *a):
        pass

    def _log_relay(self, line):
        pass


def _fixture_10002_roles(tags):
    """Fixture 10002 tags -> the get_peer_relay_roles-shaped url->roles map."""
    entries = gnostr.relay_entries.parse_10002_tags(tags)
    return {e["url"]: e["roles"] for e in entries}


def _prime(c, pubkey, urls):
    gnostr.outbox.outbox_cache_put(c._outbox_cache, pubkey, urls)


# --- resolver fixtures: marker shapes ---------------------------------------


def test_fixture_read_only_10002_resolves_to_nothing():
    roles = _fixture_10002_roles([["r", READ_R, "read"], ["r", OTHER_W, "read"]])
    assert gnostr.outbox.write_relays_from_roles(roles) == []


def test_fixture_write_only_10002():
    roles = _fixture_10002_roles([["r", WRITE_R, "write"]])
    assert gnostr.outbox.write_relays_from_roles(roles) == [WRITE_R]


def test_fixture_mixed_markers():
    roles = _fixture_10002_roles(
        [
            ["r", READ_R, "read"],
            ["r", WRITE_R, "write"],
            ["r", OTHER_W],  # no marker = read+write (NIP-65)
        ]
    )
    assert gnostr.outbox.write_relays_from_roles(roles) == [WRITE_R, OTHER_W]


def test_write_relays_rejects_non_dict():
    assert gnostr.outbox.write_relays_from_roles(None) == []
    assert gnostr.outbox.write_relays_from_roles({"wss://x": []}) == []


# --- resolve_outbox flow ----------------------------------------------------


def test_resolve_fires_req_to_read_relays_and_indexers():
    c = FakeClient()
    got = []
    c.resolve_outbox(PEER, lambda urls: got.append(urls))
    # read relay got the kind-10002 REQ...
    assert c.active_relays[READ_R].requests == [
        (
            "outbox_" + PEER[:8],
            {"kinds": [10002], "authors": [PEER], "limit": 1},
        )
    ]
    # ...and both fallback indexers were connected on demand and REQ'd
    assert INDEX1 in c.connected and INDEX2 in c.connected
    for idx in (INDEX1, INDEX2):
        assert c.active_relays[idx].requests == [
            ("outbox_" + PEER[:8], {"kinds": [10002], "authors": [PEER], "limit": 1})
        ]
    # lookup still open: nothing settled yet
    assert got == []
    assert PEER in c._outbox_waiters


def test_resolve_settles_on_ingested_10002_and_caches():
    c = FakeClient()
    got = []
    c.resolve_outbox(PEER, lambda urls: got.append(urls))
    i1, i2 = c.active_relays[INDEX1], c.active_relays[INDEX2]
    # simulate the ingest path: _handle_event stores the parsed list, then
    # calls _note_peer_10002_outbox (wired via source guard test below)
    roles = _fixture_10002_roles([["r", WRITE_R, "write"], ["r", READ_R, "read"]])
    c._store_peer_relay_list(
        PEER, [{"url": u, "roles": r} for u, r in roles.items()], 100
    )
    c._note_peer_10002_outbox(PEER)
    assert got == [[WRITE_R]]
    hit = gnostr.outbox.outbox_cache_get(c._outbox_cache, PEER)
    assert hit == [WRITE_R]
    # transient indexers closed and dropped once the last lookup settled
    assert i1.closed and i2.closed
    assert INDEX1 not in c.active_relays and INDEX2 not in c.active_relays
    assert c._outbox_transient == set()
    assert c._outbox_inflight == 0


def test_resolve_cache_hit_issues_no_network():
    c = FakeClient()
    _prime(c, PEER, [WRITE_R])
    got = []
    c.resolve_outbox(PEER, lambda urls: got.append(urls))
    assert got == [[WRITE_R]]
    assert c.active_relays[READ_R].requests == []
    assert c.connected == []


def test_resolve_joins_inflight_lookup():
    c = FakeClient()
    a, b = [], []
    c.resolve_outbox(PEER, lambda urls: a.append(urls))
    c.resolve_outbox(PEER, lambda urls: b.append(urls))  # joins, no 2nd REQ
    assert len(c.active_relays[READ_R].requests) == 1
    roles = _fixture_10002_roles([["r", WRITE_R, "write"]])
    c._store_peer_relay_list(
        PEER, [{"url": u, "roles": r} for u, r in roles.items()], 100
    )
    c._note_peer_10002_outbox(PEER)
    assert a == [[WRITE_R]] and b == [[WRITE_R]]


def test_resolve_peer_store_short_circuits_network():
    c = FakeClient()
    roles = _fixture_10002_roles([["r", WRITE_R, "write"]])
    c._store_peer_relay_list(
        PEER, [{"url": u, "roles": r} for u, r in roles.items()], 100
    )
    got = []
    c.resolve_outbox(PEER, lambda urls: got.append(urls))
    assert got == [[WRITE_R]]
    assert c.active_relays[READ_R].requests == []
    assert c.connected == []  # zero network at all


def test_resolve_timeout_is_the_negative_and_is_not_cached():
    c = FakeClient()
    got = []
    c.resolve_outbox(PEER, lambda urls: got.append(urls))
    i1, i2 = c.active_relays[INDEX1], c.active_relays[INDEX2]
    assert c._outbox_timeout(PEER) is False  # drive the 5 s tick directly
    assert got == [None]
    assert gnostr.outbox.outbox_cache_get(c._outbox_cache, PEER) is None
    # indexers connected only for outbox were closed again
    assert i1.closed and i2.closed
    # a second lookup fires again (negatives never cached)
    c.resolve_outbox(PEER, lambda urls: got.append(urls))
    assert len(c.active_relays[READ_R].requests) == 2


def test_read_markers_only_settles_negative():
    c = FakeClient()
    got = []
    c.resolve_outbox(PEER, lambda urls: got.append(urls))
    roles = _fixture_10002_roles([["r", READ_R, "read"]])
    c._store_peer_relay_list(
        PEER, [{"url": u, "roles": r} for u, r in roles.items()], 100
    )
    c._note_peer_10002_outbox(PEER)
    # no write relays -> lookup stays open until the timeout settles None
    assert got == []
    c._outbox_timeout(PEER)
    assert got == [None]


def test_settle_race_keeps_shared_indexers_open():
    # A settles via ingest while B is still open: A's late timeout tick must
    # NOT double-decrement the in-flight count (that would close the shared
    # indexers out from under B).
    c = FakeClient()
    a_out, b_out = [], []
    c.resolve_outbox(PEER, lambda urls: a_out.append(urls))
    c.resolve_outbox(PEER2, lambda urls: b_out.append(urls))
    assert c._outbox_inflight == 2
    i1 = c.active_relays[INDEX1]
    roles = _fixture_10002_roles([["r", WRITE_R, "write"]])
    c._store_peer_relay_list(
        PEER, [{"url": u, "roles": r} for u, r in roles.items()], 100
    )
    c._note_peer_10002_outbox(PEER)  # A settles positive
    assert a_out == [[WRITE_R]]
    c._outbox_timeout(PEER)  # A's stale timeout tick: no-op
    assert c._outbox_inflight == 1
    assert not i1.closed  # still serving B
    c._outbox_timeout(PEER2)  # B times out: now the indexers close
    assert b_out == [None]
    assert i1.closed and INDEX1 not in c.active_relays


def test_ttl_expiry_forces_relookup():
    c = FakeClient()
    c._outbox_cache[PEER] = (
        time.time() - gnostr.outbox.OUTBOX_TTL_S - 1,
        [WRITE_R],
    )
    got = []
    c.resolve_outbox(PEER, lambda urls: got.append(urls))
    assert got == []  # stale entry: re-REQ, still open
    assert len(c.active_relays[READ_R].requests) == 1


# --- fetch_profile targeting -----------------------------------------------


def test_fetch_profile_targets_author_write_relays_only():
    c = FakeClient(read_urls=(READ_R, WRITE_R))
    _prime(c, PEER, [WRITE_R])
    c.fetch_profile(PEER)
    sub = "meta_" + PEER[:8]
    filt = {"kinds": [0], "authors": [PEER], "limit": 1}
    assert c.active_relays[WRITE_R].requests == [(sub, filt)]
    assert c.active_relays[READ_R].requests == []  # NOT blasted to the read relay


def test_fetch_profile_connects_write_relay_on_demand():
    c = FakeClient(read_urls=(READ_R,))
    _prime(c, PEER, [OTHER_W])
    c.fetch_profile(PEER)
    assert OTHER_W in c.connected
    assert c.active_relays[OTHER_W].requests == [
        ("meta_" + PEER[:8], {"kinds": [0], "authors": [PEER], "limit": 1})
    ]
    assert c.active_relays[READ_R].requests == []


def test_fetch_profile_flat_when_outbox_off():
    c = FakeClient(outbox_on=False, read_urls=(READ_R, WRITE_R))
    _prime(c, PEER, [WRITE_R])  # even a primed cache must not redirect OFF mode
    c.fetch_profile(PEER)
    sub = "meta_" + PEER[:8]
    for url in (READ_R, WRITE_R):
        assert c.active_relays[url].requests == [
            (sub, {"kinds": [0], "authors": [PEER], "limit": 1})
        ]


def test_fetch_profile_unknown_author_flat_then_write_relay_superset():
    c = FakeClient(read_urls=(READ_R,))
    c.fetch_profile(PEER)
    # general read set answers immediately (no stall)...
    assert c.active_relays[READ_R].requests[0][0] == "meta_" + PEER[:8]
    # ...and the 10002 lookup fired in parallel (read relay got it too)
    assert c.active_relays[READ_R].requests[-1] == (
        "outbox_" + PEER[:8],
        {"kinds": [10002], "authors": [PEER], "limit": 1},
    )
    # 10002 lands inside the budget -> write relays get asked as well
    roles = _fixture_10002_roles([["r", OTHER_W, "write"]])
    c._store_peer_relay_list(
        PEER, [{"url": u, "roles": r} for u, r in roles.items()], 100
    )
    c._note_peer_10002_outbox(PEER)
    assert c.active_relays[OTHER_W].requests == [
        ("meta_" + PEER[:8], {"kinds": [0], "authors": [PEER], "limit": 1})
    ]


def test_fetch_profile_timeout_falls_back_to_general_set():
    c = FakeClient(read_urls=(READ_R,))
    c.fetch_profile(PEER)  # flat REQ + resolve both fired
    c._outbox_timeout(PEER)  # timeout: settle None — no write REQ ever
    other = c.active_relays.get(OTHER_W)
    assert other is None or all(r[0] != "meta_" + PEER[:8] for r in other.requests)
    # the general read set REQ already happened — the fallback stands
    assert c.active_relays[READ_R].requests[0][0] == "meta_" + PEER[:8]


def test_fetch_profile_ttl_gate_still_dedupes():
    c = FakeClient(read_urls=(READ_R,))
    c.fetch_profile(PEER)
    n = len(c.active_relays[READ_R].requests)
    c.fetch_profile(PEER)
    assert len(c.active_relays[READ_R].requests) == n  # TTL cache unchanged


# --- following-feed fan-out budget ------------------------------------------


def _hex(i):
    return format(i, "064x")


def test_plan_follow_fanout_caps_200_authors_under_budget():
    authors = [_hex(i) for i in range(1, 201)]
    pool = [f"wss://r{k}.example" for k in range(50)]
    resolved = {
        a: [pool[int(a, 16) % 50], pool[(int(a, 16) * 7 + 3) % 50]] for a in authors
    }
    general = ["wss://g1.example", "wss://g2.example"]
    cap = gnostr.outbox.FOLLOW_FANOUT_CAP
    plan = gnostr.outbox.plan_follow_fanout(authors, resolved, general, cap)
    assert len(plan) <= cap  # the socket-count cap holds
    assert set(general) <= set(plan)  # the general read set is always inside
    covered = {}
    for url, subset in plan.items():
        for a in subset:
            covered[a] = covered.get(a, 0) + 1
    assert all(covered.get(a) for a in authors)  # every author is fetched
    # a resolved author is assigned to ONE relay; only authors with no
    # usable resolution ride the (two) general relays
    assert all(1 <= n <= 2 for n in covered.values())
    for url, subset in plan.items():
        if url not in general:
            for a in subset:
                assert url in resolved[a]  # only sent authors who list this relay


def test_plan_follow_fanout_deterministic():
    authors = [_hex(i) for i in range(1, 51)]
    pool = [f"wss://r{k}.example" for k in range(20)]
    resolved = {a: [pool[int(a, 16) % 20]] for a in authors}
    general = ["wss://g1.example"]
    p1 = gnostr.outbox.plan_follow_fanout(authors, resolved, general, 6)
    p2 = gnostr.outbox.plan_follow_fanout(authors, resolved, general, 6)
    assert p1 == p2


def test_plan_follow_fanout_unresolved_rides_general_set():
    general = ["wss://g1.example", "wss://g2.example"]
    plan = gnostr.outbox.plan_follow_fanout([_hex(1), _hex(2)], {}, general, 8)
    assert plan == {u: [_hex(1), _hex(2)] for u in general}


def test_plan_follow_fanout_prefers_high_frequency_relays():
    general = []
    hot = "wss://hot.example"
    cold = "wss://cold.example"
    authors = [_hex(i) for i in range(1, 6)]
    resolved = {
        _hex(1): [hot],
        _hex(2): [hot],
        _hex(3): [hot],
        _hex(4): [cold],
        _hex(5): [cold],
    }
    plan = gnostr.outbox.plan_follow_fanout(authors, resolved, general, 2)
    assert set(plan) == {hot, cold}
    assert len(plan[hot]) == 3 and len(plan[cold]) == 2


def test_plan_follow_fanout_empty():
    assert gnostr.outbox.plan_follow_fanout([], {}, [], 8) == {}


# --- subscribe_following wiring ----------------------------------------------


def test_subscribe_following_off_is_the_flat_req():
    c = FakeClient(outbox_on=False, read_urls=(READ_R,))
    contacts = [_hex(i) for i in range(1, 11)]
    c.subscribe_following(contacts)
    assert c.flat_subs == [
        (
            "sub_following",
            {"kinds": [1], "authors": contacts[:300], "limit": 50},
        )
    ]
    assert c.active_relays[READ_R].subs == []  # untouched flat path


def test_subscribe_following_on_bboxes_authors_under_cap():
    c = FakeClient(outbox_on=True, read_urls=(READ_R,))
    contacts = [_hex(i) for i in range(1, 201)]  # 200-author synthetic list
    pool = [f"wss://r{k}.example" for k in range(50)]
    for i, a in enumerate(contacts):
        if i % 2 == 0:  # half the authors resolve
            _prime(c, a, [pool[int(a, 16) % 50], pool[(int(a, 16) * 3) % 50]])
    c.subscribe_following(contacts)
    cap = gnostr.outbox.FOLLOW_FANOUT_CAP
    subscribed = [u for u, r in c.active_relays.items() if r.subs]
    assert len(subscribed) <= cap  # socket-count cap enforced end-to-end
    got_authors = set()
    for r in c.active_relays.values():
        for sub_id, filt in r.subs:
            assert sub_id == "sub_following"
            got_authors.update(filt["authors"])
    assert got_authors == set(contacts[:300])  # every author still fetched
    # unresolved authors warmed for the next refresh (<=50-author batches)
    warm = [
        r.requests
        for r in c.active_relays.values()
        for sid, _f in r.requests
        if sid.startswith("outboxw_")
    ]
    assert warm  # at least one warm REQ fired
    for reqs in warm:
        for sid, filt in reqs:
            assert len(filt["authors"]) <= 50


def test_subscribe_following_empty_contacts():
    c = FakeClient()
    c.subscribe_following([])
    assert c.flat_subs == []
    assert c.connected == []


# --- settings toggle ----------------------------------------------------------


class FakeSettings:
    def __init__(self, values=None):
        self.values = dict(values or {})

    def get_boolean(self, key):
        return self.values.get(key, False)

    def set_boolean(self, key, value):
        self.values[key] = value


def test_outbox_toggle_default_off_and_roundtrip(monkeypatch):
    import gnostr.outbox as ob

    fs = FakeSettings()
    monkeypatch.setattr(ob, "_settings", lambda: fs)
    assert ob.outbox_get("outbox-mode") is False  # default OFF
    assert ob.outbox_set("outbox-mode", True) is True
    assert ob.outbox_get("outbox-mode") is True
    assert ob.outbox_set("outbox-mode", False) is True
    assert ob.outbox_get("outbox-mode") is False  # toggle works both ways


def test_outbox_toggle_hard_fallback_without_schema(monkeypatch):
    import gnostr.outbox as ob

    monkeypatch.setattr(ob, "_settings", lambda: None)
    assert ob.outbox_get("outbox-mode") is False
    assert ob.outbox_set("outbox-mode", True) is False


def test_outbox_toggle_mocked_gi_never_defaults_on(monkeypatch):
    import gnostr.outbox as ob

    # conftest mocks gi: Gio.Settings.new returns a Mock whose get_boolean
    # returns a Mock — the isinstance guard must fall back to False so
    # outbox mode can never switch itself ON in a mocked environment.
    monkeypatch.setattr(ob, "_settings", lambda: MagicMock())
    assert ob.outbox_get("outbox-mode") is False


def test_outbox_toggle_unknown_key_raises():
    import gnostr.outbox as ob

    try:
        ob.outbox_get("nope", fallback=False)
    except KeyError:
        return
    raise AssertionError("unknown key must raise KeyError")


def test_gschema_outbox_mode_key():
    import xml.etree.ElementTree as ET

    tree = ET.parse(_GSCHEMA_PATH)
    keys = {k.get("name"): k for k in tree.iter("key")}
    k = keys["outbox-mode"]
    assert k.get("type") == "b"
    default = k.find("default")
    assert default is not None and default.text.strip() == "false"


# --- source guards ------------------------------------------------------------


def test_handle_event_10002_branch_feeds_outbox_cache():
    src = open(_CLIENT_PATH, encoding="utf-8").read()
    m = re.search(r"elif kind == 10002:.*?(?=\n        elif kind ==)", src, re.S)
    assert m is not None, "kind-10002 ingest branch missing"
    assert "_store_peer_relay_list" in m.group(0)
    assert "_note_peer_10002_outbox" in m.group(0)


def test_switch_feed_following_routes_through_subscribe_following():
    src = open(_MAIN_PATH, encoding="utf-8").read()
    assert "subscribe_following(contacts" in src
    assert '"sub_following"' not in src  # no flat REQ left in main.py


def test_dialogs_builds_and_persists_outbox_toggle():
    src = open(_DIALOGS_PATH, encoding="utf-8").read()
    assert 'Adw.SwitchRow(title="Outbox mode")' in src
    assert 'outbox_get("outbox-mode")' in src  # prefilled
    assert 'outbox_set("outbox-mode", switch.get_active())' in src  # saved
    assert (
        "notify::active" in src.split('Adw.SwitchRow(title="Outbox mode")')[1][:300]
    )  # house signal


def test_client_state_init_has_outbox_fields():
    src = open(_CLIENT_PATH, encoding="utf-8").read()
    for name in (
        "_outbox_cache",
        "_outbox_waiters",
        "_outbox_transient",
        "_outbox_inflight",
    ):
        assert f"self.{name} = " in src
