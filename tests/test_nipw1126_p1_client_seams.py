"""NIPW1126-P1 client seams (spec nipw1126-p1-final-v1).

Source-extracted real methods (house pattern from test_group_fix3), no GTK,
no network, no fixture regeneration: these tests prove the client WIRES the
frozen ABI into the hot paths — the pure planner / vector side is covered by
test_nipw1126_p1_vectors.py.

Pinned here:
- relay_send_req_chunks: plan_chunks BEFORE ws.send; a 2001-author REQ against
  a cap-2000 relay leaves the wire as chunk REQs in original authors order,
  each chunk id registered so CLOSE/EOSE are seen per chunk; a REQ that fits
  passes through byte-identical (R1).
- _routed_relays('read'): the skip decision is sentinel.read_allowed(cap,
  action) (its seed IS relay_entries.KNOWN_AUTH_REQUIRED_READ); publish keeps
  its targets.
- publish: sentinel.write_allowed gates each write relay BEFORE fan-out
  (nostr.land payment posture never receives an EVENT).
- _publish_contact_list: a 2001-follow list against a cap-2000 relay becomes
  shards -> 10021 'a'-pointer -> kind-3 head (<= cap-8), with the mono lists
  clock and shard d_tags persisted through the pinned db seams; a pre-P1
  client keeps the historical single uncapped kind-3.
- publish_mute_list / kind-10000 ingestion: replaceable mute list publishes
  with the deterministic p > word > t > e truncation cut, and only OUR OWN
  list is read or applied, with our lists clock as the staleness floor.
"""

import ast
import json
import os
import time

import gnostr
import gnostr.nip51 as nip51
import gnostr.relay_entries as relay_entries
import gnostr.relay_sentinel as relay_sentinel

_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.normpath(os.path.join(_HERE, "..", "src", "gnostr"))
_CLIENT_PATH = os.path.join(_SRC, "client.py")


def _extract(path, target, method_name, extra_ns=None):
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    fn = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == target:
            fn = next(
                (
                    n
                    for n in node.body
                    if isinstance(n, ast.FunctionDef) and n.name == method_name
                ),
                None,
            )
            break
        if isinstance(node, ast.FunctionDef) and node.name == method_name:
            fn = node
            break
    if fn is None:
        raise LookupError(f"{target}.{method_name} not found in {path}")
    ns = {"json": json, "time": time, "gnostr": gnostr, "GLib": _GLib}
    if extra_ns:
        ns.update(extra_ns)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), path, "exec"), ns)
    return ns[method_name]


class _GLib:
    """GLib.idle_add stand-in: run the deferred call inline (deterministic)."""

    @staticmethod
    def idle_add(fn, *args):
        return fn(*args)


_ns = {
    "nip01_sub_id": _extract(_CLIENT_PATH, None, "nip01_sub_id"),
    "relay_chunk_ids_for": _extract(_CLIENT_PATH, None, "relay_chunk_ids_for"),
}
_ns["relay_send_req_chunks"] = _extract(
    _CLIENT_PATH, None, "relay_send_req_chunks", _ns
)


class _FakeWS:
    def __init__(self):
        self.frames = []

    def send(self, text):
        self.frames.append(json.loads(text))


class _FakeRelay:
    def __init__(self, url="wss://relay.example"):
        self.url = url
        self.ws = _FakeWS()
        self.is_connected = True
        self.sub_id = None
        self.active_sub_ids = set()
        self.live_subs = {}
        self.snapshot_ids = set()
        self.published = []

    def publish(self, event):
        self.published.append(event)
        return True


