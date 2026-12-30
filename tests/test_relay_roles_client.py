"""RELSET-2: relay roles data model wired into NostrClient (spec
relays-and-settings-v1 §A, card RELSET-2).

Tier-1: the real NostrClient methods are ast-extracted from client.py and
bound to a lightweight FakeClient (house pattern — conftest mocks gi, so the
imported class is unusable). Covers the acceptance criteria:

- legacy migration (flat relays list -> entries, persisted immediately)
- relay_urls stays a derived property (enabled entries only)
- role routing: publishes -> write relays, feed REQs -> read relays,
  DMs -> dm relays, else peer-10050, else write relays
- kind-10002 gains NIP-65 read/write markers per entry roles
- enabled=false parking (entry kept, connection closed, never routed)
- reorder + role mutations persist to config
- import-from-profile merge keeps roles and order
- relay activity log lines carry the role tag

GLib stub must be installed AFTER exec(client.py) — client.py's own
`from gi.repository import GLib` rebinds the name to conftest's Mock.
"""

import ast
import collections
import json
import os
import tempfile
import types
from unittest.mock import MagicMock

import gnostr  # real package; carries the relay_entries attribute

_CLIENT_PATH = os.path.normpath(
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "src", "gnostr", "client.py"
    )
)

READ_R = "wss://read-only.example"
WRITE_R = "wss://write-only.example"
BOTH_R = "wss://both.example"
DM_R = "wss://dm.example"
PARK_R = "wss://parked.example"
PEER = "79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"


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
    # Exec ALL same-name defs together: the getter carries @property and the
    # setter @relay_urls.setter, so the decorators chain exactly as in the
    # class body and ns[name] ends up a real property (getter+setter).
    exec(compile(ast.Module(body=list(fns), type_ignores=[]), _CLIENT_PATH, "exec"), ns)
    return ns[method_name]


class FakeRelay:
    def __init__(self, url):
        self.url = url
        self.published = []
        self.requests = []
        self.closed = False

    def publish(self, event):
        self.published.append(event)
        return True

    def subscribe(self, sub_id, filters, snapshot=False):
        self.requests.append((sub_id, filters))

    def request_once(self, sub_id, filters):
        self.requests.append((sub_id, filters))

    def close(self):
        self.closed = True


class FakeClient:
    """Minimal self for the relay-entry methods. Unimplemented names
    auto-bind from client.py source (house FakeClient pattern)."""

    def __init__(self, entries=None, urls=None):
        self.db = MagicMock()
        self.my_pubkey = "a" * 64
        self.my_privkey = "b" * 64
        self.config_file = os.path.join(
            tempfile.mkdtemp(prefix="gnostr-relset2-"), "config.json"
        )
        self.emitted = []
        self.log = []
        self.connected = []
        self.dispatched = []
        self.tracked = []
        self.dm_lookups = []
        self.tor_state = _NS["TorState"].DISABLED
        self.relay_log = collections.deque(maxlen=200)
        self.pending_publishes = {}
        self.active_relays = {}
        self.relay_entries = entries
        if urls is not None:
            self.relay_urls = set(urls)

    # -- property: getter + setter both live in client.py --------------------
    relay_urls = _unbound_client("relay_urls")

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
    def emit(self, *a):
        self.emitted.append(a)

    def _log_relay(self, line):
        self.log.append(line)

    def add_relay_connection(self, url):
        self.connected.append(url)

    def probe_tor(self):
        pass

    def _track_publish(self, event, label, **kw):
        self.tracked.append((event["id"], label))

    def _dispatch_signed(self, event, label, after=None):
        self.dispatched.append((event, label))

    def resolve_dm_relays(self, peer, cb):
        self.dm_lookups.append(peer)
        cb(getattr(self, "_peer_relays", None))


def _entries():
    return gnostr.relay_entries.normalize_entries(
        [
            {"url": READ_R, "roles": ["read"]},
            {"url": WRITE_R, "roles": ["write"]},
            {"url": BOTH_R, "roles": ["read", "write"]},
            {"url": DM_R, "roles": ["dm"]},
            {"url": PARK_R, "roles": ["read", "write"], "enabled": False},
        ]
    )


