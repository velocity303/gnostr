"""GNOSTR-RELAYCFG-R5 (spec relay-config-ordering-truth-v1 §4): the sync-
confidence UI contract — the account-level publish stamp, the status-line
states, and the persistent conflict rows' resolution rules.

V6 (spec §E): every status-line state renders, and Keep-mine re-publishes
with floor+1. The status line is a pure function of client state
(dialogs.relay_sync_status_text), so tier-1 asserts each state directly;
the conflict rules run through the real client methods via the ast-
extraction harness (same pattern as test_relaycfg_clock.py).

The real-GTK rendering of the conflict rows (real Adw.ActionRow + buttons)
lives in tests/test_relaycfg_conflicts_gtk_real.py.
"""

import ast
import json
import os
import time as _time
import types
from types import SimpleNamespace

import gnostr  # noqa: F401  (package attrs before extraction)
import gnostr.relay_autosync  # noqa: F401
import gnostr.relay_entries  # noqa: F401
from gnostr import vocab as _vocab_mod  # noqa: E402
from test_relaycfg_clock import _NS as _CLOCK_NS

_SRC = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src", "gnostr"
)

# The clock harness namespace already carries time/traceback/gnostr; add json
# for the outbox-kind scan.
_NS = dict(_CLOCK_NS, json=json)
# dialogs.py functions run in their own namespace: client globals must never
# carry vocab (the wire/vocab isolation contract), so extract separately.
_NS_D = {"vocab": _vocab_mod, "time": _time}


def _extract(relpath, *names, ns=None):
    ns = _NS if ns is None else ns
    with open(os.path.join(_SRC, relpath), encoding="utf-8") as f:
        src = f.read()
    tree = ast.parse(src)
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in names:
            seg = ast.get_source_segment(src, node)
            if seg:
                exec(seg, ns)
                out[node.name] = ns[node.name]
    missing = set(names) - set(out)
    if missing:
        raise AssertionError("missing defs in %s: %s" % (relpath, sorted(missing)))
    return out


_c = _extract(
    "client.py",
    "_autosync_reconcile",
    "_schedule_relay_list_publish",
    "_publish_relay_list_now",
    "publish_relay_list",
    "_relay_list_clock_ts",
    "_entry_store",
    "resolve_relay_conflict",
    "relay_list_publish_pending",
    "_handle_ok",
)
_d = _extract("dialogs.py", "relay_sync_status_text", "_rel_time", ns=_NS_D)

FLOOR = 1_700_000_000


class FloorDb:
    """R2-style floor db: max(created_at) per kind + the relay_list_ts seam
    (the R2 clock floor the Keep-mine re-publish must ride)."""

    def __init__(self, rows=None, relay_list_ts=0):
        self._rows = list(rows or [])
        self._relay_list_ts = relay_list_ts

    def latest_event_ts(self, kind):
        best = 0
        for ev in self._rows:
            if ev.get("kind") == kind:
                best = max(best, int(ev.get("created_at") or 0))
        return best

    def get_relay_list_ts(self):
        return self._relay_list_ts

    def set_relay_list_ts(self, ts):
        self._relay_list_ts = ts

    def list_outbox(self, limit=50):
        return self._rows


def _scripted_time(seconds):
    """Swap the extraction namespace's `time` for a fixed-clock stand-in
    (_NS is a plain dict; the extracted methods read their globals from it)."""

    class _T:
        def time(self):
            return seconds

    return _NS["time"], _T()


def _client(now, relays=None, stamps=None, tomb=None, rows=None):
    """Fake self carrying the R1-R3 client state the R5 methods touch."""
    self = SimpleNamespace()
    self.relay_entries = [dict(e) for e in (relays or [])]
    self._relay_ts = dict(stamps or {})
    self._relay_tombstones = dict(tomb or {})
    self.active_relays = {}
    self.db = FloorDb(rows)
    self._now = now
    self._clock = types.SimpleNamespace(now=lambda: now)
    self._relay_list_dirty = False
    self._relay_list_timer = None
    self._autosync_conflict_sig = None
    self.relay_list_last_publish = None
    self._relay_list_event_id = None
    self.relay_sync_conflicts = []
    self._relay_pull = None
    self.saved = 0
    self.emitted = []
    self.published = []
    self.pending_publishes = {}
    self._dispatched = []
    for name, fn in _c.items():
        setattr(self, name, fn.__get__(self, type(self)))
    self.my_pubkey = "aa" * 32
    self._can_sign = lambda: True
    self._effective_relay_entries = lambda: self.relay_entries
    self.get_public_key = lambda: "aa" * 32
    self.save_config = lambda: setattr(self, "saved", self.saved + 1)
    self.add_relay_connection = lambda url: None
    self._unqueue_accepted_publish = lambda event_id: None

    def _emit(sig, *args):
        self.emitted.append((sig,) + tuple(args))

    self.emit = _emit

    self._dispatch_signed = lambda event, label: self._dispatched.append(event)
    return self