class _FakeDB:
    """Implements exactly the pinned list-guard db seams (names frozen)."""

    def __init__(self, last_list_ts=0, d_tags=(), mutes=None):
        self._last_list_ts = last_list_ts
        self._d_tags = list(d_tags)
        self._mutes = mutes or {k: set() for k in ("p", "word", "t", "e")}
        self.saved_contacts = None
        self.events = []
        self.calls = []

    def get_list_shard_d_tags(self):
        self.calls.append("get_list_shard_d_tags")
        return list(self._d_tags)

    def set_list_shard_d_tags(self, d_tags):
        self.calls.append("set_list_shard_d_tags")
        self._d_tags = list(d_tags)

    def get_last_list_ts(self):
        return self._last_list_ts

    def set_last_list_ts(self, ts):
        self.calls.append("set_last_list_ts")
        self._last_list_ts = int(ts)

    def get_mute_state(self):
        return {k: set(v) for k, v in self._mutes.items()}

    def set_mute_state(self, mutes):
        self.calls.append("set_mute_state")
        self._mutes = {k: set(mutes.get(k, ())) for k in ("p", "word", "t", "e")}

    def save_contacts(self, pubkey, following):
        self.saved_contacts = (pubkey, list(following))

    def save_event(self, ev):
        self.events.append(ev)


class _FakeClient:
    """Attribute surface the extracted seams touch (no GObject, no signer)."""

    def __init__(self, urls, db=None, pubkey="a" * 64):
        self.my_pubkey = pubkey
        self.db = db or _FakeDB()
        self.active_relays = {u: _FakeRelay(u) for u in urls}
        self.relay_entries = None
        self.relays = list(self.active_relays.values())
        self.dispatched = []
        self.signals = []
        self.logs = []
        self.requests = []
        self.seen_events = set()

    def _routed_relays(self, role):
        return dict(self.active_relays)

    def _list_write_caps(self):
        # The real helper (from client.py source) — the caps list is client
        # logic, not test logic; the house auto-binding pattern.
        return _extract(_CLIENT_PATH, "NostrClient", "_list_write_caps")(self)

    def _list_clock_ts(self):
        return _extract(_CLIENT_PATH, "NostrClient", "_list_clock_ts")(self)

    def _write_relays(self):
        return dict(self.active_relays)

    def _read_relays(self):
        return dict(self.active_relays)

    def get_ref_id(self, tags):
        # _handle_event's tail resolves reply/thread targets; the mute branch
        # under test never depends on it.
        return None

    def __getattr__(self, name):
        # House rule (see test_group_fix3): methods are ast-bound onto fakes
        # that predate newer hooks — an absent hook must be invisible, not a
        # crash. Explicit attributes always win over this fallback.
        return lambda *args, **kwargs: None

    def _dispatch_signed(self, event, label, after=None):
        self.dispatched.append((event, label))
        if after is not None:
            after(event)
        return True

    def _log_relay(self, text):
        self.logs.append(text)

    def request_once(self, sub_id, filt):
        self.requests.append((sub_id, filt))

    def emit(self, name, *args):
        self.signals.append((name, args))


# ------------------------------------------------------------------ chunk guard
# Chunk decisions are pinned byte-exactly by the shipped fixtures
# (nipw1126-p1-vectors-v1/p1_fixtures_req.ndjson, 13 frames: R2 3 + R3 9 +
# R1 1). The seam test replays those exact inputs through the real
# relay_send_req_chunks and compares every emitted frame to the fixture.
_VECTORS = os.path.join(_HERE, "fixtures", "nipw1126-p1")
_MANIFEST = json.load(
    open(
        os.path.join(_HERE, "fixtures", "nipw1126_p1_test_vectors.json"),
        encoding="utf-8",
    )
)
_CAP_POOL = dict(_MANIFEST["capability_record_fixtures"])
_CAP_POOL.update(_MANIFEST["synthetic_cap_fixtures"])


def _shipped_cap(key, relay=None):
    """A shipped capability record (S1..S6 / CAP_*) -> RelayCapability, with
    the relay url overridable for fake-relay tests. Byte-exact inputs from the
    vector manifest — no invented limits anywhere in this file."""
    record = dict(_CAP_POOL[key])
    record["limits"] = dict(record.get("limits") or {})
    record["observed"] = dict(record.get("observed") or {})
    if relay is not None:
        record["relay"] = relay
    return relay_sentinel.RelayCapability.from_record(record)