def _client_with_entries():
    c = FakeClient(entries=_entries())
    for u in (READ_R, WRITE_R, BOTH_R, DM_R):
        c.active_relays[u] = FakeRelay(u)
    return c


def _event():
    return {"id": "e" * 64, "kind": 1, "content": "hi", "tags": []}


# -- legacy migration ----------------------------------------------------------


def _persisted(c):
    """Persisted config view: a bound client writes its per-account bucket
    (spec nipw-accounts-v1 §2); fall back to the legacy top-level."""
    with open(c.config_file) as f:
        data = json.load(f)
    return data.get("accounts", {}).get(c.my_pubkey, data)


def test_legacy_flat_list_migrates_and_persists():
    c = FakeClient()
    with open(c.config_file, "w") as f:
        json.dump({"relays": ["wss://z.example", "wss://a.example"]}, f)
    c.load_config()
    assert [e["url"] for e in c.relay_entries] == ["wss://a.example", "wss://z.example"]
    assert all(e["roles"] == ["read", "write"] for e in c.relay_entries)
    # migrated immediately: the file now carries relay_entries (account
    # bucket — the client is bound) with both urls enabled
    data = _persisted(c)
    assert data["relay_entries"][0]["url"] == "wss://a.example"
    assert sorted(gnostr.relay_entries.enabled_urls(data["relay_entries"])) == [
        "wss://a.example",
        "wss://z.example",
    ]


def test_entries_config_wins_over_legacy_key():
    c = FakeClient()
    with open(c.config_file, "w") as f:
        json.dump(
            {
                "relays": ["wss://stale.example"],
                "relay_entries": [{"url": "wss://fresh.example", "roles": ["read"]}],
            },
            f,
        )
    c.load_config()
    assert [e["url"] for e in c.relay_entries] == ["wss://fresh.example"]


def test_relay_urls_is_derived_from_enabled_entries():
    c = _client_with_entries()
    assert c.relay_urls == {READ_R, WRITE_R, BOTH_R, DM_R}  # PARK_R excluded
    # legacy set-style assignment keeps the entry model in sync
    c.relay_urls = {READ_R, WRITE_R, BOTH_R, DM_R, "wss://added.example"}
    assert gnostr.relay_entries.entry_for(c.relay_entries, "wss://added.example")
    assert gnostr.relay_entries.entry_for(c.relay_entries, PARK_R)  # parked survives


def test_no_entries_fallback_behaves_like_legacy():
    c = FakeClient(urls=["wss://x.example"])
    assert c.relay_urls == {"wss://x.example"}
    c.active_relays["wss://x.example"] = FakeRelay("wss://x.example")
    c.publish(_event())
    assert len(c.active_relays["wss://x.example"].published) == 1


# -- role routing ----------------------------------------------------------------


def test_publish_routes_to_write_relays_only():
    c = _client_with_entries()
    sent = c.publish(_event())
    assert sent == {WRITE_R, BOTH_R}
    assert c.active_relays[WRITE_R].published and c.active_relays[BOTH_R].published
    assert not c.active_relays[READ_R].published
    assert not c.active_relays[DM_R].published


def test_subscribe_and_request_once_route_to_read_relays_only():
    c = _client_with_entries()
    c.subscribe("s1", {"kinds": [0, 1]})
    c.request_once("s2", {"kinds": [3]})
    for url in (READ_R, BOTH_R):
        assert len(c.active_relays[url].requests) == 2
    assert not c.active_relays[WRITE_R].requests
    assert not c.active_relays[DM_R].requests


def test_parked_entry_never_routes():
    c = _client_with_entries()
    c.active_relays[PARK_R] = FakeRelay(PARK_R)
    c.publish(_event())
    c.subscribe("s", {})
    assert not c.active_relays[PARK_R].published
    assert not c.active_relays[PARK_R].requests


# -- sync role routing (spec relay-roles-v2 §2.4, vector V1) --------------------