# ---------------------------------------------------------------------------
# V6: status-line states (pure function over client state)
# ---------------------------------------------------------------------------


def test_status_line_synced_relative_time(monkeypatch):
    import time as _t

    # The synced string differs between the technical and friendly variants
    # (vocab R5), so the mode must be pinned: on CI the ambient GSettings/env
    # resolution differs from dev machines and decided this assertion
    # (run 1261: 'Sync server list synced' vs 'Relay list synced').
    monkeypatch.setattr(_vocab_mod, "_settings", lambda: None)
    monkeypatch.delenv("GNOSTR_VOCAB", raising=False)
    monkeypatch.setattr(_vocab_mod, "_SESSION_SHOW", True)
    # The friendly variants render per form factor (desktop "Sync server
    # list" vs mobile "Server list"); pin it so no earlier phone-form test
    # can flip this assertion by execution order.
    monkeypatch.setattr(_vocab_mod, "_FORM_FACTOR", "desktop")
    now = int(_t.time())
    cli = SimpleNamespace(
        relay_sync_conflicts=[],
        _relay_pull=None,
        relay_list_publish_pending=lambda: False,
        relay_list_last_publish={"ts": now - 120, "ok": True},
    )
    assert _d["relay_sync_status_text"](cli) == "Relay list synced · published 2 min ago"
    # Friendly desktop variant renders the plain-language copy.
    monkeypatch.setattr(_vocab_mod, "_SESSION_SHOW", False)
    assert (
        _d["relay_sync_status_text"](cli)
        == "Sync server list synced · published 2 min ago"
    )


def test_status_line_pending_offline():
    cli = SimpleNamespace(
        relay_sync_conflicts=[],
        _relay_pull=None,
        relay_list_publish_pending=lambda: True,
        relay_list_last_publish={"ts": 0, "ok": True},
    )
    assert _d["relay_sync_status_text"](cli) == "Publish pending (offline)"


def test_status_line_syncing():
    cli = SimpleNamespace(
        relay_sync_conflicts=[],
        _relay_pull={"sub_id": "rp"},
        relay_list_publish_pending=lambda: False,
        relay_list_last_publish={"ts": 0, "ok": True},
    )
    assert _d["relay_sync_status_text"](cli) == "Syncing…"


def test_status_line_conflicts_count():
    cli = SimpleNamespace(
        relay_sync_conflicts=[{"url": "wss://a"}, {"url": "wss://b"}],
        _relay_pull={"sub_id": "rp"},
        relay_list_publish_pending=lambda: True,
        relay_list_last_publish={"ts": 0, "ok": True},
    )
    # Conflicts outrank every transient state: they need a human decision.
    assert _d["relay_sync_status_text"](cli) == "2 conflicts — review below"


def test_status_line_precedence_pending_over_synced():
    now = 10**9
    cli = SimpleNamespace(
        relay_sync_conflicts=[],
        _relay_pull=None,
        relay_list_publish_pending=lambda: True,
        relay_list_last_publish={"ts": now - 60, "ok": True},
    )
    assert _d["relay_sync_status_text"](cli, now=now) == "Publish pending (offline)"


def test_status_line_never_published_is_none():
    cli = SimpleNamespace(
        relay_sync_conflicts=[],
        _relay_pull=None,
        relay_list_publish_pending=lambda: False,
        relay_list_last_publish=None,
    )
    assert _d["relay_sync_status_text"](cli) is None