def _cap(
    url, limits=None, observed=None, doc=None, health="unknown", provenance="advertised"
):
    """Canonical record shape (same 12-field limits / observed shape the
    manifest uses) for a synthetic relay under test."""
    return relay_sentinel.RelayCapability.from_record(
        {
            "relay": url,
            "doc": doc,
            "limits": dict(limits or {}),
            "fees_admission_msats": None,
            "claims": {},
            "observed": {
                "auth_required_for": dict(observed or {}),
                "unsupported": {},
                "rate_limited_ts": None,
                "payment_rejected_ts": None,
            },
            "health": health,
            "fetched_at": None,
            "provenance": provenance,
        }
    )


_REQ_FIXTURES = [
    json.loads(line)
    for line in open(os.path.join(_VECTORS, "p1_fixtures_req.ndjson"), encoding="utf-8")
    if line.strip()
]


def _fixture_authors(filt):
    return list(filt["authors"])


def test_chunk_guard_replays_r2_land_cap_fixtures(monkeypatch):
    # S1 nostr.land record from the vector manifest (max_message_length 65535)
    cap = _shipped_cap("S1-nostr.land")
    assert cap.limits["max_message_length"] == 65535
    monkeypatch.setattr(relay_sentinel, "cached_capability", lambda url: cap)

    expected = _REQ_FIXTURES[0:3]
    authors = (
        _fixture_authors(expected[0][2])
        + _fixture_authors(expected[1][2])
        + _fixture_authors(expected[2][2])
    )
    assert len(authors) == 2000

    relay = _FakeRelay("wss://nostr.land")
    sent = _ns["relay_send_req_chunks"](relay, "feed_follows", [{"authors": authors}])

    assert sent == [f[1] for f in expected], sent
    assert relay.ws.frames == expected  # every frame byte-for-byte the fixture
    assert relay.active_sub_ids == set(sent)
    # every chunk id is registered so EOSE/CLOSE are seen per chunk, and the
    # base subscription resolves back to all of them for the CLOSE sweep
    assert _ns["relay_chunk_ids_for"](relay, "feed_follows") == sent


def test_chunk_guard_replays_r3_undeclared_default_fixtures(monkeypatch):
    # S6 nostr.band (doc null): SAFE_FLOOR 16384 - SAFETY_MARGIN 512 budget
    cap = _shipped_cap("S6-nostr.band")
    assert cap.limits["max_message_length"] is None
    monkeypatch.setattr(relay_sentinel, "cached_capability", lambda url: cap)

    expected = _REQ_FIXTURES[3:12]
    authors = []
    for f in expected:
        authors += list(f[2]["authors"])
    assert len(authors) == 2000

    relay = _FakeRelay("wss://nostr.band")
    sent = _ns["relay_send_req_chunks"](relay, "feed_follows", [{"authors": authors}])

    assert [f[1] for f in expected] == [
        "feed_follows",
        "feed_follows_01",
        "feed_follows_02",
        "feed_follows_03",
        "feed_follows_04",
        "feed_follows_05",
        "feed_follows_06",
        "feed_follows_07",
        "feed_follows_08",
    ]
    assert sent == [f[1] for f in expected], sent
    assert relay.ws.frames == expected


def test_chunk_guard_passthrough_when_fits(monkeypatch):
    # R1 fixture: 100 authors fit the budget -> unchanged id, unchanged bytes
    cap = _shipped_cap("S1-nostr.land", relay="wss://relay.example")
    monkeypatch.setattr(relay_sentinel, "cached_capability", lambda url: cap)

    expected = _REQ_FIXTURES[12]
    authors = list(expected[2]["authors"])

    relay = _FakeRelay("wss://relay.example")
    sent = _ns["relay_send_req_chunks"](relay, "feed_follows", [{"authors": authors}])

    assert sent == ["feed_follows"]
    assert relay.ws.frames == [expected]