SYNC_R = "wss://sync.example"


def _sync_entries():
    # V1 shape: a=read+write, b=read, c=dm, d=sync.
    return gnostr.relay_entries.normalize_entries(
        [
            {"url": BOTH_R, "roles": ["read", "write"]},
            {"url": READ_R, "roles": ["read"]},
            {"url": DM_R, "roles": ["dm"]},
            {"url": SYNC_R, "roles": ["sync"]},
        ]
    )


def _sync_client():
    c = FakeClient(entries=_sync_entries())
    for u in (BOTH_R, READ_R, DM_R, SYNC_R):
        c.active_relays[u] = FakeRelay(u)
    return c


def _kind_event(kind):
    return {"id": "e" * 64, "kind": kind, "content": "x", "tags": []}


def test_sync_family_publishes_to_sync_set():
    # Every sync-family kind routes to the sync set when one exists — the
    # user's own lists never touch the public write relays.
    c = _sync_client()
    for kind in (3, 10002, 10050, 10000, 30078):
        sent = c.publish(_kind_event(kind))
        assert sent == {SYNC_R}, kind
        assert c.active_relays[SYNC_R].published
        assert not c.active_relays[BOTH_R].published


def test_sync_family_falls_back_to_write_set_without_sync():
    # V1: with the sync relay removed, kind 30078 publishes to the write set.
    c = _sync_client()
    c.relay_entries = [e for e in c.relay_entries if e["url"] != SYNC_R]
    sent = c.publish(_kind_event(30078))
    assert sent == {BOTH_R}


def test_ordinary_kind_keeps_write_set_with_sync_present():
    # A sync relay is not a write relay: ordinary kinds still fan out to the
    # write set only.
    c = _sync_client()
    sent = c.publish(_kind_event(1))
    assert sent == {BOTH_R}


def test_sync_family_offline_sync_relay_does_not_leak_to_write():
    # Config-level fallback (spec §2.4): a configured-but-offline sync relay
    # keeps private list data off the public write relays — the retry machinery
    # reconnects it rather than silently publishing to the write set.
    c = _sync_client()
    del c.active_relays[SYNC_R]  # sync configured but not connected
    sent = c.publish(_kind_event(30078))
    assert sent == set()
    assert not c.active_relays[BOTH_R].published


# -- entry API: add / remove / roles / parking / reorder ---------------------------


def test_add_relay_entry_appends_persists_and_connects():
    c = _client_with_entries()
    assert c.add_relay_entry("wss://new.example") is True
    assert c.relay_entries[-1]["url"] == "wss://new.example"
    assert c.relay_entries[-1]["roles"] == ["read", "write"]
    assert "wss://new.example" in c.connected
    assert ("relay-list-updated",) in c.emitted
    assert _persisted(c)["relay_entries"][-1]["url"] == "wss://new.example"
    # duplicate add is a no-op
    assert c.add_relay_entry("wss://new.example") is False


def test_remove_relay_entry_deletes_and_closes():
    c = _client_with_entries()
    relay = c.active_relays[READ_R]
    assert c.remove_relay_entry(READ_R) is True
    assert gnostr.relay_entries.entry_for(c.relay_entries, READ_R) is None
    assert relay.closed is True
    assert READ_R not in c.relay_urls
    assert c.remove_relay_entry("wss://nope.example") is False


def test_set_relay_roles_normalizes_and_persists():
    c = _client_with_entries()
    assert c.set_relay_roles(BOTH_R, ["dm", "write"]) is True
    assert gnostr.relay_entries.entry_for(c.relay_entries, BOTH_R)["roles"] == [
        "write",
        "dm",
    ]
    data = _persisted(c)
    entry = [e for e in data["relay_entries"] if e["url"] == BOTH_R][0]
    assert entry["roles"] == ["write", "dm"]