def test_status_line_rejected_publish_not_synced():
    # ok=False must not render the green line; the open outbox row (pending)
    # is what the user sees instead.
    cli = SimpleNamespace(
        relay_sync_conflicts=[],
        _relay_pull=None,
        relay_list_publish_pending=lambda: True,
        relay_list_last_publish={"ts": 10**9, "ok": False},
    )
    assert _d["relay_sync_status_text"](cli, now=10**9) == "Publish pending (offline)"


def test_rel_time_buckets():
    now = 10**9
    assert _d["_rel_time"](now - 5, now) == "just now"
    assert _d["_rel_time"](now - 120, now) == "2 min ago"
    assert _d["_rel_time"](now - 7200, now) == "2 hr ago"
    assert _d["_rel_time"](now - 172800, now) == "2 d ago"


# ---------------------------------------------------------------------------
# relay_list_last_publish: set from the OK for the NEWEST 10002 id only
# ---------------------------------------------------------------------------


def test_publish_records_newest_10002_id():
    import gnostr.nostr_utils as nu

    self = _client(FLOOR + 500, [{"url": "wss://a", "roles": ["read", "write"]}])
    self.publish_relay_list()
    assert len(self._dispatched) == 1
    # The stub _dispatch_signed does not sign, so compare against the
    # sig-independent id the R5 seam computed.
    assert self._relay_list_event_id == nu.compute_event_id(self._dispatched[0])


def test_ok_sets_last_publish_for_newest_id_only():
    import time as _t

    self = _client(FLOOR + 500, [{"url": "wss://a", "roles": ["read", "write"]}])
    self.publish_relay_list()
    eid = self._relay_list_event_id
    # An ack for a superseded event must not move the line.
    self._handle_ok("ff" * 32, True, "", "wss://a")
    assert self.relay_list_last_publish is None
    before = int(_t.time())
    self._handle_ok(eid, True, "", "wss://a")
    after = int(_t.time())
    lp = self.relay_list_last_publish
    assert lp is not None and lp["ok"] is True
    assert before <= lp["ts"] <= after
    assert self.saved >= 1
    # A later rejection for the same id flips ok (the line falls back to the
    # pending state while the row re-queues).
    self._handle_ok(eid, False, "rate limited", "wss://b")
    assert self.relay_list_last_publish["ok"] is False


# ---------------------------------------------------------------------------
# relay_list_publish_pending: open 10002/10050 outbox rows
# ---------------------------------------------------------------------------


def test_publish_pending_scans_outbox_kinds():
    self = _client(FLOOR + 500)
    self.db = FloorDb([{"event": json.dumps({"kind": 7})}])
    assert self.relay_list_publish_pending() is False
    self.db = FloorDb([{"event": json.dumps({"kind": 10050})}])
    assert self.relay_list_publish_pending() is True
    self.db = FloorDb([{"event": json.dumps({"kind": 10002})}])
    assert self.relay_list_publish_pending() is True
    # A db predating the outbox API degrades to "not pending".
    self.db = object()
    assert self.relay_list_publish_pending() is False


# ---------------------------------------------------------------------------
# Conflict storage on the reconcile + the clear signal
# ---------------------------------------------------------------------------


def _conflict_client():
    """Local A read+write stamped old; remote (newer) says read-only ->
    conflict type 1 (flags differ, non-superset)."""
    self = _client(
        FLOOR + 500,
        [{"url": "wss://a", "roles": ["read", "write"]}],
        stamps={"wss://a": 100},
    )
    return self


def test_reconcile_stores_structured_conflicts():
    self = _conflict_client()
    plan = self._autosync_reconcile([{"url": "wss://a", "roles": ["read"]}], 200)
    assert plan["publish"] is False and len(plan["conflicts"]) == 1
    assert self.relay_sync_conflicts == [
        {
            "url": "wss://a",
            "reason": plan["conflicts"][0]["reason"],
            "remote_ts": 200,
            "remote_roles": ["read"],
        }
    ]
    conflict_emits = [e for e in self.emitted if e[0] == "relay-sync-conflicts"]
    assert len(conflict_emits) == 1 and conflict_emits[0][1]
    # Same conflict again: no duplicate signal (sig unchanged), set unchanged.
    self._autosync_reconcile([{"url": "wss://a", "roles": ["read"]}], 200)
    assert len([e for e in self.emitted if e[0] == "relay-sync-conflicts"]) == 1