def test_chunk_guard_subscription_budget_fit(monkeypatch):
    # S1 nostr.land (budget 65023, 969 authors/chunk): a plan of 3 chunks is
    # exactly within its advertised max_subscriptions=3 — nothing is widened
    # and every frame stays under budget.
    cap = _shipped_cap("S1-nostr.land")
    assert cap.limits["max_subscriptions"] == 200
    cap.limits["max_subscriptions"] = 3
    monkeypatch.setattr(relay_sentinel, "cached_capability", lambda url: cap)

    relay = _FakeRelay("wss://nostr.land")
    authors = [f"{i:064x}"[:64] for i in range(2000)]
    sent = _ns["relay_send_req_chunks"](relay, "feed_follows", [{"authors": authors}])

    assert len(sent) == 3, sent
    assert sum(len(f[2]["authors"]) for f in relay.ws.frames) == 2000
    budget = relay_sentinel.budget(cap)
    assert all(
        len(json.dumps(f, separators=(",", ":")).encode()) <= budget
        for f in relay.ws.frames
    )


def test_chunk_guard_refuses_unrepresentable_plan(monkeypatch):
    # Same input, max_subscriptions=2: widening to 2 chunks (1000 authors each,
    # 68037 B) blows the 65023-byte message budget, and 3 chunks would exceed
    # the declared subscription count. Neither budget can carry it, so the
    # seam REFUSES the REQ instead of shipping an over-budget frame — the hot
    # subscribe path must never raise.
    cap = _shipped_cap("S1-nostr.land")
    cap.limits["max_subscriptions"] = 2
    monkeypatch.setattr(relay_sentinel, "cached_capability", lambda url: cap)

    relay = _FakeRelay("wss://nostr.land")
    authors = [f"{i:064x}"[:64] for i in range(2000)]
    sent = _ns["relay_send_req_chunks"](relay, "feed_follows", [{"authors": authors}])

    assert sent == []
    assert relay.ws.frames == []
    assert relay.active_sub_ids == set()


# ------------------------------------------------------------------ read gate
def test_read_gate_follows_sentinel_and_seed(monkeypatch):
    urls = [
        "wss://plain.example",  # no declared gate -> kept
        "wss://aggr.nostr.land",  # in the pinned seed set -> skipped
        "wss://observed.example",  # doc disproves auth, but a live CLOSED
        # 'auth-required' observation denies
    ]
    caps = {
        "wss://plain.example": _cap("wss://plain.example"),
        "wss://aggr.nostr.land": _cap("wss://aggr.nostr.land", doc=None),
        "wss://observed.example": _cap(
            "wss://observed.example",
            limits={"auth_required": False},
            doc={"limitation": {"auth_required": False}},
            observed={"read:*": 1893456000},
        ),
    }
    monkeypatch.setattr(relay_sentinel, "cached_capability", lambda url: caps[url])

    # The seed set stays the single source of truth for the pre-skip membership
    seed = relay_entries.KNOWN_AUTH_REQUIRED_READ
    assert "wss://aggr.nostr.land" in seed

    client = _FakeClient(urls)
    routed = _extract(_CLIENT_PATH, "NostrClient", "_routed_relays")

    kept = set(routed(client, "read"))
    assert kept == {"wss://plain.example"}, kept
    # write role is NOT read-gated (publish still targets every write relay)
    assert set(routed(client, "write")) == set(client.active_relays)