def test_parking_persists_and_closes_connection():
    c = _client_with_entries()
    both = c.active_relays[BOTH_R]
    assert c.set_relay_enabled(BOTH_R, False) is True
    assert gnostr.relay_entries.entry_for(c.relay_entries, BOTH_R)["enabled"] is False
    assert BOTH_R not in c.relay_urls
    assert both.closed is True
    data = _persisted(c)
    entry = [e for e in data["relay_entries"] if e["url"] == BOTH_R][0]
    assert entry["enabled"] is False
    # the bucket's enabled set drops the parked url
    assert BOTH_R not in gnostr.relay_entries.enabled_urls(data["relay_entries"])
    # unpark reconnects
    assert c.set_relay_enabled(BOTH_R, True) is True
    assert BOTH_R in c.connected
    assert BOTH_R in c.relay_urls


def test_move_relay_entry_persists_order():
    c = _client_with_entries()
    assert c.move_relay_entry(BOTH_R, -1) is True
    # R4: order materializes into relay_order over the effective view;
    # the container keeps membership only (pre-move order untouched).
    after = [e["url"] for e in c._effective_relay_entries()]
    assert after == [READ_R, BOTH_R, WRITE_R, DM_R, PARK_R]
    assert c.relay_order == after
    persisted = _persisted(c)
    assert [e["url"] for e in persisted["relay_entries"]] == [
        READ_R,
        WRITE_R,
        BOTH_R,
        DM_R,
        PARK_R,
    ]
    assert persisted["relay_order"] == after
    # clamped moves are no-ops
    assert c.move_relay_entry(after[0], -1) is False


# -- kind-10002 NIP-65 markers -------------------------------------------------------


def test_publish_relay_list_uses_nip65_markers():
    c = _client_with_entries()
    c.publish_relay_list()
    assert len(c.dispatched) == 1
    event, _label = c.dispatched[0]
    assert event["kind"] == 10002
    assert event["tags"] == [
        ["r", READ_R, "read"],
        ["r", WRITE_R, "write"],
        ["r", BOTH_R],  # read+write -> plain marker
        ["r", DM_R, "write"],  # dm counts as write
    ]  # parked entry absent


def test_publish_relay_list_legacy_shape_without_entries():
    c = FakeClient(urls=["wss://x.example"])
    c.publish_relay_list()
    event, _label = c.dispatched[0]
    assert event["tags"] == [["r", "wss://x.example"]]


# -- import-from-profile merge ----------------------------------------------------------


def test_import_from_profile_keeps_roles_and_order():
    c = _client_with_entries()
    added = c.import_relays_from_profile(
        [READ_R, "wss://imported.example", "http://not-ws.example"]
    )
    assert added == ["wss://imported.example"]
    urls = [e["url"] for e in c.relay_entries]
    assert urls[:4] == [READ_R, WRITE_R, BOTH_R, DM_R]  # order kept
    assert urls[-1] == "wss://imported.example"
    assert gnostr.relay_entries.entry_for(c.relay_entries, READ_R)["roles"] == ["read"]
    assert "wss://imported.example" in c.connected


def test_import_from_profile_replace_swaps_set():
    """Explicit user Import (replace=True): local set becomes exactly the
    profile list; removed relays are disconnected, added ones connected, and
    nothing is re-published (the list came FROM the profile event)."""
    c = _client_with_entries()
    for e in c.relay_entries:
        c.active_relays.setdefault(e["url"], FakeRelay(e["url"]))
    added = c.import_relays_from_profile(
        [BOTH_R, "wss://fresh.example", "http://not-ws.example"], replace=True
    )
    assert added == ["wss://fresh.example"]
    assert [e["url"] for e in c.relay_entries] == [BOTH_R, "wss://fresh.example"]
    assert "wss://fresh.example" in c.connected
    assert READ_R not in c.active_relays  # removed entry disconnected
    assert not c.dispatched  # no kind-10002 re-publish
    assert ("relay-list-updated",) in c.emitted


def test_import_from_profile_replace_empty_is_noop():
    c = _client_with_entries()
    before = [e["url"] for e in c.relay_entries]
    assert c.import_relays_from_profile([], replace=True) == []
    assert [e["url"] for e in c.relay_entries] == before