def test_reconcile_clears_conflicts_when_converged():
    self = _conflict_client()
    self._autosync_reconcile([{"url": "wss://a", "roles": ["read"]}], 200)
    assert self.relay_sync_conflicts
    # Remote now matches local truth (roles applied): conflicts clear and the
    # UI is told to drop the section (empty summary; toast ignores it).
    self._autosync_reconcile([{"url": "wss://a", "roles": ["read", "write"]}], 300)
    assert self.relay_sync_conflicts == []
    last = [e for e in self.emitted if e[0] == "relay-sync-conflicts"][-1]
    assert last[1] == ""


# ---------------------------------------------------------------------------
# Keep mine / Accept relay (manual overrides)
# ---------------------------------------------------------------------------


def test_keep_mine_stamps_newer_and_republishes_floor_plus_one():
    self = _conflict_client()
    # The account's R2 clock floor sits at the remote event's ts (the other
    # device's publish is the newest known stamp on the replaceable chain).
    self.db = FloorDb(relay_list_ts=200)
    self._autosync_reconcile([{"url": "wss://a", "roles": ["read"]}], 200)
    assert self.resolve_relay_conflict("wss://a", "mine") is True
    # Stamp moved to >= remote_ts so the next reconcile keeps local truth.
    assert self._relay_ts["wss://a"] >= 200
    assert self.relay_sync_conflicts == []
    assert self._relay_list_dirty is True
    # V6: the re-publish rides the R2 clock — with wall now below the floor,
    # created_at must be exactly floor+1 (never a tie with the remote event).
    real_time, fake = _scripted_time(150)
    _NS["time"] = fake
    try:
        self._publish_relay_list_now()
    finally:
        _NS["time"] = real_time
    assert len(self._dispatched) == 1
    assert self._dispatched[0]["created_at"] == 201
    assert self._dispatched[0]["kind"] == 10002
    # A resolved conflict is not re-offered.
    assert self.resolve_relay_conflict("wss://a", "mine") is False


def test_accept_relay_applies_remote_roles_and_republishes():
    self = _conflict_client()
    self._autosync_reconcile([{"url": "wss://a", "roles": ["read"]}], 200)
    assert self.resolve_relay_conflict("wss://a", "relay") is True
    entry = gnostr.relay_entries.entry_for(self.relay_entries, "wss://a")
    assert entry["roles"] == ["read"]
    assert self._relay_ts["wss://a"] == 200
    assert self.relay_sync_conflicts == []
    assert self._relay_list_dirty is True


def test_accept_relay_preserves_local_dm_flag():
    self = _client(
        FLOOR + 500,
        [{"url": "wss://a", "roles": ["read", "write", "dm"]}],
        stamps={"wss://a": 100},
    )
    self._autosync_reconcile([{"url": "wss://a", "roles": ["read"]}], 200)
    assert self.resolve_relay_conflict("wss://a", "relay") is True
    entry = gnostr.relay_entries.entry_for(self.relay_entries, "wss://a")
    # The dm flag is local-only (never on the wire) — Accept must keep it.
    assert set(entry["roles"]) == {"read", "dm"}


def test_accept_relay_deletion_removes_and_tombstones():
    # Local A is read-only (custom non-default wire flags) -> remote dropping
    # A is conflict type 2 ("removed on another device..."); Accept = remove
    # locally + tombstone so the next pull keeps it deleted.
    self = _client(
        FLOOR + 500,
        [{"url": "wss://a", "roles": ["read"]}],
        stamps={"wss://a": 100},
    )
    plan = self._autosync_reconcile([], 200)
    assert plan["publish"] is False and len(plan["conflicts"]) == 1
    assert self.relay_sync_conflicts[0]["remote_roles"] is None
    assert self.resolve_relay_conflict("wss://a", "relay") is True
    assert gnostr.relay_entries.entry_for(self.relay_entries, "wss://a") is None
    assert self._relay_tombstones["wss://a"] == 200
    assert self.relay_sync_conflicts == []


def test_resolve_unknown_conflict_is_noop():
    self = _conflict_client()
    assert self.resolve_relay_conflict("wss://nope", "mine") is False
    assert self.resolve_relay_conflict("wss://a", "bogus") is False
    assert self._dispatched == []