# ----------------------------------------------------------------- write gate
def test_write_gate_skips_payment_relay(monkeypatch):
    # S1 nostr.land is QUERY-ONLY by scope ruling (payment_required True in
    # the shipped record) — it must never receive an EVENT, while a plain
    # write relay still does.
    caps = {
        "wss://plain.example": _cap("wss://plain.example"),
        "wss://nostr.land": _shipped_cap("S1-nostr.land"),
    }
    assert caps["wss://nostr.land"].limits["payment_required"] is True
    monkeypatch.setattr(relay_sentinel, "cached_capability", lambda url: caps[url])

    client = _FakeClient(["wss://plain.example", "wss://nostr.land"])
    publish = _extract(_CLIENT_PATH, "NostrClient", "publish")
    event = {
        "id": "b" * 64,
        "kind": 1,
        "pubkey": client.my_pubkey,
        "created_at": 1893456000,
        "tags": [],
        "content": "hi",
    }

    sent = publish(client, event)

    assert sent == {"wss://plain.example"}
    assert client.active_relays["wss://nostr.land"].published == []
    assert any("gate skipped" in line for line in client.logs), client.logs


def test_write_gate_size_backstop_skips_oversized_event(monkeypatch):
    # Gate 4 backstop: an UNSHARDED oversized event is refused outright (the
    # list-guard planner would have sharded it first — that path is the
    # contact-list test below).
    cap = _cap("wss://relay.example", limits={"max_event_tags": 8})
    monkeypatch.setattr(relay_sentinel, "cached_capability", lambda url: cap)

    client = _FakeClient(["wss://relay.example"])
    publish = _extract(_CLIENT_PATH, "NostrClient", "publish")
    event = {
        "id": "c" * 64,
        "kind": 1,
        "pubkey": client.my_pubkey,
        "created_at": 1893456000,
        "tags": [["p", f"{i:064x}"[:64]] for i in range(9)],
        "content": "",
    }

    sent = publish(client, event)
    assert sent == set()
    assert client.active_relays["wss://relay.example"].published == []


# ------------------------------------------------- cap-guarded contact republish
FOLLOWS = [f"{i:064x}"[:64] for i in range(2001)]


def _cap2000(monkeypatch, url="wss://nostr.land"):
    # S1 nostr.land shipped record: max_event_tags 2000 (live-probed 2026-11-26)
    cap = _shipped_cap("S1-nostr.land", relay=url)
    monkeypatch.setattr(relay_sentinel, "cached_capability", lambda u: cap)
    return cap


def test_contact_list_republish_plan_shape(monkeypatch):
    cap = _cap2000(monkeypatch)
    assert cap.limits["max_event_tags"] == 2000

    db = _FakeDB(last_list_ts=1893455999)
    client = _FakeClient(["wss://nostr.land"], db=db)
    republish = _extract(_CLIENT_PATH, "NostrClient", "_publish_contact_list")

    republish(client, FOLLOWS, "Follow")

    kinds = [e["kind"] for e, _label in client.dispatched]
    # contract event order: shards -> 10021 pointer -> kind-3 head (no prior
    # d_tags -> no tombstones)
    assert kinds == [30000, 30000, 10021, 3], kinds
    head = client.dispatched[-1][0]
    assert sum(1 for t in head["tags"] if t[0] == "p") == 1992  # cap - CAP_MARGIN
    assert head["created_at"] == 1893456000  # max(now, last_list_ts + 1) pin

    shards = [e for e, _l in client.dispatched if e["kind"] == 30000]
    assert [len(e["tags"]) for e in shards] == [1992, 11]  # 'p' count + 1 'd'
    assert [e["kind"] for e in shards] == [30000, 30000]

    pointer = next(e for e, _l in client.dispatched if e["kind"] == 10021)
    a_tags = [t[1] for t in pointer["tags"] if t[0] == "a"]
    assert len(a_tags) == 2 and all(t.startswith("30000:") for t in a_tags), a_tags
    assert not any(t[0] == "k" for t in pointer["tags"])  # pinned: 'a', NOT 'k'
    assert a_tags == [f"30000:{client.my_pubkey}:gnostr-follows-{i}" for i in (0, 1)]

    # pinned db seams + exactly one state pass per republish
    assert "set_list_shard_d_tags" in db.calls and "set_last_list_ts" in db.calls
    assert db.get_list_shard_d_tags() == ["gnostr-follows-0", "gnostr-follows-1"]
    assert db.get_last_list_ts() == 1893456000
    assert db.saved_contacts == (client.my_pubkey, FOLLOWS)  # full list, not head
    assert client.signals.count(("contacts-updated", (client.my_pubkey,))) == 1