def test_merge_relays_consumes_import_replace_flag():
    """fetch_user_relays(replace=True) arms the flag; the next kind-10002
    consumed by _merge_relays replaces once, later merges stay additive."""
    c = _client_with_entries()
    c._import_replace = True
    c._merge_relays([BOTH_R, "wss://flagged.example"])
    assert [e["url"] for e in c.relay_entries] == [BOTH_R, "wss://flagged.example"]
    assert c._import_replace is False
    c._merge_relays(["wss://added.example"])  # additive again
    urls = [e["url"] for e in c.relay_entries]
    assert urls == [BOTH_R, "wss://flagged.example", "wss://added.example"]


# -- DM routing chain: dm -> peer 10050 -> write ---------------------------------------


def test_dm_role_relays_take_priority():
    c = _client_with_entries()
    c._publish_dm_targeted(PEER, _event())
    assert c.dm_lookups == []  # explicit dm role skips the 10050 lookup
    assert len(c.active_relays[DM_R].published) == 1
    assert not c.active_relays[WRITE_R].published


def test_dm_falls_back_to_peer_relays_without_dm_role():
    entries = [e for e in _entries() if e["url"] != DM_R]
    c = FakeClient(entries=entries)
    for u in (READ_R, WRITE_R, BOTH_R):
        c.active_relays[u] = FakeRelay(u)
    c._peer_relays = [WRITE_R]
    c._publish_dm_targeted(PEER, _event())
    assert c.dm_lookups == [PEER]
    assert len(c.active_relays[WRITE_R].published) == 1
    assert not c.active_relays[READ_R].published


def test_dm_falls_back_to_write_relays_when_peer_has_no_10050():
    entries = [e for e in _entries() if e["url"] != DM_R]
    c = FakeClient(entries=entries)
    for u in (READ_R, WRITE_R, BOTH_R):
        c.active_relays[u] = FakeRelay(u)
    c._peer_relays = None  # no kind-10050
    c._publish_dm_targeted(PEER, _event())
    assert c.active_relays[WRITE_R].published
    assert c.active_relays[BOTH_R].published
    assert not c.active_relays[READ_R].published
    # fell back, so NO dm-unreachable (the abort only fires with no write relays)
    assert ("dm-unreachable", PEER, "e" * 64) not in c.emitted


def test_dm_aborts_without_entries_model_at_all():
    c = FakeClient()  # relay_entries None: legacy behaviour unchanged
    c._peer_relays = None
    c._publish_dm_targeted(PEER, _event())
    assert ("dm-unreachable", PEER, "e" * 64) in c.emitted


# -- activity log role tags ---------------------------------------------------------------


def test_role_tag_shape():
    c = _client_with_entries()
    assert c._role_tag(READ_R) == "[r]"
    assert c._role_tag(BOTH_R) == "[rw]"
    assert c._role_tag(DM_R) == "[d]"
    assert c._role_tag("wss://unknown.example") == ""
    legacy = FakeClient(urls=["wss://x.example"])
    assert legacy._role_tag("wss://x.example") == ""


def test_role_tag_search_sync_and_unknown_roles():
    """FLX1 hotfix: entries carrying the search role crashed _role_tag
    with KeyError: 'search' (abbr map predated search/sync roles)."""
    c = FakeClient()
    c.relay_entries = [
        {"url": "wss://s.example", "roles": ["read", "search"], "enabled": True},
        {"url": "wss://y.example", "roles": ["sync"], "enabled": True},
        {"url": "wss://z.example", "roles": ["read", "weird"], "enabled": True},
    ]
    assert c._role_tag("wss://s.example") == "[rs]"
    assert c._role_tag("wss://y.example") == "[y]"
    # unknown role falls back to its first letter instead of raising
    assert c._role_tag("wss://z.example") == "[rw]"


def test_status_log_line_carries_role_tag():
    c = _client_with_entries()
    status = types.SimpleNamespace(status="CONNECTED")
    c._handle_status(BOTH_R, status)
    assert any("[rw] " in line and BOTH_R in line for line in c.log)