def test_contact_list_legacy_path_without_sentinel(monkeypatch):
    monkeypatch.setattr(gnostr, "relay_sentinel", None)
    db = _FakeDB()
    client = _FakeClient(["wss://relay.example"], db=db)
    republish = _extract(_CLIENT_PATH, "NostrClient", "_publish_contact_list")

    republish(client, FOLLOWS, "Follow")

    assert [e["kind"] for e, _l in client.dispatched] == [3]
    assert len(client.dispatched[0][0]["tags"]) == 2001
    assert db.saved_contacts == (client.my_pubkey, FOLLOWS)


# ------------------------------------------------------------- mute list seams
def test_publish_mute_list_truncation_priority(monkeypatch):
    cap = _cap("wss://relay.example", limits={"max_event_tags": 4})
    monkeypatch.setattr(relay_sentinel, "cached_capability", lambda url: cap)

    mutes = {
        "p": {"a" * 64, "b" * 64, "c" * 64},
        "word": {"spam"},
        "t": ["nsfw", "spoilers"],
        "e": {"d" * 64},
    }
    db = _FakeDB(last_list_ts=1893455999, mutes=mutes)
    client = _FakeClient(["wss://relay.example"], db=db)
    publish_mutes = _extract(_CLIENT_PATH, "NostrClient", "publish_mute_list")

    assert publish_mutes(client) is not False

    event, label = client.dispatched[0]
    assert event["kind"] == 10000 and label == "Mute list"
    tag_kinds = [t[0] for t in event["tags"]]
    # deterministic p > word > t > e cut: the strictest cap (4) keeps the most
    # actionable prefixes and drops the least actionable ones
    assert len(tag_kinds) <= 4
    assert tag_kinds[:3] == ["p", "p", "p"] and tag_kinds[3:4] == ["word"], tag_kinds
    assert db.get_last_list_ts() == 1893456000
    assert ("mute-list-updated", (client.my_pubkey,)) in client.signals


def test_publish_mute_list_small_list_is_not_truncated(monkeypatch):
    cap = _cap("wss://relay.example", limits={"max_event_tags": 2000})
    monkeypatch.setattr(relay_sentinel, "cached_capability", lambda url: cap)

    db = _FakeDB(mutes={"p": {"a" * 64}, "word": {"x"}, "t": set(), "e": set()})
    client = _FakeClient(["wss://relay.example"], db=db)
    publish_mutes = _extract(_CLIENT_PATH, "NostrClient", "publish_mute_list")
    publish_mutes(client)

    tags = client.dispatched[0][0]["tags"]
    assert sorted(t[0] for t in tags) == ["p", "word"]


def test_fetch_own_mute_list_is_authors_only(monkeypatch):
    client = _FakeClient(["wss://relay.example"])
    fetch = _extract(_CLIENT_PATH, "NostrClient", "fetch_own_mute_list")
    fetch(client)

    sub_id, filt = client.requests[0]
    assert filt == {"kinds": [10000], "authors": [client.my_pubkey], "limit": 1}
    assert len(sub_id.encode("utf-8")) <= 63


def _mute_event(client, created_at, pubkey=None):
    return {
        "id": "e" * 64,
        "pubkey": pubkey or client.my_pubkey,
        "created_at": created_at,
        "kind": 10000,
        "tags": [["p", "f" * 64], ["word", "Spam"]],
        "content": "",
    }


def test_mute_ingest_applies_own_list_and_advances_clock():
    db = _FakeDB(last_list_ts=1000)
    client = _FakeClient(["wss://relay.example"], db=db)
    handle = _extract(_CLIENT_PATH, "NostrClient", "_handle_event")

    handle(client, _mute_event(client, 2000))

    state = db.get_mute_state()
    assert state["p"] == {"f" * 64} and state["word"] == {"spam"}, state
    assert db.get_last_list_ts() == 2000
    assert ("mute-list-updated", (client.my_pubkey,)) in client.signals


def test_mute_ingest_ignores_stale_copy_and_other_users():
    db = _FakeDB(last_list_ts=5000)
    client = _FakeClient(["wss://relay.example"], db=db)
    handle = _extract(_CLIENT_PATH, "NostrClient", "_handle_event")

    # a lagging relay's older copy of our list must not roll the state back
    handle(client, _mute_event(client, 4000))
    assert db.get_mute_state()["p"] == set()
    assert db.get_last_list_ts() == 5000

    # someone else's kind-10000 is never read (Q5 disposition: own list only)
    handle(client, _mute_event(client, 9000, pubkey="c" * 64))
    assert db.get_mute_state()["p"] == set()
    assert db.get_last_list_ts() == 5000


def test_nip51_abi_names_pinned_by_list_guard_contract():
    """The frozen ABI names from nipw1126-p1-list-guard-v1 must exist with the
    pinned arity — a rename here silently breaks the next UI card."""
    import inspect

    for name, arity in [
        ("plan_follow_events", 5),
        ("build_contact_list_events", 5),
        ("build_mute_event", 4),
        ("parse_mute_event", 1),
        ("apply_mute_filter", 2),
        ("canonical_follows", 1),
        ("cap_for_publish", 1),
        ("is_valid_pubkey_hex", 1),
    ]:
        fn = getattr(nip51, name)
        args = inspect.signature(fn).parameters
        assert len(args) >= arity, (name, list(args))

    plan = nip51.plan_follow_events(
        "a" * 64, FOLLOWS, [2000], 1893456000, prior_d_tags=()
    )
    assert plan.cap == 2000 and plan.head_max == 1992
    assert plan.d_tags == ["gnostr-follows-0", "gnostr-follows-1"]
    assert plan.events[-1]["kind"] == 3


def test_database_list_guard_seams_round_trip(tmp_path):
    """Names pinned in comment 202 on t_219141ad — drift here breaks the UI card."""
    from gi.repository import GLib  # the conftest mock

    # Database resolves GLib.get_user_data_dir at construction (house pattern,
    # see test_feed_pagination): the temp dir keeps the real app DB untouched.
    # Direct assignment, NOT monkeypatch: monkeypatch DELETES the attribute at
    # teardown when it was absent, and the shared gi mock is a plain Mock (no
    # auto-attributes), so the next test that patches GLib strictly would then
    # die with AttributeError. Leaving the pointer set is harmless — every
    # consumer re-points it at its own tmp dir.
    GLib.get_user_data_dir = lambda: str(tmp_path / "data")
    from gnostr.database import Database

    db = Database()

    assert db.get_list_shard_d_tags() == []
    db.set_list_shard_d_tags(["gnostr-follows-0", "gnostr-follows-1"])
    assert db.get_list_shard_d_tags() == ["gnostr-follows-0", "gnostr-follows-1"]

    assert db.get_last_list_ts() == 0
    db.set_last_list_ts(1893456000)
    assert db.get_last_list_ts() == 1893456000

    assert db.get_mute_state() == {k: set() for k in ("p", "word", "t", "e")}
    db.set_mute_state({"p": {"a" * 64}, "word": {"spam"}, "t": set(), "e": set()})
    state = db.get_mute_state()
    assert state["p"] == {"a" * 64} and state["word"] == {"spam"}

    # persistence: the state survives a reopen of the same file
    db2 = Database()
    assert db2.get_mute_state()["p"] == {"a" * 64}
    assert db2.get_list_shard_d_tags() == ["gnostr-follows-0", "gnostr-follows-1"]
    assert db2.get_last_list_ts() == 1893456000
