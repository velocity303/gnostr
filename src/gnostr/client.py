import collections
import hashlib
import inspect
import json
import os
import queue
import random
import threading
import time
import traceback

from gi.repository import GLib, GObject

import gnostr

from . import appdata
from . import goals as gnostr_goals
from . import groups
from . import longform as gnostr_longform
from . import (
    packs,
    proxy_settings,
    search_core,
    shield_settings,
    textnorm,
    trust_settings,
    trust_shield,
)
from .proxy_settings import proxy_get, url_allowed
from .util.connection_state import ConnectionState
from .util.tor_state import TorState, host_is_onion, onion_inert, probe_socks5_detail

# Connection status definitions (Name, ColorCode)
STATUS = {
    "CONNECTED": ("🟢 Connected", "#28a745"),  # Green
    "WARNING": ("🟡 Warning/Error", "#ffc107"),  # Yellow
    "DISCONNECTED": ("🔴 Disconnected", "#dc3545"),
}

try:
    import websocket
except ImportError:
    websocket = None


# --- Connection Status Definitions (Color-coded) ---
class ConnectionStatus:
    """Defines standard connection status codes and associated display colors."""

    GREEN = ("Connected", "Green")  # Stable/Operational
    YELLOW = ("Warning", "Yellow")  # Transient issue, e.g., Rate Limiting
    RED = ("Disconnected", "Red")  # Critical failure or no relay connectivity


# List order = first-boot preference (spec relays-and-settings-v1 §A):
# responsive relays first. relay.nostr.band timed out on handshake during the
# 2026-12-13 engagement probe, so it stays last (engagement-visibility-audit
# item 7). Pinned by tests/test_relay_entries.py::test_default_relays_responsive_first.
DEFAULT_RELAYS = ["wss://nos.lol", "wss://relay.primal.net", "wss://relay.nostr.band"]

# NIP-17 relay targeting (spec docs/specs/nip44-nip17-dms.md): TTL for cached
# kind-10050 lookups, and how long to wait for a 10050 response before we
# declare the peer unreachable for DMs (relays without the event answer only
# with EOSE, so a timeout is the "no 10050" signal).
DM_RELAY_TTL = 3600
DM_RELAY_TIMEOUT_MS = 5000

# P4 batch DM-capability probe (spec docs/specs/dm-initiation-and-feed-freshness.md):
# kind-3 authors per REQ, and how long to wait for the batch before settling
# (timeout-as-negative, same logic as the single-peer lookup above).
DM_STATUS_BATCH = 50
DM_STATUS_TIMEOUT_MS = 5000

# P5 client-side initiation throttle: gift wraps are signed by one-time keys,
# so relays cannot reputation-filter (NIP-17 Spam / NIP-59 Spam Protection) —
# the client owns abuse control. New-conversation initiations per rolling hour.
DM_INITIATION_WARN_PER_HOUR = 10
DM_INITIATION_HARD_STOP_PER_HOUR = 30

# --- Relay usage economy (issue #26 'Relay Usage Optimizations') ---
# Popular relays cap REQ messages per IP (nos.lol: 200 REQ / 10 s, then an
# automated ban). A client's relay economy is about how it batches, caches,
# re-issues subscriptions, and reacts to CLOSED — the failure mode shared by
# every heavy client in the issue's findings is 'CLOSED is unhandled'.
REQ_RATE_LIMIT = 18  # REQ messages per relay per second (18/s < 200/10s cap)
REQ_BURST = 5  # burst allowance for a legitimate simultaneous fan-out
REQ_DEDUP_WINDOW = 2.0  # s; same sub_id enqueued twice inside this window = 1 REQ
# FEED-BACKOFF: reconnect REQ fan-out smoother. The on_open live-sub replay
# used to hand every sub to the queue at once; a big follow list re-REQ'd
# hundreds of subs in one burst and tripped quota relays (buzz admission:
# 50 WS ops per 5 s per pubkey). At most REQ_FANOUT_RATE replay REQs leave
# per relay per second; the rest drain on a GLib.timeout, queue capped
# (drop-oldest). Publishes never ride this queue.
REQ_FANOUT_RATE = 8  # replay REQs per relay per second
REQ_FANOUT_QUEUE_CAP = 256  # per-relay smoother queue cap (drop-oldest, log once)

# algofeed-v1 §5.1: SWEEP_INTERVAL_S — 15 min of decay error at the 12 h
# half-life is 0.8 %, invisible. Bound the rank_sweep_worker cadence.
RANK_SWEEP_INTERVAL_S = 900

# --- req-budget-v1: per-connection concurrent-sub budget -------------------
# The relay's NIP-11 max_subscriptions is a per-CONNECTION limit (primal
# declares 20; the probe-confirmed wall is 21). We self-limit below the
# declared value so we never send the REQ that earns a 'too many concurrent
# REQs' NOTICE. See docs/specs/req-budget-v1.md.
SUB_BUDGET_MARGIN = 2  # budget = max_subscriptions - margin
SUB_BUDGET_FLOOR = 4  # never budget below this even for a tiny declared cap
SUB_BUDGET_UNDECLARED = 16  # conservative default when NIP-11 omits the cap
# Class-priority admission ladder (spec §3): lower integer = higher priority.
CLS_FEED = 0
CLS_DM = 1
CLS_GROUP = 2
CLS_SEARCH = 3
CLS_RANK = 4
# Mandatory classes (cls <= this) never queue behind a lower class; they evict
# admitted class-4 then class-3 subs (newest first) to make room.
CLS_MANDATORY_MAX = 2
# Queue TTLs for the optional classes (spec §3 table). Mandatory classes that
# cannot evict park for this bounded wait before dropping + surfacing (§3.1).
CLS_TTL = {CLS_SEARCH: 60.0, CLS_RANK: 120.0}
SUB_BUDGET_PARK_S = 30.0
# NIP-01 hygiene: a subscription id MUST be less than 64 characters. Relays
# accept an over-long REQ id but reject the matching CLOSE ("bad close:
# invalid subscription id length" NOTICEs from relay.primal.net, nostr.mom,
# nostr.bitcoiner.social, nos.lol), leaking the subscription until the
# socket drops. Every sub_id passes through nip01_sub_id() at the client and
# relay entry points, so REQ and CLOSE always carry the same legal id.
SUB_ID_MAX_LEN = 63  # NIP-01 "<64" bound

# --- NIP-42 AUTH client (spec nipw2026-1210-nip42-auth-v1) ---
# A gated relay answers a REQ with CLOSED/OK "auth-required: ..." and a
# NOTICE "Challenge: <kind-22242 JSON>". The client solicits that challenge
# with one empty-filter REQ (limit 1 so a NON-gated relay answering with
# real events cannot flood us). Bounded per CONNECTION: the challenge token
# is single-use, so the counter resets on reconnect with the auth state.
AUTH_MAX_SOLICITS = 3
AUTH_EVENT_MEMORY = 64  # recently-sent EVENTs remembered for auth-required OK
AUTH_SOLICIT_SUB = "nip42" + "_auth"  # snapshot-registered: auto-CLOSEd at its EOSE
# buzz (block/buzz connection.rs) enforces AUTH_TIMEOUT=*** after socket
# open and answers any REQ that arrives before its AUTH OK with
# NOTICE 'auth-required' + CLOSED. A known-gated relay therefore HOLDS its
# REQ queue until the up-front token is answered (GNOSTR-AUTH42); the grace
# window is that timeout plus slack so a relay that never sends a token (or
# never Acks the AUTH) can never wedge the queue.
AUTH_GATE_GRACE_S = 6.0
AUTH_GATE_WAIT_S = 0.05  # worker poll step while the gate holds


def nip01_sub_id(sub_id, max_len=63):  # literal == SUB_ID_MAX_LEN: AST-bound
    # house-fake harnesses (tests/test_group_fix3.py) exec this function alone
    # — a module-constant default would NameError at def time.
    """Clamp a subscription id to the NIP-01 <64-char limit.

    Deterministic and idempotent: an id that already fits is returned
    unchanged (clamp(clamp(x)) == clamp(x), and client-level maps keyed by
    the id see the same string the relay echoes back in EOSE/CLOSED). An
    over-long id keeps its leading ``prefix_`` label — prefix matching such
    as startswith("thread_") keeps working — and replaces the body with a
    sha256 slice of the whole id (56 hex chars for a 7-char prefix).
    """
    if len(sub_id) <= max_len:
        return sub_id
    cut = sub_id.find("_")
    prefix = sub_id[: cut + 1] if cut >= 0 else ""
    budget = max(0, max_len - len(prefix))
    return prefix + hashlib.sha256(sub_id.encode("utf-8")).hexdigest()[:budget]


# NIPW-P3-HARDEN: group sub_ids carry a fixed prefix (groups.sub_id_for:
# gmeta_/gmemset_/gtl_/gmem_/glist_). The relay layer uses this only to tag
# structured [GROUP] diagnostics — group workflow stalls must be pinpointable
# from device logs alone.
def is_group_sub_id(sub_id):
    """True for the group-page sub ids (gmeta_/gmemset_/gtl_/gmem_/glist_).
    Prefix tuple is inline on purpose: AST-extraction test harnesses bind
    this function alone — a module-level constant would NameError there."""
    prefixes = ("gmeta_", "gmemset_", "gtl_", "gmem_", "glist_")
    return isinstance(sub_id, str) and sub_id.startswith(prefixes)


def sub_closed_reopenable(reason):
    """True when a relay's CLOSED reason is an idle/timeout sweep (khatru and
    semisol relays send 'closed: timeout') rather than a policy refusal.
    Idle-closed LIVE subs are re-REQ'd with the same filter (the main feed's
    fresh_* poll pattern); rate-limited/auth/payment refusals stay closed so
    the client never feeds a banning relay (issue #26 rule)."""
    r = (reason or "").lower()
    return "timeout" in r or "idle" in r or "closed" in r


RECONNECT_BACKOFF_START = 2.0  # s; randomized exponential, capped below
RECONNECT_BACKOFF_MAX = 60.0
IDLE_RELAY_TIMEOUT = 300.0  # s of zero relay traffic before idle disconnect

# relay-keepalive-v1 (spec docs/specs/relay-keepalive-v1.md): WS control-frame
# keepalive for every relay socket. A half-open socket (carrier NAT drop,
# phone sleep) keeps is_connected True forever and the 300 s sweep can never
# notice it; the websocket-client ping thread detects one within
# interval + 2*timeout. Defaults follow the NWC precedent (PR #168, same
# socket class, same proxy stack).
RELAY_PING_INTERVAL_S = 30
RELAY_PING_TIMEOUT_S = 10
RELAY_PING_INTERVAL_FLOOR_S = 15  # never ping more often (battery + NAT courtesy)
RELAY_PING_INTERVAL_CEIL_S = 60  # never slower than the NWC-proven default


def relay_ping_params(doc):
    """(ping_interval, ping_timeout) for a cached NIP-11 doc (spec §2.2).

    A relay advertising ``limitation.idle_timeout = T`` may drop idle clients
    after T s, so ping every ``clamp(T // 2, FLOOR, CEIL)`` — at least two
    pings per idle window. Everything else uses the NWC-proven 30/10 default.
    ``idle_timeout`` is NOT a normative NIP-11 field (spec §2.2 standardness
    note: canonical NIP-11 + 4 live relays verified 2026-12-19 advertise
    neither), so the default path is the effective one today and the hook is
    a forward-compatible no-op. ``doc`` must come from the cache-only seam
    ``NostrRelay._nip11_cached_doc()`` — never a network fetch (invariant I6).
    Hard invariant: websocket-client raises unless interval > timeout > 0
    (websocket/_app.py:341-346).
    """
    interval = RELAY_PING_INTERVAL_S
    try:
        idle = (doc or {}).get("limitation", {}).get("idle_timeout")
        if isinstance(idle, int) and not isinstance(idle, bool) and idle > 0:
            interval = max(
                RELAY_PING_INTERVAL_FLOOR_S, min(idle // 2, RELAY_PING_INTERVAL_CEIL_S)
            )
    except (AttributeError, TypeError):
        interval = RELAY_PING_INTERVAL_S
    timeout = RELAY_PING_TIMEOUT_S
    assert interval > timeout > 0  # websocket-client hard validation
    return interval, timeout


# DM freshness poll (DM-UX): opening any other feed CLOSEs dm_sub —
# RelayConnection.subscribe closes the previous sub_id when a different one
# opens — so without this a new DM only surfaces on a manual refresh. One
# snapshot REQ per relay per interval is ~1 REQ/min, two orders of magnitude
# below relay rate limits (nos.lol bans at 200 REQ/10 s per IP).
DM_POLL_INTERVAL = 60  # s between kind-4 re-REQs while logged in
DM_POLL_SINCE_SLACK = 120  # s of overlap re-fetch; dedup absorbs the repeats

# tor-v1-status (spec gnostr-tor-onion-support-v1 §A.2): fixed retry while
# DOWN is one 4-byte probe — negligible; and this many consecutive
# proxy-refused/unreachable connect failures on onion relays while REACHABLE
# is treated as proxy-died evidence and re-triggers the probe (A.2.1 item 5).
TOR_RETRY_INTERVAL = 30  # s
TOR_ONION_FAILURE_REPROBE = 3

# --- Startup ingestion batching (spec gnostr-startup-2) ---
# The startup relay burst (feed backfill + freshness REQ + DM poll +
# kind-9735 zap history) used to mean one INSERT+commit (fsync) per event
# under the single shared DB lock: hundreds of fsyncs serialized the main
# thread's switch_feed read behind the write storm — the reported startup
# hang. Plain ingestion events now buffer in a flush window and land with
# ONE executemany+commit (see _buffer_event); WAL (database.init_db) keeps
# readers unblocked between flushes.
EVENT_BATCH_SIZE = 50  # events buffered before a synchronous flush
EVENT_BATCH_FLUSH_MS = 200  # main-thread flush window for a lone straggler


def merge_engagement_base(metrics, tallies):
    """max-merge DB engagement tallies into the session metrics map in place
    (DB-SEEDED-METRICS, audit t_f330cafe Q3).

    The live metrics path keeps incrementing on top of the seeded base; max()
    prevents double counting when the same events are replayed live (thread
    open re-fetches what the DB already holds) after the seed. The per-emoji
    'reactions' tally (EMOJI-TALLY, audit item 3) rides the same rule: max
    per emoji, never a lower bound.
    """
    for eid, t in tallies.items():
        cur = metrics.get(eid)
        if cur is None:
            metrics[eid] = dict(t)
            if metrics[eid].get("reactions"):
                # never alias the caller's dict — live increments mutate it
                metrics[eid]["reactions"] = dict(metrics[eid]["reactions"])
        else:
            for k in ("likes", "reposts", "replies"):
                if t[k] > cur[k]:
                    cur[k] = t[k]
        rx = t.get("reactions")
        if rx:
            dst = metrics[eid].setdefault("reactions", {})
            for em, n in rx.items():
                if n > dst.get(em, 0):
                    dst[em] = n


# --- NIPW1126-P1 subscribe guard (spec nipw1126-p1-final-v1 §subscribe_guard)
# Module-level on purpose: the AST-extract harnesses (test_relay_usage_economy,
# test_group_fix3, ...) bind NostrRelay methods onto plain fake selves, and
# auto-bind module-level functions they reference. Instance state is
# materialized on demand so a fake created before this guard existed still
# drives the REAL planning code.
def relay_chunk_ids_for(relay, sub_id):
    """Chunk ids currently open for a base sub_id (the id itself when the REQ
    was never chunked: a REQ that fits keeps its own id, chunk 0 == base)."""
    maps = getattr(relay, "_chunks_by_base", None)
    return list((maps or {}).get(sub_id) or [sub_id])


def relay_send_req_chunks(relay, sub_id, filters, snapshot=False):
    """plan_chunks before ws.send (spec §subscribe_guard). Uses the sentinel's
    CACHED capability only — the hot REQ path must never block on a NIP-11 doc
    fetch (groups.fetch_nip11 owns the single TTL cache; peek_nip11 reads it).
    A REQ that fits the relay budget goes out byte-identical (R1); an
    authors-heavy REQ goes out as chunk REQs in original authors order, each
    chunk id registered for EOSE/CLOSE so a refusal or idle sweep is seen per
    chunk. Returns the ids actually sent."""
    sentinel = getattr(gnostr, "relay_sentinel", None)
    flist = filters if isinstance(filters, list) else [filters]
    maps = getattr(relay, "_chunks_by_base", None)
    if maps is None:
        maps = relay._chunks_by_base = {}
    rev = getattr(relay, "_chunk_base", None)
    if rev is None:
        rev = relay._chunk_base = {}
    if sentinel is None:
        # House-fake gnostr without the sentinel: legacy single REQ, unchanged
        # bytes. On device gnostr.relay_sentinel always exists (imported in
        # gnostr/__init__.py).
        wire = json.dumps(["REQ", sub_id] + flist)
        try:
            relay.ws.send(wire)
        except Exception:
            return []
        relay.active_sub_ids.add(sub_id)
        maps[sub_id] = [sub_id]
        rev[sub_id] = sub_id
        if snapshot:
            relay.snapshot_ids.add(sub_id)
        return [sub_id]
    cap = sentinel.cached_capability(getattr(relay, "url", ""))
    sent = []
    try:
        chunks = sentinel.plan_chunks(sub_id, flist, cap)
    except Exception as e:
        # Both budgets cannot hold this filter at once (an authors slice that
        # needs more chunks than the relay's max_subscriptions AND more bytes
        # per chunk than its max_message_length). Shipping it unchunked would
        # break the very guard the chunker exists for, so the REQ is refused
        # here: nothing goes out, no ids are registered, and the normal
        # retry/backfill path can ask for a smaller slice.
        print(
            f"⚠️ [chunk-guard] REQ {sub_id} refused on "
            f"{getattr(relay, 'url', '?')}: {e}"
        )
        return []
    for cid, wire in chunks:
        try:
            relay.ws.send(wire)
        except Exception:
            continue
        sent.append(cid)
        relay.active_sub_ids.add(cid)
        rev[cid] = sub_id
        if snapshot:
            relay.snapshot_ids.add(cid)
    if snapshot and sub_id not in sent:
        relay.snapshot_ids.discard(sub_id)  # re-clamped away by chunking
    maps[sub_id] = sent
    return sent


# RELAY-ROLES card: NIP-50 full-text search fan-out. Search REQs are
# snapshot subs (auto-close on EOSE); a query is finalized when every
# search-role relay has echoed EOSE for it or after the wall-clock cap.
NIP50_SEARCH_TIMEOUT_S = 10
NIP50_RESULTS_LIMIT = 30


# GNOSTR-RELAYCFG-R3 (spec relay-config-ordering-truth-v1 §4): the §D pull
# and the autosync tick open an own-kind-10002 COLLECT window. It closes when
# every relay that received the REQ has echoed EOSE or when this wall-clock
# cap fires (house settle pattern: NIP50_SEARCH_TIMEOUT_S,
# _arm_longform_timeout). Inside the window events are candidates only — the
# reconcile runs once, against the newest-across-relays event.
RELAYCFG_PULL_WINDOW_S = 5.0


# --- req-budget-v1: per-connection concurrent-sub budget engine -------------
# The whole budget lives here as module functions so the seam test can
# AST-extract them against a fake relay (house pattern, cf.
# tests/test_relay_usage_economy.py). Every relay attribute is read through
# getattr with a lazy default so a SimpleNamespace fake carrying only
# {url, active_sub_ids, ws} drives the whole ladder. See docs/specs/
# req-budget-v1.md §2/§3/§4.


def sub_budget(url):
    """Per-connection concurrent-sub budget for `url` (spec §2.1):
    NIP-11 max_subscriptions - SUB_BUDGET_MARGIN, floored at SUB_BUDGET_FLOOR;
    relays that omit the cap get SUB_BUDGET_UNDECLARED. Reads only the cached
    NIP-11 (never a network call on the REQ hot path)."""
    sentinel = getattr(gnostr, "relay_sentinel", None)
    declared = None
    if sentinel is not None:
        try:
            cap = sentinel.cached_capability(url)
            declared = (getattr(cap, "limits", None) or {}).get("max_subscriptions")
        except Exception:
            declared = None
    if isinstance(declared, int) and declared > 0:
        return max(SUB_BUDGET_FLOOR, declared - SUB_BUDGET_MARGIN)
    return SUB_BUDGET_UNDECLARED


def _budget_chunk_count(relay, sub_id, filters):
    """How many REQ chunks a sub will occupy (spec §2.5: plan_chunks runs
    first; admission requires free >= n_chunks). 1 when no sentinel is wired."""
    sentinel = getattr(gnostr, "relay_sentinel", None)
    if sentinel is None:
        return 1
    try:
        cap = sentinel.cached_capability(getattr(relay, "url", ""))
        flist = filters if isinstance(filters, list) else [filters]
        chunks, _meta = sentinel.plan_chunks(sub_id, flist, cap)
        return max(1, len(chunks))
    except Exception:
        return 1


def _subscribe_kwargs(relay, extra):
    """req-budget-v1: drop subscribe() kwargs the target relay does not accept.
    Older ast-extracted fakes in the suites predate the `cls` argument (and some
    predate `exclusive`); the real NostrRelay accepts both. Passing only the
    supported kwargs keeps those fakes running their pre-budget path untouched."""
    try:
        params = inspect.signature(relay.subscribe).parameters
    except (TypeError, ValueError):
        return dict(extra)
    if any(p.kind == p.VAR_KEYWORD for p in params.values()):
        return dict(extra)
    return {k: v for k, v in extra.items() if k in params}


def _budget_record_admit(relay, base_sub_id, cls):
    """Remember an admitted sub's class + admission order (for the eviction
    ladder). The send path populates active_sub_ids; this only tracks class."""
    clsmap = getattr(relay, "_sub_cls", None)
    if clsmap is None:
        clsmap = {}
        setattr(relay, "_sub_cls", clsmap)
    seqmap = getattr(relay, "_sub_admit_seq", None)
    if seqmap is None:
        seqmap = {}
        setattr(relay, "_sub_admit_seq", seqmap)
    seq = getattr(relay, "_sub_seq", 0) + 1
    setattr(relay, "_sub_seq", seq)
    clsmap[base_sub_id] = cls
    seqmap[base_sub_id] = seq


def _budget_forget(relay, base_sub_id):
    """Drop class/seq tracking when a sub closes (handle_sub_closed / close_sub)."""
    for attr in ("_sub_cls", "_sub_admit_seq"):
        m = getattr(relay, attr, None)
        if m is not None:
            m.pop(base_sub_id, None)


def _budget_close_base(relay, base):
    """Close every open chunk id belonging to `base` (chunk ids are the base
    clamped at 60 chars plus a '_NN' suffix; id 0 keeps the base — cf.
    relay_sentinel.plan_chunks). Sends CLOSE, drops collectors, surfaces a
    refused LIVE sub through the existing seam. Returns slots freed."""
    active = getattr(relay, "active_sub_ids", None)
    if active is None:
        return 0
    ids = [i for i in list(active) if i == base or str(i).startswith(base + "_")]
    ws = getattr(relay, "ws", None)
    for i in ids:
        active.discard(i)
        if ws is not None:
            try:
                ws.send(json.dumps(["CLOSE", i]))
            except Exception:
                pass
    live = getattr(relay, "live_subs", None)
    was_live = bool(live) and base in live
    if live is not None:
        live.discard(base)
    watch = getattr(relay, "_sub_watch", None)
    if watch is not None:
        for i in ids:
            watch.pop(i, None)
        watch.pop(base, None)
    _budget_forget(relay, base)
    if was_live:
        cb = getattr(relay, "on_sub_closed", None)
        if callable(cb):
            try:
                cb(getattr(relay, "url", ""), base, "sub budget eviction", None)
            except Exception:
                pass
    return len(ids)


def _budget_evict(relay, need):
    """Evict admitted class-4 then class-3 subs (newest first) until `need`
    slots free (spec §3 rule 2). Mandatory classes are never evicted. Returns
    slots freed (may be < need when nothing is evictable)."""
    clsmap = getattr(relay, "_sub_cls", None) or {}
    seqmap = getattr(relay, "_sub_admit_seq", None) or {}
    cands = [b for b, c in clsmap.items() if c > CLS_MANDATORY_MAX]
    # (cls, seq) descending => class 4 before class 3, newest before oldest.
    cands.sort(key=lambda b: (clsmap[b], seqmap.get(b, 0)), reverse=True)
    freed = 0
    for b in cands:
        if freed >= need:
            break
        freed += _budget_close_base(relay, b)
    return freed


def _budget_surface(relay):
    """Route a sub_limit event to the client surfacing seam (throttled there)."""
    cb = getattr(relay, "on_sub_limit", None)
    if callable(cb):
        try:
            cb(getattr(relay, "url", ""))
        except Exception:
            pass


def budget_admit(relay, base_sub_id, cls, n_chunks=1, filters=None, snapshot=False):
    """Single admission decision at the REQ-send choke point (spec §2.5/§3).
    Returns 'admitted' (caller sends the REQ), 'queued' (parked/queued here —
    do NOT send), or 'dropped'. Occupancy is len(active_sub_ids); the caller
    adds the chunk ids to active_sub_ids when it actually sends."""
    budget = sub_budget(getattr(relay, "url", ""))
    active = getattr(relay, "active_sub_ids", None)
    occupancy = len(active) if active is not None else 0
    free = budget - occupancy
    if free >= n_chunks:
        _budget_record_admit(relay, base_sub_id, cls)
        return "admitted"
    need = n_chunks - free
    if cls <= CLS_MANDATORY_MAX:
        # Mandatory: evict lower classes (4 then 3, newest first) to make room.
        if _budget_evict(relay, need) >= need:
            _budget_record_admit(relay, base_sub_id, cls)
            return "admitted"
        # Nothing evictable: park with a bounded wait (never send into a full
        # relay). Dropped + surfaced by budget_sweep after SUB_BUDGET_PARK_S.
        parked = getattr(relay, "_budget_parked", None)
        if parked is None:
            parked = {}
            setattr(relay, "_budget_parked", parked)
        parked[base_sub_id] = {
            "cls": cls,
            "ts": time.monotonic(),
            "n_chunks": n_chunks,
            "filters": filters,
            "snapshot": snapshot,
        }
        return "queued"
    # Optional class: enqueue by (cls, FIFO) with a TTL (spec §3 table).
    q = getattr(relay, "_budget_queue", None)
    if q is None:
        q = []
        setattr(relay, "_budget_queue", q)
    q.append(
        {
            "sub_id": base_sub_id,
            "cls": cls,
            "n_chunks": n_chunks,
            "ts": time.monotonic(),
            "filters": filters,
            "snapshot": snapshot,
        }
    )
    return "queued"


def _budget_drain(relay):
    """Admit parked/queued subs opportunistically when a slot frees (spec §3
    'admitted opportunistically when a slot frees', §4.3 parked replay). Sends
    their REQs directly (they already carry filters)."""
    ws = getattr(relay, "ws", None)
    if ws is None or not getattr(relay, "is_connected", False):
        return
    budget = sub_budget(getattr(relay, "url", ""))
    parked = getattr(relay, "_budget_parked", None) or {}
    q = getattr(relay, "_budget_queue", None) or []
    items = [(v["cls"], v["ts"], base, v) for base, v in parked.items()]
    items += [(it["cls"], it["ts"], it["sub_id"], it) for it in q]
    items.sort(key=lambda t: (t[0], t[1]))  # class asc, then FIFO
    for cls, _ts, base, v in items:
        active = getattr(relay, "active_sub_ids", None)
        free = budget - (len(active) if active is not None else 0)
        if free < v.get("n_chunks", 1):
            break
        filters = v.get("filters")
        parked.pop(base, None)
        for it in list(q):
            if it["sub_id"] == base:
                q.remove(it)
        if filters is None:
            continue
        try:
            relay_send_req_chunks(
                relay, base, filters, snapshot=v.get("snapshot", cls >= 3)
            )
            _budget_record_admit(relay, base, cls)
        except Exception:
            pass


def budget_sweep(relay, now=None):
    """Expire TTL'd queued subs and timed-out parked subs (drop + surface via
    §6), then drain any that now fit. Callable on an injected clock so the seam
    test exercises expiry deterministically. Returns True if anything surfaced."""
    now = time.monotonic() if now is None else now
    surfaced = False
    q = getattr(relay, "_budget_queue", None)
    if q:
        keep = []
        for it in q:
            ttl = CLS_TTL.get(it["cls"], 0.0)
            if now - it["ts"] >= ttl:
                _budget_surface(relay)
                surfaced = True
            else:
                keep.append(it)
        setattr(relay, "_budget_queue", keep)
    parked = getattr(relay, "_budget_parked", None)
    if parked:
        live = getattr(relay, "live_subs", None)
        for base in list(parked):
            if now - parked[base]["ts"] >= SUB_BUDGET_PARK_S:
                del parked[base]
                if live is not None:
                    live.discard(base)
                _budget_surface(relay)
                surfaced = True
    _budget_drain(relay)
    return surfaced


class NostrRelay(GObject.Object):
    def __init__(
        self,
        url,
        on_event,
        on_status,
        on_ok=None,
        on_eose=None,
        on_connect_error=None,
        on_sub_closed=None,
        on_closed_any=None,
        on_sub_limit=None,
        sign_auth=None,
    ):
        super().__init__()
        self.url = url
        self.on_event = on_event
        self.on_status = on_status
        self.on_ok = on_ok or (lambda *a: None)
        self.on_eose = on_eose
        # tor-v1 (spec §A.2.1 item 5): onion relays report connect errors here
        # so the client can count proxy-died evidence and re-probe.
        self.on_connect_error = on_connect_error
        # NIPW-UA 3.7 (spec legible-failures-v1 §4): called as
        # on_sub_closed(url, sub_id, reason) when a LIVE sub was refused and
        # cannot be re-opened — the client turns it into the subscribe-failed
        # signal. Default no-op keeps every older caller unchanged.
        self.on_sub_closed = on_sub_closed or (lambda *a: None)
        # longform-fanin-fix: called as on_closed_any(sub_id, url) for EVERY
        # CLOSED frame (refusal or idle sweep), live or snapshot. The longform
        # one-shot fan-in counts a CLOSED relay as answered so one refusing
        # relay cannot force the fetch to the timeout backstop.
        self.on_closed_any = on_closed_any
        self.ws = None
        self.is_connected = False
        self.sub_id = None
        self.active_sub_ids = set()  # sub_ids actually opened on THIS relay
        self.request_queue = []
        self.queued_sub_ids = set()  # dedup: sub_ids already waiting in queue
        self._recent_reqs = {}  # sub_id -> monotonic ts (windowed REQ dedup)
        # DM-3 resilient publish: EVENTs aimed at this relay while it was down,
        # flushed on open (fallback relays get connected mid-retry and need
        # their send to survive until the socket is live).
        self.publish_queue = []
        self.is_processing_queue = False
        self.snapshot_ids = set()  # Track subscriptions that should close on EOSE
        # Live (non-snapshot) subscriptions, sub_id -> filters. A reconnect
        # used to silently drop every live sub (sub_following, dm_sub) until
        # the next manual feed switch — DMs stopped arriving after a flap.
        # Reconnect now replays these through the rate-limited queue.
        self.live_subs = {}
        # NIPW1126-P1 subscribe guard (spec §subscribe_guard): the chunk ids
        # actually REQ'd per base sub_id (base -> [cid]) and the reverse map
        # (cid -> base) used by EOSE/CLOSED bookkeeping. Chunk ids are the
        # base clamped at 60 chars plus a '_NN' suffix (id 0 keeps the base).
        self._chunks_by_base = {}
        self._chunk_base = {}
        # REQ rate limiting (issue #26): token bucket refilled at
        # REQ_RATE_LIMIT/s; the queue worker sleeps instead of bursting past
        # a relay's per-IP REQ cap (nos.lol bans at 200 REQ/10 s per IP).
        self._tokens = float(REQ_BURST)
        self._last_refill = time.monotonic()
        # Reconnect backoff (issue #26): randomized exponential so a fleet of
        # gnostr clients behind one CGNAT address does not re-thunder the
        # relay in lockstep after a flap. Reset on a successful CONNECTED.
        self._backoff = RECONNECT_BACKOFF_START
        self._last_attempt = 0.0
        self._last_traffic = time.monotonic()  # any inbound message
        self._closed_notified = False  # rate-limit NOTICE surfaced once
        self._idle_closed = False  # parked by the idle sweep (issue #26)
        # relay-keepalive-v1 §3.4 anti-churn guard: consecutive closes that
        # were ping-timeouts on a connection that NEVER poned. Two strikes
        # disable keepalive for this relay object — a relay that ignores
        # RFC 6455 §5.5.2 must not be churned by our own pings (behavior
        # falls back to pre-spec: the 300 s sweep remains the safety net).
        self._ping_strikes = 0
        self._ping_disabled = False
        self._last_close_ping_timeout = False
        # NIPW-P3-HARDEN: bounded re-REQ counter per sub (idle-close sweeps
        # must not loop unbounded against a relay that keeps closing us).
        self._reopen_counts = {}
        # NIPW-P3-FIX-3 (Bug B): True once this relay has demanded NIP-42
        # auth on this connection (CLOSED/OK 'auth-required', or — since
        # GNOSTR-AUTH42 — an up-front bare-token AUTH frame like buzz's).
        # Sticky for the relay OBJECT (survives restart()): it is the input
        # to the reconnect pre-warm and to read-role fan-out, which skips a
        # relay that is demanded-but-not-yet-authenticated instead of
        # re-failing on every communities visit.
        self._auth_required = False
        # NIP-42 AUTH client (spec nipw2026-1210-nip42-auth-v1). sign_auth is
        # the owning client's signing funnel (callable unsigned_event ->
        # signed event, or None); None = this relay can never AUTH and the
        # skip-gated-relay fallback above stands. All state below is PER
        # CONNECTION — the challenge token is single-use, so on_open resets
        # it and a gated refusal re-triggers the cycle.
        self._sign_auth = sign_auth
        self._authenticated = False  # AUTH OK'd on THIS connection
        self._auth_event_id = None  # id of the AUTH event awaiting OK
        self._auth_inflight = False  # AUTH sent, ack not yet seen
        self._auth_inflight_ts = 0.0  # monotonic when the AUTH went out
        self._auth_pending_events = []  # EVENTs rejected auth-required (§4)
        self._auth_pending_reqs = {}  # base sub_id -> filters, same (§4)
        self._auth_solicits = 0  # challenge REQs sent this connection
        self._recent_events = []  # [(id, event)] recently sent EVENTs
        # GNOSTR-AUTH42: buzz answers its own socket with ["AUTH", <token>]
        # BEFORE any CLOSED/OK. Sticky (per relay object) once seen: the
        # reconnect path then waits for that token instead of firing the
        # empty-filter solicit, which buzz would bounce as 'auth-required'.
        self._auth_upfront_token = False
        self._auth_gate_until = 0.0  # monotonic deadline the REQ queue holds to
        # RELAY-ROLES: per-sub one-shot collectors, sub_id -> cb(event).
        # A collector fires on every EVENT arriving for that sub_id in
        # parallel with the normal on_event flow (used by NIP-50 search to
        # collect per-query results with exact attribution). Self-cleans on
        # EOSE/CLOSED; watch_sub() registers.
        self._sub_watch = {}
        # req-budget-v1: sub_limit surfacing seam (a 'too many concurrent REQs'
        # NOTICE, a local budget drop, or a §4.3 parked event). The client wires
        # it to the throttled subscribe-failed path; getattr-guarded default so
        # ast-extracted fakes that predate the hook keep constructing.
        self.on_sub_limit = on_sub_limit or (lambda *a: None)
        # Per-connection concurrent-sub budget state (spec §3). _sub_cls /
        # _sub_admit_seq track admitted subs for the eviction ladder;
        # _budget_queue holds over-budget optional-class subs (TTL);
        # _budget_parked holds mandatory subs that could not evict (§3.1) and
        # §4.3 replay overflow. All lazily created by the budget engine.
        self._sub_cls = {}
        self._sub_admit_seq = {}
        self._sub_seq = 0
        self._budget_queue = []
        self._budget_parked = {}
        # FEED-BACKOFF: relay-provided rate-limit backoff. A 'rate-limited:
        # ... retry in Ns' OK/CLOSED records a per-relay deadline; REQs and
        # EVENTs aimed at this relay while inside it are PARKED (coalesced,
        # last wins) and replayed at expiry — the same park-then-replay shape
        # as the NIP-42 auth parking above, keyed on the deadline instead of
        # an AUTH OK. Per relay OBJECT (survives reconnects: that is the
        # point — the storm is reconnect -> burst -> rate-limit -> reconnect).
        self._rate_backoff_until = 0.0  # monotonic deadline (0 = inactive)
        self._rate_pending_reqs = {}  # base sub_id -> filters (park order)
        self._rate_pending_events = {}  # event_id -> event (park order)
        self._rate_replay_source = None  # GLib.timeout id (one per relay)
        # FEED-BACKOFF: reconnect REQ fan-out smoother (see REQ_FANOUT_RATE).
        self._fanout_queue = []  # [(sub_id, filters)] waiting for a slot
        self._fanout_window = 0.0  # monotonic start of the current 1 s window
        self._fanout_sent = 0  # replay REQs released in the current window
        self._fanout_source = None  # GLib.timeout id while draining
        self._fanout_dropped = False  # drop-oldest logged once per overflow

    def _refill_tokens(self):
        now = time.monotonic()
        self._tokens = min(
            float(REQ_BURST), self._tokens + (now - self._last_refill) * REQ_RATE_LIMIT
        )
        self._last_refill = now
        return now

    def _next_send_wait(self):
        """Seconds to sleep before the next REQ is legal (0 if a token is
        available; consumes the token)."""
        self._refill_tokens()
        if self._tokens >= 1.0:
            self._tokens -= 1.0
            return 0.0
        return (1.0 - self._tokens) / REQ_RATE_LIMIT

    def watch_sub(self, sub_id, cb):
        """RELAY-ROLES: register a per-event collector for one sub_id (used
        by the NIP-50 search fan-out). Fires cb(event) on every EVENT for
        that sub in parallel with the normal on_event flow; self-cleans on
        EOSE/CLOSED (see on_msg)."""
        self._sub_watch[sub_id] = cb

    def _consume_watch(self, sub_id, event):
        """RELAY-ROLES seam: return True when a per-sub collector owns this
        EVENT (see watch_sub). Watched subs CONSUME their events so search
        result sets never reach the feed/metrics path; unconsumed events
        take the normal on_event route. A collector that raises must not
        kill the whole connection's message handler — log and still count
        the event as consumed (it belongs to that sub, not the feed)."""
        w = getattr(self, "_sub_watch", None)
        if not w:
            return False
        cb = w.get(sub_id)
        if cb is None:
            return False
        try:
            cb(event)
        except Exception:
            print(f"❌ ERROR [{self.url}] watch collector failed for {sub_id}:")
            traceback.print_exc()
        return True

    def start(self):
        def on_msg(ws, m):
            self._last_traffic = time.monotonic()
            try:
                d = json.loads(m)
                if d[0] == "EVENT":
                    # RELAY-ROLES: watched subs CONSUME their events — the
                    # per-sub collector (NIP-50 search) owns the result set
                    # and keeps it out of the feed/metrics path; only
                    # unconsumed events take the normal on_event route.
                    # _consume_watch is a method (not inline) so tier-1
                    # harnesses can pin the seam.
                    if not self._consume_watch(d[1], d[2]):
                        self.on_event(d[2])
                elif d[0] == "OK":
                    # NIP-01: ["OK", <event_id>, <true|false>, <message>]
                    ok = gnostr.nostr_utils.parse_ok_message(d)
                    if not ok:
                        pass
                    elif ok[0] == getattr(self, "_auth_event_id", None):
                        # NIP-42 §4: the OK for our own AUTH event settles
                        # the auth state machine; it is not publish
                        # bookkeeping and never reaches on_ok. getattr guard:
                        # ast-extracted fakes in older suites predate this
                        # seam (their auth id is always None anyway).
                        h = getattr(self, "_handle_auth_ok", None)
                        if callable(h):
                            h(ok[1], ok[2])
                    else:
                        parked = False
                        if not ok[1]:
                            # FEED-BACKOFF: a rejected OK carrying
                            # 'rate-limited: ... retry in Ns' arms the
                            # per-relay backoff deadline; later REQs/EVENTs
                            # park until it expires. getattr guard (house
                            # rule): ast-extracted fakes predate this seam.
                            rl = getattr(self, "_note_rate_limit", None)
                            if callable(rl):
                                rl(ok[2])
                        if not ok[1] and gnostr.auth42.auth_required_reason(ok[2]):
                            # NIP-42 §4: an EVENT we just sent was rejected
                            # auth-required — park it for re-publish after
                            # AUTH (returns False when auth is impossible,
                            # and the honest failure surfaces via on_ok).
                            d2 = getattr(self, "_defer_event_for_auth", None)
                            if callable(d2):
                                parked = bool(d2(ok[0]))
                        if not parked:
                            self.on_ok(ok[0], ok[1], ok[2], self.url)
                elif d[0] == "EOSE":
                    sub_id = d[1]
                    if sub_id in self.snapshot_ids:
                        # Auto-close snapshot subscription
                        # print(f"DEBUG [{self.url}] Closing Snapshot {sub_id}")
                        self.ws.send(json.dumps(["CLOSE", sub_id]))
                        self.snapshot_ids.remove(sub_id)
                        # NIPW1126-P1: snapshot REQs are tracked per chunk.
                        b = getattr(self, "_chunk_base", {}).pop(sub_id, None)
                        if b is not None:
                            tracked = getattr(self, "_chunks_by_base", {}).get(b)
                            if tracked is not None:
                                tracked[:] = [c for c in tracked if c != sub_id]
                    if self.on_eose:
                        self.on_eose(sub_id, self.url)
                    # RELAY-ROLES: a per-sub collector (NIP-50 search) is
                    # done once its sub EOSEs — drop it so the map cannot
                    # grow across queries.
                    w = getattr(self, "_sub_watch", None)
                    if w:
                        w.pop(sub_id, None)
                elif d[0] == "CLOSED":
                    # NIP-01: ["CLOSED", <sub_id>, <message>]. The relay
                    # refused the subscription (rate limit, full) or swept
                    # it idle. Heavy clients in issue #26 all ignore this and
                    # keep re-firing the same REQ — the ban spiral. Here:
                    # drop the sub, surface rate-limit closures once per
                    # connection, and re-REQ idle/timeout sweeps (see
                    # handle_sub_closed).
                    sub_id = d[1] if len(d) > 1 else ""
                    reason = d[2] if len(d) > 2 else ""
                    # RELAY-ROLES: a refused/swept search sub must not leave
                    # its collector behind (EOSE may never come).
                    w = getattr(self, "_sub_watch", None)
                    if w:
                        w.pop(sub_id, None)
                    self.handle_sub_closed(sub_id, reason)
                    # longform-fanin-fix: a CLOSED is that relay's terminal
                    # answer for the sub — feed the longform fan-in (which
                    # guards unknown/settled subs itself) so a refusal or
                    # idle sweep counts instead of burning the 12 s backstop.
                    cb_any = getattr(self, "on_closed_any", None)
                    if cb_any:
                        cb_any(sub_id, self.url)
                elif d[0] == "NOTICE":
                    print(f"NOTICE [{self.url}]: {d[1]}")
                    # NIP-42 §1: a NOTICE starting 'Challenge: ' carries the
                    # kind-22242 challenge event. getattr guard: ast-extracted
                    # fakes in older suites predate this seam.
                    h = getattr(self, "_maybe_handle_challenge", None)
                    if callable(h):
                        h(d[1] if len(d) > 1 else "")
                    # req-budget-v1 §6: a subscription-path NOTICE ('too many
                    # concurrent REQs' / 'rate limit') is a sub_limit event.
                    # getattr guard (house rule): ast-extracted fakes predate it.
                    sl = getattr(self, "_maybe_surface_sub_limit", None)
                    if callable(sl):
                        sl(d[1] if len(d) > 1 else "")
                elif d[0] == "AUTH":
                    # NIP-42: a relay carries its AUTH demand in an AUTH
                    # frame — either a signed kind-22242 challenge event or
                    # a bare token (buzz sends ["AUTH", <hex>] UP-FRONT at
                    # socket open, before any CLOSED; GNOSTR-AUTH42 answers
                    # it the moment it lands — the frame IS the demand).
                    h = getattr(self, "_maybe_handle_auth_frame", None)
                    if callable(h):
                        h(d[1] if len(d) > 1 else None)
            except Exception:
                print(f"❌ ERROR [{self.url}] Message Handler Failed:")
                print(f"   Msg: {m[:100]}...")
                traceback.print_exc()

        def on_open(ws):
            self.is_connected = True
            self._backoff = RECONNECT_BACKOFF_START  # flap counter resets
            self._closed_notified = False
            self._last_traffic = time.monotonic()
            # GNOSTR-AUTH42: on a relay known to speak bare-token AUTH
            # (buzz sends its token unasked at socket open), hold the REQ
            # queue until that token is answered — REQs racing the AUTH OK
            # get bounced with an auth-required CLOSED, the NOTICE noise
            # this gate exists to remove. getattr guard (house rule):
            # ast-extracted relay fakes predate the gate seam.
            arm = getattr(self, "_arm_auth_gate", None)
            if callable(arm):
                arm()
            GLib.idle_add(self.on_status, self.url, ConnectionState.CONNECTED)
            # Replay live subscriptions that were open before the flap
            # (issue #26: reconnect used to drop sub_following/dm_sub until
            # the next manual feed switch — DMs silently stopped arriving).
            # Snapshots are excluded: they already closed at their EOSE.
            # req-budget-v1 §4.2: replay in class-priority order (feed > DM >
            # group > search > rank) so the budget admits the mandatory subs
            # first and the overflow optional subs park instead of the reverse.
            _lcls = getattr(self, "_live_cls", {})
            # FEED-BACKOFF: replay through the fan-out smoother (at most
            # REQ_FANOUT_RATE REQs/s per relay; the rest drain on a timer).
            # getattr guard (house rule): ast-extracted relay fakes predate
            # the smoother and keep the direct queue path.
            _replay = getattr(self, "_replay_enqueue", self._enqueue)
            for sid, filters in sorted(
                self.live_subs.items(), key=lambda kv: _lcls.get(kv[0], 0)
            ):
                _replay(sid, filters)
            self.process_queue()
            self._flush_publish_queue()
            # NIP-42: the challenge token is single-use, so auth state is PER
            # CONNECTION — reset it here. If this relay is known-gated (live
            # refusal from a previous connection, or cached NIP-11
            # limits.auth_required), solicit a challenge up front so the
            # first REQ round does not have to fail first (spec OQ-b).
            reset = getattr(self, "_reset_auth_state", None)
            if callable(reset):
                reset()

        def on_err(ws, e):
            self.is_connected = False
            # relay-keepalive-v1 §3.4: websocket-client surfaces a missed pong
            # as WebSocketTimeoutException("ping/pong timed out") here before
            # on_close fires; flag it so the strikes guard can classify it.
            if "ping/pong timed out" in str(e):
                self._last_close_ping_timeout = True
            if self.on_connect_error:
                try:
                    self.on_connect_error(e)
                except Exception:
                    pass
            # GNOSTR-RELAYSTATUS-FIX: park a plain-language reason, not the raw
            # websocket exception — _handle_status stores `details` into
            # relay_last_error and the status-bar popover renders it verbatim,
            # so it must read like a sentence. The raw text stays in the
            # Settings relay log.
            try:
                from .failure_copy import connect_error_text

                detail = connect_error_text(e)
            except Exception:
                detail = str(e) or "Connection problem"
            GLib.idle_add(
                self.on_status,
                self.url,
                ConnectionState(status="WARNING", details=detail),
            )

        def on_close(ws, c, m):
            self.is_connected = False
            if self._idle_closed:
                return  # intentional park, not a failure — keep status quiet
            # relay-keepalive-v1 §3.4 strikes guard: a ping-timeout close on a
            # connection that NEVER poned (last_pong_tm == 0) is a strike; any
            # other close resets the streak. Two consecutive strikes disable
            # keepalive for this relay object — never worse than pre-spec.
            strike = (
                getattr(self, "_last_close_ping_timeout", False)
                and getattr(ws, "last_ping_tm", 0)
                and not getattr(ws, "last_pong_tm", 0)
            )
            self._ping_strikes = getattr(self, "_ping_strikes", 0) + 1 if strike else 0
            if (
                strike
                and self._ping_strikes >= 2
                and not getattr(self, "_ping_disabled", False)
            ):
                self._ping_disabled = True
                print(f"[{self.url}] keepalive disabled (relay never pongs)")
            self._last_close_ping_timeout = False
            GLib.idle_add(self.on_status, self.url, ConnectionState.DISCONNECTED)
            # relay-keepalive-v1 §3.1: a dead socket must not wait for the
            # 300 s sweep — restart() is backoff-gated (issue #26) and a no-op
            # while connected or parked. Backoff is NOT reset here (I4): only
            # CONNECTED and wake() reset it, so a dead relay keeps backing off.
            GLib.idle_add(self.restart)

        self._last_attempt = time.monotonic()
        self.ws = websocket.WebSocketApp(
            self.url,
            on_open=on_open,
            on_message=on_msg,
            on_error=on_err,
            on_close=on_close,
        )
        # SOCKS5 proxy kwargs are read at connect time (not import time) so a
        # Settings change takes effect on the next (re)connect. socks5h =
        # remote DNS: the .onion hostname is sent verbatim to the proxy and
        # Python's getaddrinfo never touches it (spec §3 DNS leak rule).
        proxy_kwargs = proxy_settings.socks_proxy_kwargs()
        # relay-keepalive-v1 §2.3: library ping thread on the SAME kwargs dict
        # as the SOCKS proxy (NWC PR #168 pattern — setdefault so a proxy
        # helper that ever sets these wins). The ping/pong machinery lives in
        # run_forever's own thread and never touches the UI thread (I2); the
        # library consumes pongs internally, so _last_traffic is untouched
        # (I3). Cache-only NIP-11 seam — never a network fetch on this path (I6).
        # getattr guard: ast-extracted test harnesses bind start() to pinned
        # fake selves that predate the keepalive (house convention).
        _cached_doc = getattr(self, "_nip11_cached_doc", None)
        interval, timeout = relay_ping_params(_cached_doc() if _cached_doc else None)
        if not getattr(self, "_ping_disabled", False):
            proxy_kwargs.setdefault("ping_interval", interval)
            proxy_kwargs.setdefault("ping_timeout", timeout)
        threading.Thread(
            target=self.ws.run_forever, kwargs=proxy_kwargs, daemon=True
        ).start()

    def restart(self):
        """Reconnect with randomized exponential backoff (issue #26). Called
        from the periodic check_connections sweep; returns without reconnecting
        while the backoff window is still open, or while the relay is parked
        idle (only explicit activity wakes a parked relay). Randomized jitter
        (0.5x-1.5x) keeps many clients behind one NAT from reconnecting in
        lockstep."""
        if self.is_connected or self._idle_closed:
            return
        wait = self._backoff * random.uniform(0.5, 1.5)
        if time.monotonic() - self._last_attempt < wait:
            return
        self._backoff = min(self._backoff * 2.0, RECONNECT_BACKOFF_MAX)
        self.start()

    def wake(self):
        """Explicit activity on a parked (idle-closed) relay: reconnect now,
        backoff reset — the user asked for something from this relay."""
        if self.is_connected:
            return
        self._idle_closed = False
        self._backoff = RECONNECT_BACKOFF_START
        self.start()

    def close_if_idle(self, now=None):
        """Park the connection if no inbound traffic for IDLE_RELAY_TIMEOUT
        (issue #26: idle relays hold sockets and count against per-IP
        connection caps for nothing — Gossip's idle-disconnect pattern).
        Relays with an open live sub are NOT parked: the user is streaming
        from them (following feed / DM inbox) and parking would delay new
        events. live_subs survive — the next subscribe or request wakes a
        parked relay and replays them."""
        if not self.is_connected or self._idle_closed or self.live_subs:
            return False
        now = now if now is not None else time.monotonic()
        if now - self._last_traffic < IDLE_RELAY_TIMEOUT:
            return False
        self._idle_closed = True
        if self.ws:
            # FREEZE-LEGION: WebSocket.close() defaults to timeout=3 — it
            # sends our close frame then BLOCKS in recv() up to 3 s waiting
            # for the server's reply. check_connections runs on the GTK main
            # thread and sweeps every idle relay, so a fleet of half-open
            # relays (dead Tor circuit: TLS socket, no pending data) froze
            # the Legion UI for 13 s+ in a row of identical handshakes.
            # timeout=0 keeps the hygiene (the close frame still goes out,
            # relays free the slot cleanly) but skips the recv entirely —
            # the reply of a connection we are discarding buys nothing.
            self.ws.close(timeout=0)
        return True

    # Thin delegators to the module-level guard (kept for call-site clarity;
    # the real logic lives at module level so AST-bound fakes share it).
    def _chunk_ids_for(self, sub_id):
        return relay_chunk_ids_for(self, sub_id)

    def _send_req_chunks(self, sub_id, filters, snapshot=False):
        return relay_send_req_chunks(self, sub_id, filters, snapshot=snapshot)

    def _maybe_surface_sub_limit(self, text):
        """req-budget-v1 §6: a subscription-path NOTICE ('too many concurrent
        REQs' / 'rate limit') is a sub_limit event — the relay refused a REQ we
        believed fit. The local budget already stops us sending the offending
        REQ; this catches a relay whose real wall is lower than its NIP-11
        declaration. Routes to the throttled surfacing seam (the client applies
        the shared 10-min per-relay window, §6.2)."""
        rq = getattr(gnostr, "relay_quiet", None)
        if rq is None:
            return
        try:
            kind = rq.classify_sub_notice(text)
        except Exception:
            kind = None
        if kind == "sub_limit":
            _budget_surface(self)

    def subscribe(self, sub_id, filters, snapshot=False, exclusive=True, cls=0):
        # NIP-01: clamp before anything keys on the id (previous-CLOSE,
        # snapshot/live sets, REQ) so CLOSE always matches what was REQ'd.
        sub_id = nip01_sub_id(sub_id)
        # Close the previous subscription before opening a new one, but only if
        # it's actually open on THIS relay. The old code used a single shared
        # self.sub_id and sent CLOSE for IDs the relay didn't recognize, which
        # produced "bad close: invalid subscription id length" NOTICEs and
        # "too many concurrent REQs" — degrading relay communication.
        # NIPW-P3-FIX-3 (Bug A): the single-sub slot exists to serialize the
        # FEED's rotating queries (profile/feed/relay-list swap one REQ per
        # view). Group detail opens FOUR concurrent subs (gmeta/gmemset/gtl/
        # gmem) via subscribe_on_relay — with the swap active, each later REQ
        # CLOSEd the earlier group sub (gmemset closed gmeta, gtl closed
        # gmemset...), and khatru answered the abandoned REQs with CLOSED.
        # Page-level group subs are concurrent by design: exclusive=False.
        if exclusive and self.is_connected and self.sub_id and self.sub_id != sub_id:
            for sid in relay_chunk_ids_for(self, self.sub_id):
                try:
                    self.ws.send(json.dumps(["CLOSE", sid]))
                except Exception:
                    pass
                self.active_sub_ids.discard(sid)
                getattr(self, "_chunk_base", {}).pop(sid, None)
            getattr(self, "_chunks_by_base", {}).pop(self.sub_id, None)
            self.live_subs.pop(self.sub_id, None)  # closed: not replayed

        if snapshot:
            self.snapshot_ids.add(sub_id)
            self.live_subs.pop(sub_id, None)
        else:
            self.live_subs[sub_id] = filters
            self.snapshot_ids.discard(sub_id)

        if exclusive:
            self.sub_id = sub_id

        # req-budget-v1 §3: remember the class so a reconnect replay orders by
        # priority (§4.2) and the worker gate can look it up for queued subs.
        self._live_cls = getattr(self, "_live_cls", {})
        self._live_cls[sub_id] = cls

        if not self.is_connected:
            # Record the live sub even while down (issue #26): on_open replays
            # live_subs after a flap, so a startup or post-flap subscribe is
            # no longer silently dropped until the next manual feed switch.
            # Snapshots are NOT replayed by on_open — queue them through the
            # rate-limited worker instead (NIPW-P3-HARDEN: a group page opened
            # before its relay finished connecting lost its 39000/39001
            # snapshot REQ entirely — the description never loaded).
            if snapshot:
                self._enqueue(sub_id, filters)
            if self._idle_closed:
                self.wake()  # explicit activity: park ends, on_open replays
            return

        # FEED-BACKOFF: inside an open rate-limit backoff window the REQ is
        # PARKED (coalesced, last wins) instead of sent — live_subs already
        # carries the filter above; the deadline replay re-enqueues. getattr
        # guard (house rule): ast-extracted fakes predate this seam.
        _pb = getattr(self, "_park_req_during_backoff", None)
        if callable(_pb) and _pb(sub_id, filters):
            return

        # req-budget-v1 §2.5: single admission gate at the REQ-send choke point.
        # plan_chunks runs first (n_chunks); a sub that does not fit the budget
        # is parked/queued here (NEVER sent into a full relay) and admitted when
        # a slot frees. EOSE is not an admission signal — this local budget is
        # the source of truth (§1.4). globals().get guard (house rule): older
        # ast-extracted fakes predate the budget engine and must run the
        # pre-budget send path untouched when it is absent from their namespace.
        _ba = globals().get("budget_admit")
        _bcc = globals().get("_budget_chunk_count")
        if callable(_ba) and callable(_bcc):
            if (
                _ba(
                    self,
                    sub_id,
                    cls,
                    _bcc(self, sub_id, filters),
                    filters=filters,
                    snapshot=snapshot,
                )
                == "queued"
            ):
                return

        # NIPW1126-P1: chunk plan before ws.send (see _send_req_chunks).
        relay_send_req_chunks(self, sub_id, filters, snapshot=snapshot)

    def _enqueue(self, sub_id, filters):
        """Queue a REQ for the rate-limited worker. Dedup (issue #26): the
        same sub_id enqueued twice within REQ_DEDUP_WINDOW (e.g. a profile
        opened twice while scrolling, or a widget remount storm) is one REQ,
        not two. The window is short so a deliberate later re-fetch (TTL
        expiry) still goes out."""
        sub_id = nip01_sub_id(sub_id)  # NIP-01: legal id on REQ and EOSE-close
        # FEED-BACKOFF: inside an open rate-limit backoff window the REQ is
        # PARKED (coalesced by sub_id, last wins) instead of queued — the
        # deadline replay re-enqueues it. getattr guard (house rule):
        # ast-extracted fakes predate this seam.
        _pb = getattr(self, "_park_req_during_backoff", None)
        if callable(_pb) and _pb(sub_id, filters):
            return
        now = time.monotonic()
        if sub_id in self.queued_sub_ids:
            return
        if now - self._recent_reqs.get(sub_id, -1e9) < REQ_DEDUP_WINDOW:
            return
        if len(self._recent_reqs) > 512:  # bounded, never a slow leak
            self._recent_reqs = {
                k: v for k, v in self._recent_reqs.items() if now - v < REQ_DEDUP_WINDOW
            }
        self._recent_reqs[sub_id] = now
        self.queued_sub_ids.add(sub_id)
        self.request_queue.append((sub_id, filters))
        if self.is_connected:
            self.process_queue()
        elif self._idle_closed:
            self.wake()  # queued REQs drain via process_queue in on_open

    def close_sub(self, sub_id):
        """Explicitly CLOSE a subscription on this relay (group leave /
        page detach). Removes it from replay state so a flap won't reopen it."""
        sub_id = nip01_sub_id(sub_id)
        # NIPW1126-P1: CLOSE every chunk REQ the guard opened — a bare CLOSE
        # on the base id would orphan chunk_01+ (relay-side sub leak).
        ids = relay_chunk_ids_for(self, sub_id)
        maps = getattr(self, "_chunks_by_base", {})
        rev = getattr(self, "_chunk_base", {})
        for sid in ids:
            self.active_sub_ids.discard(sid)
            self.snapshot_ids.discard(sid)
            rev.pop(sid, None)
        maps.pop(sub_id, None)
        self.live_subs.pop(sub_id, None)
        if self.sub_id == sub_id:
            self.sub_id = None
        if self.is_connected and self.ws:
            for sid in ids:
                try:
                    self.ws.send(json.dumps(["CLOSE", sid]))
                except Exception:
                    pass

    def handle_sub_closed(self, sub_id, reason):
        """Relay sent CLOSED for sub_id. Policy refusals (rate-limit, auth,
        payment) stay closed — re-REQ'ing into a banning relay is the issue
        #26 ban spiral. Idle/timeout sweeps ('closed: timeout' on khatru /
        semisol) on a LIVE sub are re-REQ'd with the same filter, bounded per
        sub: without this a group timeline that the relay swept stayed dead
        until page re-entry (FLX1: feed sometimes stopped loading)."""
        sub_id = nip01_sub_id(sub_id)
        # NIPW1126-P1: a chunked subscription gets CLOSED per chunk id. Map
        # back to the base so cleanup and the reopen retry re-plan the FULL
        # authors list instead of only the chunk that was closed (the
        # windowed _enqueue dedup collapses the duplicate closures).
        maps = getattr(self, "_chunks_by_base", {})
        base = getattr(self, "_chunk_base", {}).pop(sub_id, sub_id)
        tracked = maps.get(base)
        if tracked is not None:
            tracked[:] = [c for c in tracked if c != sub_id]
            if not tracked:
                maps.pop(base, None)
        for sid in {sub_id, base}:
            self.active_sub_ids.discard(sid)
            self.snapshot_ids.discard(sid)
            self.queued_sub_ids.discard(sid)
        dropped_live = self.live_subs.pop(base, None)
        self.request_queue = [
            (sid, f) for (sid, f) in self.request_queue if sid not in (sub_id, base)
        ]
        # req-budget-v1 §3: a slot just freed. Clean the class registry and
        # admit any parked/queued sub that now fits. globals().get guard (house
        # rule): ast-extracted fakes in the older suites run the pre-budget path
        # untouched when the budget engine is not in their namespace.
        _bf = globals().get("_budget_forget")
        if callable(_bf):
            _bf(self, base)
        _bd = globals().get("_budget_drain")
        if callable(_bd):
            _bd(self)

        def _notify():
            # NIPW-UA 3.7 §4: a refused/re-swept-and-given-up LIVE sub is
            # surfaced to the client (subscribe-failed signal). Inlined
            # getattr guard per house rule: ast-extracted fakes in the older
            # suites (issue #26 SimpleNamespace relays, group-fix3) carry only
            # their pinned attrs and must run the pre-3.7 path untouched.
            cb = getattr(self, "on_sub_closed", None)
            if dropped_live is not None and callable(cb):
                cb(self.url, base, reason, dropped_live)

        if "rate-limited" in (reason or ""):
            # FEED-BACKOFF: the CLOSED's 'retry in Ns' hint arms the per-relay
            # backoff deadline (park, do not burst). getattr guard (house
            # rule): ast-extracted fakes predate this seam.
            rl = getattr(self, "_note_rate_limit", None)
            if callable(rl):
                rl(reason)
        if "rate-limited" in reason and not self._closed_notified:
            self._closed_notified = True
            print(f"⚠️ [{self.url}] rate-limited: {reason}")
        if is_group_sub_id(base):
            print(
                f"[GROUP] step=sub_close relay={self.url} sub={base} "
                f"result=fail reason={reason or 'unspecified'}"
            )
        if "auth" in (reason or "").lower():
            # NIPW-P3-FIX-3 (Bug B): a CLOSED 'auth-required' (NIP-42) is a
            # policy refusal. Without a signer gnostr cannot satisfy it and
            # re-REQ'ing just re-bounces forever (FLX1: glist_self failing on
            # aggr.nostr.land every communities visit) — remember it, the
            # client's routing skips this relay. WITH a signer
            # (nipw2026-1210-nip42-auth-v1 §4) the live sub is PARKED and a
            # challenge solicited; the AUTH OK re-REQs it on this socket.
            if not self._auth_required:
                self._auth_required = True
                if callable(getattr(self, "_sign_auth", None)):
                    print(
                        f"[relay] {self.url} demands NIP-42 AUTH: soliciting challenge"
                    )
                else:
                    print(
                        "[relay] " + self.url + " demands NIP-42 AUTH: read REQs "
                        "skipped for this session"
                    )
            parked = False
            if dropped_live is not None:
                pend = getattr(self, "_auth_pending_reqs", None)
                sol = getattr(self, "_solicit_challenge", None)
                # GNOSTR-AUTH42: buzz races its CLOSED ahead of the OK for
                # an AUTH already answered on this socket (REQs leave while
                # the ack is in flight). Soliciting another challenge then
                # is pointless AND failing the sub is wrong — _handle_auth_ok
                # re-REQs parked subs on this same connection. Park it.
                if pend is not None and (
                    getattr(self, "_auth_inflight", False) or (callable(sol) and sol())
                ):
                    pend[base] = dropped_live
                    parked = True
            if dropped_live is not None and not parked:
                _notify()
            return False
        if dropped_live is not None and sub_closed_reopenable(reason):
            n = self._reopen_counts.get(base, 0)
            if n >= 5:
                # gave up hammering this relay — the user must be told the
                # feed is incomplete (NIPW-UA 3.7), silently keeping a dead
                # timeline is exactly the failure this avenue removes.
                _notify()
                return False
            self._reopen_counts[base] = n + 1
            self._enqueue(base, dropped_live)
            if is_group_sub_id(base):
                print(
                    f"[GROUP] step=sub_reopen relay={self.url} sub={base} "
                    f"result=ok attempt={n + 1}"
                )
            return True
        # Policy refusal on a live sub (rate-limit / payment / block), or
        # an un-reopenable reason: no automatic re-REQ (issue #26 rule),
        # so the ONLY honest remaining move is to surface it.
        _notify()
        return False

    # --- FEED-BACKOFF: relay rate-limit backoff + reconnect fan-out smoother ---
    # A quota relay answers our REQ burst with 'rate-limited: quota exceeded;
    # retry in Ns' (buzz admission default: 50 WS ops per 5 s per pubkey).
    # Two cooperating mechanisms, both per relay object:
    #   1. BACKOFF: the hint arms a deadline; REQs/EVENTs aimed at the relay
    #      inside it PARK (coalesced, last wins) and replay at expiry — the
    #      NIP-42 auth-parking shape keyed on the deadline instead of an OK.
    #   2. FAN-OUT: the on_open live-sub replay releases at most
    #      REQ_FANOUT_RATE REQs/s; the rest drain on a GLib.timeout.
    # Every entry point is getattr-guarded at its call sites so ast-extracted
    # fakes in older suites run the pre-backoff path untouched (house rule).

    def _note_rate_limit(self, message):
        """A 'rate-limited:' OK/CLOSED: record the backoff deadline parsed
        from its 'retry in Ns' hint (relay_quiet.rate_limit_backoff_s owns
        the clamp/default) and arm the parked-frame replay at expiry.
        Returns the backoff seconds, or None when the message is not a
        rate-limit refusal (no state touched)."""
        rq = getattr(gnostr, "relay_quiet", None)
        parse = getattr(rq, "rate_limit_backoff_s", None) if rq is not None else None
        if not callable(parse):
            return None
        secs = parse(message)
        if secs is None:
            return None
        self._rate_backoff_until = time.monotonic() + float(secs)
        if getattr(self, "_rate_replay_source", None) is not None:
            try:
                GLib.source_remove(self._rate_replay_source)
            except Exception:
                pass
        self._rate_replay_source = GLib.timeout_add(
            int(secs) * 1000, self._rate_replay_expired
        )
        print(f"[relay] {self.url} rate-limit backoff {secs}s: REQs/EVENTs park")
        return secs

    def _rate_backoff_active(self):
        """True while inside the relay-provided backoff window. Self-clearing:
        an expired deadline reads as inactive and drops the deadline, so no
        state leaks across relays or across time."""
        until = getattr(self, "_rate_backoff_until", 0.0)
        if not until:
            return False
        if time.monotonic() >= until:
            self._rate_backoff_until = 0.0
            return False
        return True

    def _park_req_during_backoff(self, sub_id, filters):
        """REQ park: coalesce by sub_id (last filters win). Returns True when
        the REQ was parked (caller must not send/queue it)."""
        if not self._rate_backoff_active():
            return False
        self._rate_pending_reqs[sub_id] = filters
        return True

    def _park_event_during_backoff(self, event_json):
        """EVENT park: coalesce by event id (last wins). Returns True when
        parked; an unsigned/id-less event cannot be tracked and is not parked."""
        if not self._rate_backoff_active():
            return False
        eid = event_json.get("id") if isinstance(event_json, dict) else None
        if not eid:
            return False
        self._rate_pending_events[eid] = event_json
        return True

    def _rate_replay_expired(self):
        """Backoff deadline reached: clear the deadline and replay parked
        EVENTs then REQs in park order (same replay shape as the AUTH-accepted
        path: EVENTs go straight out, REQs rejoin live_subs and ride the
        rate-limited queue). One-shot. If the socket died inside the window,
        parked EVENTs hand back to publish_queue (the reconnect flush sends
        them) instead of spinning a timer against a closed socket; parked REQs
        go through _enqueue, which queues while down and drains on on_open."""
        self._rate_replay_source = None
        self._rate_backoff_until = 0.0
        while self._rate_pending_events and self.is_connected and self.ws:
            eid = next(iter(self._rate_pending_events))
            event = self._rate_pending_events[eid]
            try:
                self.ws.send(json.dumps(["EVENT", event]))
                self._rate_pending_events.pop(eid, None)
            except Exception:
                break
        if self._rate_pending_events:
            # Socket down at expiry: requeue for the next on_open flush
            # (dedup by id — the same event may already sit in the queue).
            have = {ev.get("id") for ev in self.publish_queue}
            for ev in self._rate_pending_events.values():
                if ev.get("id") not in have:
                    self.publish_queue.append(ev)
            self._rate_pending_events.clear()
        for sid, filters in list(self._rate_pending_reqs.items()):
            self._rate_pending_reqs.pop(sid, None)
            # A snapshot sub must NOT join live_subs (it auto-closed at EOSE);
            # a live sub rejoins so a later flap still replays it. Either way
            # the REQ goes through the normal queue (backoff now expired).
            if sid not in self.snapshot_ids:
                self.live_subs.setdefault(sid, filters)
            self._enqueue(sid, filters)
        return False

    def _replay_enqueue(self, sub_id, filters):
        """on_open live-sub replay through the per-relay smoother: at most
        REQ_FANOUT_RATE REQs per second leave now; the rest wait in a bounded
        queue drained by a GLib.timeout (drop-oldest past the cap, logged
        once per overflow spell). Publishes never ride this path."""
        now = time.monotonic()
        if now - self._fanout_window >= 1.0:
            self._fanout_window = now
            self._fanout_sent = 0
        if self._fanout_sent < REQ_FANOUT_RATE:
            self._fanout_sent += 1
            self._enqueue(sub_id, filters)
            return
        if len(self._fanout_queue) >= REQ_FANOUT_QUEUE_CAP:
            self._fanout_queue.pop(0)
            if not self._fanout_dropped:
                self._fanout_dropped = True
                print(
                    f"[relay] {self.url} reconnect REQ queue full "
                    f"({REQ_FANOUT_QUEUE_CAP}): dropping oldest"
                )
        self._fanout_queue.append((sub_id, filters))
        if self._fanout_source is None:
            self._fanout_source = GLib.timeout_add(
                1000 // REQ_FANOUT_RATE, self._fanout_drain
            )

    def _fanout_drain(self):
        """One drain tick: release one queued REQ when the current 1 s window
        has room, re-arm while the queue is non-empty. A disconnected relay
        keeps its queue — the next on_open replay re-enters through
        _replay_enqueue and the queue dedup (queued_sub_ids) collapses it."""
        self._fanout_source = None
        if not self._fanout_queue:
            return False
        now = time.monotonic()
        if now - self._fanout_window >= 1.0:
            self._fanout_window = now
            self._fanout_sent = 0
        if self._fanout_sent < REQ_FANOUT_RATE:
            self._fanout_sent += 1
            sub_id, filters = self._fanout_queue.pop(0)
            self._fanout_dropped = False
            self._enqueue(sub_id, filters)
        if self._fanout_queue and self._fanout_source is None:
            self._fanout_source = GLib.timeout_add(
                1000 // REQ_FANOUT_RATE, self._fanout_drain
            )
        return False

    # --- NIP-42 AUTH state machine (spec nipw2026-1210-nip42-auth-v1) ---
    # Challenge parse/build lives in the pure gnostr.auth42 module; these
    # methods own the per-connection state: solicit -> challenge -> AUTH ->
    # OK -> replay. Every entry point is getattr-guarded at its call sites so
    # ast-extracted fakes in older suites run the pre-AUTH path untouched.

    def _nip11_cached_doc(self):
        """Cached-only NIP-11 doc for this relay (never fetches on the hot
        path — groups.peek_nip11 is cache-only by contract)."""
        try:
            hit = gnostr.groups.peek_nip11(self.url)
            return hit[0] if hit else None
        except Exception:
            return None

    def _nip11_relay_pk(self):
        """The relay's own pubkey from cached NIP-11, or None. Feeds the
        auth42 phishing guard: a challenge signed by anyone else is dropped
        (spec §5)."""
        try:
            return gnostr.groups.nip11_self_pk(self._nip11_cached_doc())
        except Exception:
            return None

    def _nip11_auth_required(self):
        """NIP-11 limits.auth_required from cache (spec OQ-b pre-warm input:
        a known-gated relay gets a challenge solicited before the first
        real REQ instead of failing once)."""
        doc = self._nip11_cached_doc()
        if not isinstance(doc, dict):
            return False
        limits = doc.get("limits") or {}
        return bool(limits.get("auth_required"))

    def _solicit_challenge(self):
        """Ask a gated relay for its NIP-42 challenge: REQ with an empty
        filter (a gated relay answers with NOTICE 'Challenge: ...'; a
        non-gated one answers with <=1 event + EOSE, harmless). Bounded per
        connection; snapshot-registered so its EOSE auto-CLOSEs it.
        Returns True when the REQ went out."""
        if not callable(getattr(self, "_sign_auth", None)):
            return False
        if self._authenticated or self._auth_inflight:
            return False
        if not getattr(self, "is_connected", False) or not self.ws:
            return False
        if getattr(self, "_auth_solicits", 0) >= AUTH_MAX_SOLICITS:
            return False
        self._auth_solicits += 1
        try:
            self.snapshot_ids.add(AUTH_SOLICIT_SUB)
            self.ws.send(json.dumps(["REQ", AUTH_SOLICIT_SUB, {"limit": 1}]))
            return True
        except Exception:
            return False

    def _maybe_handle_challenge(self, text):
        """NOTICE handler: 'Challenge: <kind-22242 JSON>' -> verify (auth42
        enforces kind/relay-tag/sig/NIP-11-key guards), sign our own
        kind-22242 through the client funnel, send ["AUTH", event] on THIS
        connection (spec §2-3)."""
        if not isinstance(text, str) or not text.startswith(
            gnostr.auth42.CHALLENGE_PREFIX
        ):
            return False
        try:
            event = json.loads(text[len(gnostr.auth42.CHALLENGE_PREFIX) :])
        except (ValueError, TypeError):
            return False
        return self._answer_challenge(event)

    def _maybe_handle_auth_frame(self, raw):
        """AUTH-frame handler (NIP-42). Two flavors:
        - a signed kind-22242 challenge event in the AUTH frame (standard
          relays): verified via auth42 against this relay's URL/NIP-11 key,
          then answered;
        - a bare token (buzz's Rust relay sends ["AUTH", <hex>] UP-FRONT at
          socket open, before any CLOSED/OK). GNOSTR-AUTH42: an AUTH frame
          on THIS socket IS the demand — answer it the moment it lands;
          waiting for a CLOSED first just burns buzz's 5 s auth window and
          produced the auth_timeout flood.

        The spec §5 unprompted-auth concern is answered by the reply's
        binding: the signed kind-22242 carries ["relay", this url] +
        ["challenge", this token], is single-use, and validates only on the
        socket that issued the token — a token from another relay replays
        nowhere."""
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (ValueError, TypeError):
                return self._answer_bare_token(raw)
        return self._answer_challenge(raw)

    def _answer_bare_token(self, token):
        """Answer a non-standard bare-token NIP-42 challenge (buzz): build
        the kind-22242 response directly from the token — same wire shape
        _answer_challenge produces from a signed challenge event. The frame
        itself is the demand (GNOSTR-AUTH42): no prior CLOSED is required,
        and seeing one marks this relay sticky-upfront so later connections
        gate their REQs behind the token instead of soliciting with a REQ
        buzz would bounce."""
        if not isinstance(token, str) or not (8 <= len(token) <= 128):
            return False
        if not all(c.isalnum() or c in "-_" for c in token):
            return False
        self._auth_upfront_token = True  # sticky relay knowledge
        if self._authenticated or getattr(self, "_auth_inflight", False):
            return False
        signer = getattr(self, "_sign_auth", None)
        if not callable(signer):
            return False
        unsigned = {
            "created_at": int(time.time()),
            "kind": 22242,
            # NIP-42 wire order: relay tag first, then challenge tag.
            "tags": [["relay", self.url], ["challenge", token]],
            "content": "",
        }
        try:
            signed = signer(unsigned)
        except Exception:
            signed = None
        if not isinstance(signed, dict) or not signed.get("sig"):
            print(f"[relay] {self.url} bare-token NIP-42 AUTH signing failed")
            return False
        try:
            self.ws.send(json.dumps(["AUTH", signed]))
        except Exception:
            return False
        self._auth_event_id = signed.get("id")
        self._auth_inflight = True
        print(f"[relay] {self.url} answered bare NIP-42 token (non-standard)")
        return True

    def _answer_challenge(self, challenge_event):
        """Shared NOTICE/AUTH-frame answer path: verify via auth42, sign,
        send ["AUTH", signed] on THIS connection (spec §2-3)."""
        signer = getattr(self, "_sign_auth", None)
        if not callable(signer):
            print(f"[relay] {self.url} sent a NIP-42 challenge but no key to sign AUTH")
            return False
        challenge = gnostr.auth42.parse_challenge_event(
            challenge_event, self.url, expected_pk=self._nip11_relay_pk()
        )
        if challenge is None:
            # Invalid or foreign challenge — do not log the payload (it may
            # carry attacker-controlled text).
            print(f"[relay] {self.url} REJECTED invalid NIP-42 challenge")
            return False
        unsigned = gnostr.auth42.build_auth_event(challenge, self.url)
        if unsigned is None:
            return False
        try:
            signed = signer(unsigned)
        except Exception:
            signed = None
        if not isinstance(signed, dict) or not signed.get("sig"):
            print(f"[relay] {self.url} NIP-42 AUTH signing failed")
            return False
        try:
            self.ws.send(json.dumps(["AUTH", signed]))
        except Exception:
            return False
        self._auth_event_id = signed.get("id")
        self._auth_inflight = True
        print(f"[relay] {self.url} NIP-42 AUTH sent (waiting for OK)")
        return True

    def _remember_event(self, event_json):
        """Bounded (id -> event) memory of EVENTs sent on this connection so
        an auth-required OK can park the right one for re-publish (§4)."""
        eid = event_json.get("id") if isinstance(event_json, dict) else None
        if not eid:
            return
        mem = getattr(self, "_recent_events", None)
        if mem is None:
            return
        mem[:] = [(i, e) for (i, e) in mem if i != eid] + [(eid, event_json)]
        if len(mem) > AUTH_EVENT_MEMORY:
            mem.pop(0)

    def _defer_event_for_auth(self, event_id):
        """OK 'auth-required:' for a just-sent EVENT: park it and solicit a
        challenge (spec §4). Returns True only when the event was actually
        parked (signer present + remembered) — otherwise the caller surfaces
        the rejection honestly via on_ok."""
        if not callable(getattr(self, "_sign_auth", None)):
            return False
        pend = getattr(self, "_auth_pending_events", None)
        if pend is None:
            return False
        for i, ev in getattr(self, "_recent_events", None) or []:
            if i == event_id and ev not in pend:
                pend.append(ev)
                self._solicit_challenge()
                return True
        return False

    def _handle_auth_ok(self, accepted, message):
        """OK for our own AUTH event settles the state machine (spec §4):
        accepted -> replay parked EVENTs and re-REQ parked subs on THIS
        connection; rejected -> surface the parked subs as subscribe-failed
        (no silent dead feeds)."""
        self._auth_inflight = False
        self._auth_event_id = None
        if not accepted:
            print(f"[relay] {self.url} NIP-42 AUTH rejected: {message}")
            self._fail_auth(message)
            return
        self._authenticated = True
        self._auth_required = False
        # GNOSTR-AUTH42: only now may the held REQ queue drain (replays
        # below ride the same gate-checked queue).
        self._auth_gate_until = 0.0
        print(f"[relay] {self.url} NIP-42 AUTH accepted")
        while (
            getattr(self, "_auth_pending_events", None)
            and self.is_connected
            and self.ws
        ):
            event = self._auth_pending_events[0]
            try:
                self.ws.send(json.dumps(["EVENT", event]))
                self._auth_pending_events.pop(0)
            except Exception:
                break
        for sid, filters in list(getattr(self, "_auth_pending_reqs", {}).items()):
            self._auth_pending_reqs.pop(sid, None)
            # Rejoin live_subs so a later flap still replays the sub, then
            # go through the rate-limited queue like any other REQ.
            self.live_subs[sid] = filters
            self._enqueue(sid, filters)

    def _fail_auth(self, message):
        """AUTH was rejected: parked subs get the honest subscribe-failed
        signal (their filters ride along so the Retry card works)."""
        self._auth_gate_until = 0.0  # queued REQs flow and fail honestly
        cb = getattr(self, "on_sub_closed", None)
        for sid, filters in list(getattr(self, "_auth_pending_reqs", {}).items()):
            self._auth_pending_reqs.pop(sid, None)
            if callable(cb):
                try:
                    cb(self.url, sid, "auth-required: " + str(message), filters)
                except Exception:
                    pass

    def _reset_auth_state(self):
        """Per-connection reset at on_open (challenge tokens are single-use)
        + OQ-b pre-warm: a relay already known-gated (live refusal or cached
        NIP-11 limits.auth_required) gets its challenge solicited up front."""
        self._authenticated = False
        self._auth_event_id = None
        self._auth_inflight = False
        self._auth_solicits = 0
        if getattr(self, "_auth_upfront_token", False):
            # buzz flavor: the token arrives unasked on this socket. An
            # empty-filter solicit would just bounce as auth-required and
            # burn one of AUTH_MAX_SOLICITS; wait for the token instead
            # (the REQ queue holds until the AUTH settles).
            if not getattr(self, "_auth_gate_until", 0.0):
                self._auth_gate_until = time.monotonic() + AUTH_GATE_GRACE_S
            return
        if getattr(self, "_auth_required", False) or self._nip11_auth_required():
            self._solicit_challenge()

    def _arm_auth_gate(self):
        """GNOSTR-AUTH42: a relay known to send its AUTH token up-front
        (buzz) gets a bounded REQ-queue hold on every connect, so the
        reconnect REQ burst cannot race the AUTH OK into an auth-required
        CLOSED. on_open calls this before replaying live subs."""
        if getattr(self, "_auth_upfront_token", False):
            self._auth_gate_until = time.monotonic() + AUTH_GATE_GRACE_S

    def _auth_gate_wait(self):
        """Seconds the REQ worker must hold the burst while a known-gated
        relay's up-front AUTH token is being answered (GNOSTR-AUTH42).
        0 = send now. Self-clearing: an authenticated connection, a signer-
        less relay, or an expired AUTH_GATE_GRACE_S window never holds the
        queue — a relay that turns out to be ungated is delayed at most the
        grace window on its first post-knowledge connection."""
        until = getattr(self, "_auth_gate_until", 0.0)
        if not until:
            return 0.0
        if getattr(self, "_authenticated", False) or not callable(
            getattr(self, "_sign_auth", None)
        ):
            self._auth_gate_until = 0.0
            return 0.0
        if time.monotonic() >= until:
            self._auth_gate_until = 0.0
            return 0.0
        return AUTH_GATE_WAIT_S

    def request_once(self, sub_id, filters):
        # Register the sub_id for EOSE auto-close (spec Phase B2a): the on_msg
        # EOSE handler CLOSEs anything in snapshot_ids, so one-shot REQs
        # (freshness pull, fetch_user_relays, fetch_profile/… — all unique
        # sub_ids) no longer leak open subscriptions on every relay.
        self.snapshot_ids.add(sub_id)
        self._enqueue(sub_id, filters)

    def process_queue(self):
        if self.is_processing_queue or not self.request_queue:
            return
        self.is_processing_queue = True

        def _worker():
            while self.request_queue and self.is_connected:
                # GNOSTR-AUTH42: a known-gated relay mid-AUTH holds the
                # burst until its token settles (getattr guard: ast-
                # extracted relay fakes predate the gate seam).
                gw = getattr(self, "_auth_gate_wait", None)
                hold = gw() if callable(gw) else 0.0
                if hold > 0:
                    time.sleep(hold)
                    continue
                sub_id, filters = self.request_queue.pop(0)
                self.queued_sub_ids.discard(sub_id)
                # Token bucket (issue #26): pace REQs to REQ_RATE_LIMIT/s
                # instead of the old flat 0.1 s sleep — a burst of one-shot
                # fetches (scrolling a follows list) no longer spikes past
                # relay per-IP caps, and the sleep only happens when the
                # bucket is actually empty.
                wait = self._next_send_wait()
                if wait > 0:
                    time.sleep(wait)
                # req-budget-v1 §2.5: the SAME admission gate on the queued
                # path, after the token-bucket wait (both REQ-send paths funnel
                # through budget_admit). A sub that does not fit is parked/queued
                # by budget_admit (it carries the filters) and admitted when a
                # slot frees — do NOT send it here, and do NOT re-insert into
                # request_queue (the budget owns it). globals().get guard (house
                # rule): ast-extracted fakes predate the budget engine.
                _ba = globals().get("budget_admit")
                _bcc = globals().get("_budget_chunk_count")
                if callable(_ba) and callable(_bcc):
                    cls = getattr(self, "_live_cls", {}).get(sub_id, 0)
                    if (
                        _ba(
                            self,
                            sub_id,
                            cls,
                            _bcc(self, sub_id, filters),
                            filters=filters,
                            snapshot=sub_id in self.snapshot_ids,
                        )
                        == "queued"
                    ):
                        continue
                # NIPW1126-P1: chunk plan before ws.send.
                if not relay_send_req_chunks(
                    self, sub_id, filters, snapshot=sub_id in self.snapshot_ids
                ):
                    break
            self.is_processing_queue = False

        threading.Thread(target=_worker, daemon=True).start()

    def publish(self, event_json):
        # FEED-BACKOFF: inside an open rate-limit backoff window the EVENT is
        # PARKED (coalesced by id, last wins) and replayed at expiry — never
        # dropped, never sent into a quota-capped relay. True = accepted for
        # later; the OK arrives after the replay. getattr guard (house rule):
        # ast-extracted fakes predate this seam.
        _pe = getattr(self, "_park_event_during_backoff", None)
        if callable(_pe) and _pe(event_json):
            return True
        if not self.is_connected:
            # Relay not connected — surface it so the like flow is observable,
            # but rate-limited per relay: a disconnected relay used to print
            # once per queued event (FLX1: hundreds of identical lines).
            now = time.monotonic()
            if now - getattr(self, "_last_skip_warn", 0.0) >= 60.0:
                self._last_skip_warn = now
                print(f"❌ [{self.url}] publish skipped: relay not connected")
            return False
        try:
            self.ws.send(json.dumps(["EVENT", event_json]))
            # NIP-42 §4: remember what we just sent so an auth-required OK
            # can park the right event for re-publish after AUTH.
            rem = getattr(self, "_remember_event", None)
            if callable(rem):
                rem(event_json)
            return True
        except Exception as e:
            print(f"❌ [{self.url}] publish send failed: {e}")
            return False

    def _flush_publish_queue(self):
        """Send EVENTs queued while this relay was down (DM-3 fallback path:
        a fallback relay is connected mid-retry and its send is queued until
        the socket opens)."""
        # FEED-BACKOFF: a reconnect inside an open rate-limit backoff window
        # must not burst the queued EVENTs — hand them to the backoff park
        # (coalesced by id) and let the deadline replay send them. Events
        # without an id cannot be tracked and stay queued for a later flush.
        _act = getattr(self, "_rate_backoff_active", None)
        _pe = getattr(self, "_park_event_during_backoff", None)
        if callable(_act) and callable(_pe) and _act():
            rest = [ev for ev in self.publish_queue if not _pe(ev)]
            self.publish_queue[:] = rest
            return
        while self.publish_queue and self.is_connected:
            event = self.publish_queue[0]
            try:
                self.ws.send(json.dumps(["EVENT", event]))
                self.publish_queue.pop(0)
            except Exception:
                break

    def close(self):
        if self.ws:
            # FREEZE-LEGION (same class as close_if_idle): callers are all
            # main-thread (relay removal, Tor-DOWN onion teardown, shutdown)
            # — never wait 3 s per half-open relay for a close reply.
            self.ws.close(timeout=0)


def _stamp_map(raw):
    """Sanitize a persisted {url: epoch} stamp map (RELAY-AUTOSYNC). A
    corrupt config value must never crash the account swap: non-dict -> {},
    non-int values dropped, urls kept as stripped strings."""
    out = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            try:
                url = str(k or "").strip()
                ts = int(v)
            except (TypeError, ValueError):
                continue
            if url and ts > 0:
                out[url] = ts
    return out


class NostrClient(GObject.Object):
    __gsignals__ = {
        "event-received": (GObject.SignalFlags.RUN_FIRST, None, (str, str, str, str)),
        # quote-event-received: full event JSON for pending quote/naddr cards
        # (fires for ALL kinds, not just kind-1 — addressable events are kind
        # 30000-39999 and never hit event-received).
        "quote-event-received": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # group-event-received: (relay_url, event_json) — NIP-29 group traffic
        # routed by h-tag/39000-39005 kind BEFORE the general feed path
        # (spec nipw-communities-v1 §3).
        "group-event-received": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
        "profile-updated": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "contacts-updated": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # NIPW1126-P1 list guard: our own kind-10000 mute list changed
        # (published or synced). State itself lives in db.get_mute_state().
        "mute-list-updated": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # Community Shield (proposal P1): own 10026 landing, set resolve/land,
        # and local add/remove/toggle all announce through this (carries the
        # coord, or own pubkey for list-level changes).
        "mute-sets-updated": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # Mute Carrier Bridge (proposal P3): a followed friend's kind-10000
        # list landed (carries the friend pubkey). State lives in
        # db.get_friend_mute_lists() keyed by 'friend:<pubkey>'.
        "friend-lists-updated": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "status-changed": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # relay-connected: (url:str) — one relay reached CONNECTED (main
        # thread). NIPW-P3-HARDEN: pages that queued subs for a not-yet-up
        # relay (group detail) retry them the moment it connects.
        "relay-connected": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # sub-eose: (sub_id:str, relay_url:str) — a subscription on a
        # persistent relay hit EOSE (main thread). Group detail uses this to
        # classify 'no events before EOSE' on the metadata snapshot as
        # empty-but-fine instead of waiting for the dead-sub deadline and
        # re-REQ sweeping (NIPW-P3-FIX-3, Bug A).
        "sub-eose": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
        # RELAY-ROLES (NIP-50 search): fires exactly once per search_text()
        # query with (query_id, JSON list of matching events) — when every
        # search-role relay echoed EOSE, or after NIP50_SEARCH_TIMEOUT_S.
        "note-search-results": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
        # tor-state-changed: (state:str) — TorState value ("disabled"|
        # "reachable"|"down"); dispatched on the main thread via GLib.idle_add
        # (spec gnostr-tor-onion-support-v1 §A.2.1).
        "tor-state-changed": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "relay-list-updated": (GObject.SignalFlags.RUN_FIRST, None, ()),
        # RELAY-AUTOSYNC: periodic reconcile HELD BACK at least one
        # destructive change (flag-strip or remote removal of a
        # custom-flagged relay) — carries a one-line human summary. The main
        # window shows at most one toast per distinct conflict set; the user
        # decides via the manual Import override, we never guess.
        "relay-sync-conflicts": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "metrics-updated": (GObject.SignalFlags.RUN_FIRST, None, (str, int, int, int)),
        # reactions-updated: (event_id:str, reactions_json:str) — a kind-7
        # EMOJI-bucket reaction landed (EMOJI-TALLY, audit t_f330cafe item 3);
        # reactions_json is the session {emoji: count} tally so far for that
        # event. Emoji no longer rides the metrics-updated heart integer.
        "reactions-updated": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
        # publish-result: (event_id, accepted:bool, message:str, relay_url:str, label:str)
        "publish-result": (
            GObject.SignalFlags.RUN_FIRST,
            None,
            (str, bool, str, str, str),
        ),
        # relay-log-updated: (line:str) — a new relay-activity log line
        "relay-log-updated": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # external-identities-updated: (pubkey:str) — NIP-39 kind-10011 arrived
        "external-identities-updated": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # badges-updated: (pubkey:str) — NIP-58 kind-10008 profile badges arrived
        "badges-updated": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # reputation-updated: (subject_pubkey:str) — addressable reputation
        # feedback (Mostro 38384 / gnostr-native 38386, d = subject) passed
        # the house verifier and persisted (GNOSTR-REP, Miku proposal P3).
        "reputation-updated": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # blossom-servers-updated: (event_json:str) — NIP-B7 kind-10063
        # (author's Blossom server list) arrived; media_resolver caches it
        # for read-side recovery of dead content-addressed media (NIPW-P1).
        "blossom-servers-updated": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # pack-event-received: (event_json:str, source_relay:str) — a
        # VERIFIED kind-39089 interest pack (nipw-find-your-people-v1
        # §5.2/§6.5). Discovery REQs (fetch_interest_packs / fetch_pack_*)
        # deliver here; events failing the id-recompute + BIP-340 gate are
        # dropped at the gate and never emitted.
        "pack-event-received": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
        # badge-definition-updated: (coordinate:str) — a kind-30009 badge
        # definition landed (spec badges-ux-v1 P0: lets an open ProfileView
        # re-render chips without a page reload)
        "badge-definition-updated": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # dm-conversations-updated: (peer_pk:str) — the DM gateway persisted a
        # rumor (inbound or our outbound self-copy); inbox/thread views refresh.
        "dm-conversations-updated": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # dm-unreachable: (peer_pk:str, event_id:str) — the recipient has no
        # kind-10050 DM-relay list, so the gift-wrap was NOT published (spec
        # docs/specs/nip44-nip17-dms.md 'Relay targeting' step 3). MainWindow
        # surfaces this as a toast; the thread view fails the optimistic bubble.
        "dm-unreachable": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
        # dm-initiation-throttled: (peer_pk:str, level:str) — P5 client-side
        # abuse control (spec Phase P): gift wraps use one-time keys so relays
        # cannot reputation-filter; the client counts new-conversation
        # initiations per rolling hour. level is "warn" (threshold reached,
        # send still allowed) or "hard-stop" (send refused). UI wiring is a
        # separate card; the UI surfaces this as a toast.
        "dm-initiation-throttled": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
        # backfill-done: (sub_id:str) — infinite-scroll phase 2: every relay
        # that was connected when request_backfill() fired has answered EOSE
        # (or the sweep timed the batch out). Events rode in via event-received
        # and are already in the DB; the feed view re-queries its page.
        "backfill-done": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # trust-ranks-updated: (provider_pk:str) — a trust-shield-v1 rank
        # batch landed in trust_ranks; the Settings status line refreshes.
        "trust-ranks-updated": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # zap-received: (info_json:str) — a kind-9735 receipt that passed ALL
        # spec zaps-payments-v1 §1.4 rules and was persisted to the zaps
        # table. info_json is the verify_9735 result dict. Unverified
        # receipts never fire this signal (indistinguishable from absent).
        "zap-received": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # subscribe-failed: (sub_id:str, relay_url:str, reason:str) — NIPW-UA
        # 3.7 (spec legible-failures-v1 §4): a LIVE subscription (feed / DM /
        # group timeline) that a sync server refused and could not be re-opened.
        # Emitted ONCE per (sub_id, relay) per session — never per CLOSED
        # frame, so a flapping relay cannot spam the failure card.
        "subscribe-failed": (GObject.SignalFlags.RUN_FIRST, None, (str, str, str)),
        # device-queue-updated: (count:int) — how many signed events the client
        # is holding on THIS device because no sync server took them yet (the
        # outbox table). The failure card's device-queue state reads this.
        "device-queue-updated": (GObject.SignalFlags.RUN_FIRST, None, (int,)),
        # relay-roles-v2 §5: a publish refusal was absorbed into badge state
        # (url, bucket, badge-or-empty). The settings rows re-read their badge
        # off relay_quiet.badges(url) when this fires.
        "relay-refusal": (GObject.SignalFlags.RUN_FIRST, None, (str, str, str)),
        # Repeated blocked refusals: surface the "remove from Write" suggestion
        # once per relay per session (main window toast).
        "relay-write-suggest": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
    }

    def __init__(self, db):
        super().__init__()
        self.active_relays = {}
        # relay_entries is the ordered source of truth (spec
        # relays-and-settings-v1 §A): [{"url", "roles", "enabled"}], list
        # order = user preference. relay_urls is a derived property below.
        self.relay_entries = None
        self.relay_urls = set(DEFAULT_RELAYS)
        self.seen_events = set()
        # Zap receipt pipeline (FuriPhone lockup 2026-11-08): the old path
        # spawned ONE THREAD PER 9735 with no dedupe — every reconnect
        # reprocessed the whole spam backlog, and each thread ran pure-
        # Python schnorr + bolt11 decode (GIL-bound) plus an uncached 10s
        # LNURL timeout. Dozens of such threads saturated the GIL and the
        # main loop froze until the flood drained. Now: one worker thread,
        # event-id dedupe, negative metadata cache, rate-limited logging.
        self._zap_queue = queue.Queue()
        self._zap_worker = None
        self._zap_worker_lock = threading.Lock()
        # GNOSTR-VERIFY (t_74ae6ce2): verify-on-ingest pipeline (see
        # _ingest_event). Bounded so a hostile relay cannot grow memory
        # without limit; drops past the bound are counted, never admitted.
        self._verify_queue = queue.Queue(maxsize=4096)
        # GNOSTR-AGT: pending-verifications counter. Queue depth alone
        # cannot answer "is verification done?": get() removes the batch
        # before _verify_batch lands the events. Incremented at enqueue,
        # decremented after the batch's _handle_event calls, so a poller
        # (cli.AgentSession snapshot) can drain deterministically on
        # queue-empty AND zero-pending. Plain int: one worker mutates,
        # GIL makes reads atomic.
        self._verify_pending = 0
        self._verify_worker = None
        self._verify_worker_lock = threading.Lock()
        # GNOSTR-FLX3 A: bounded lazy re-evaluation of stored mute verdicts
        # (request_mute_recheck / _mute_recheck_loop below).
        self._mute_recheck_lock = threading.Lock()
        self._mute_recheck_worker = None
        # algofeed-v1 §6: periodic post_stats decay sweep
        # (request_rank_sweep / _rank_sweep_loop below).
        self._rank_sweep_lock = threading.Lock()
        self._rank_sweep_worker = None
        self._rank_sweep_wake = threading.Event()
        self._rank_sweep_stop = threading.Event()
        self.dropped_invalid_events = 0
        self._drop_log_ts = 0.0
        self._zap_seen = collections.deque(maxlen=4096)
        self._zap_seen_set = set()
        self._zap_meta_negative = {}  # recipient_pk -> monotonic expiry
        # GNOSTR-ZAPLNURL (t_3dee0417): recipient_pk -> monotonic expiry of
        # the SHORT negative for transient LNURL fetch failures (Tor flake).
        # Kept separate from _zap_meta_negative (definitive not-zapable, 15
        # min) so a network blip never silences a zapable recipient.
        self._zap_meta_transient = {}
        self._zap_reject_logged = {}  # reason prefix -> monotonic
        # GNOSTR-ZAPFETCH: 9735s whose recipient kind-0 is missing park here
        # (event_id -> (ev, recipient_pk, monotonic deadline)) instead of a
        # permanent reject; one bounded waiter thread per recipient fetches
        # the profile and re-queues the receipts when it lands.
        self._zap_meta_park = {}
        self._zap_meta_park_lock = threading.Lock()
        self._zap_meta_fetching = set()  # pubkeys with a waiter in flight
        # GNOSTR-ZAPFETCH: kind-0 fetches requested while zero relays were
        # active (startup race: the feed hydrates from the DB before the
        # first relay object exists; also a full disconnect). Drained on the
        # next relay CONNECTED edge in _handle_status.
        self._profile_fetch_pending = set()
        # gnostr-startup-2: batched ingestion buffer (see _buffer_event).
        # Reader threads append plain events here; they land in the DB in
        # ONE executemany+commit per flush window instead of one fsync each.
        self._event_buffer = []
        self._event_buffer_lock = threading.Lock()
        self._flush_scheduled = False  # idle_add coalescing flag
        self.db = db
        # event_id -> {"label": str, "expires": float} for OK-ack resolution
        self.pending_publishes = {}
        # Bounded relay-activity log (newest last); surfaced via relay-log-updated
        self.relay_log = collections.deque(maxlen=200)
        # RELSET-3 §B: per-relay facts for the Settings details expander
        # (connection state / last error / last publish). In-memory only —
        # they describe the live session, not user intent.
        self.relay_status = {}
        self.relay_last_error = {}
        self.relay_last_publish = {}
        # NIPW-UA 3.7 (spec legible-failures-v1 §2): per-event fan-out stats —
        # publish() records how many write relays existed, _track_publish how
        # many actually received the EVENT — so the failure card can honestly
        # render "Sent to 2 of 3 sync servers". Guarded with getattr() at every
        # reader so ast-extracted fakes predating these fields keep working.
        self.publish_stats = {}
        self._publish_totals = {}
        # §4: a refused live sub notifies once per (sub, relay) per session —
        # no toast loops on a flapping relay — and remembers its filters so the
        # card's "Retry now" can re-REQ it.
        self._subscribe_failed_seen = set()
        self._failed_subs = {}
        # RELSET-3 §B: last-used Settings page id, persisted in config.json
        # (spec AC6; tux change 6 — AdwPreferencesWindow does not do this).
        self.settings_page = None
        # BACKUP-DISMISS: per-account opt-out for the missing-backup nag
        # (Settings → 'Ignore backup warning'). Persisted in the same
        # config.json accounts:<pk> bucket as settings_page; default OFF.
        self.ignore_backup_warning = False
        self.my_pubkey = None
        self.my_privkey = None
        self.signer = None  # SignerBackend (P2 #15); set_keys/set_signer install it
        self.requested_profiles = {}  # pubkey -> last request timestamp (TTL cache)
        self.requested_external_ids = {}  # NIP-39 kind-10011 TTL cache
        self.requested_badges = {}  # NIP-58 kind-10008 TTL cache
        self.requested_reputation = {}  # GNOSTR-REP 38384/38386 TTL cache
        self.requested_badge_defs = {}  # NIP-58 kind-30009 coord TTL cache
        self.requested_badge_awards = {}  # NIP-58 kind-8 award REQ TTL cache
        # NIP-17 relay targeting: peer -> (timestamp, [relay urls]) from their
        # kind-10050. Same TTL-cache pattern as requested_external_ids (10011).
        self.dm_relay_cache = {}
        # peer -> [callbacks waiting on the open kind-10050 lookup]
        self._dm_relay_waiters = {}
        # GNOSTR-OUTBOX (NIP-65 outbox read model): pubkey -> (ts, [write
        # urls]) TTL cache, pubkey -> [callbacks on an open 10002 lookup],
        # indexers connected ONLY for outbox resolution (closed when the
        # last lookup settles), and the in-flight lookup count.
        self._outbox_cache = {}
        self._outbox_waiters = {}
        self._outbox_transient = set()
        self._outbox_inflight = 0
        # P4 batch probe state: token -> batch dict, sub_id -> token
        self._dm_status_batches = {}
        self._dm_status_by_sub = {}
        self._dm_status_seq = 0
        # Infinite-scroll phase 2: one in-flight history backfill at a time
        # (sub_id -> {"seen": set, "relay_count": int, "sent": float}).
        self._backfill_pending = {}
        # NIPW P1 longform (spec nipw2026-11-longform-v1): one-shot comment/
        # draft fetch fan-in (sub_id -> fetch-state dict, see
        # fetch_article_comments / fetch_drafts), plus the open opt-in
        # article-section sub_ids close_article_section can CLOSE.
        self._longform_fetches = {}
        self._longform_section_subs = set()
        self._goal_section_subs = set()
        # NIPW1123-P1-C3: which relays host each article (30023 arrival
        # evidence) and/or its comments (1111 fetch hits) — comment posts
        # fan to these ∪ the default write relays.
        # NIPW1123-P1-C4: same evidence shape for draft wraps (31234/30024
        # fetch hits), keyed by wrap id — publish/delete targets.
        self._longform_article_relays = {}
        self._longform_draft_relays = {}
        self._dm_poll_source = None  # GLib source id for the DM freshness poll
        # RELAY-AUTOSYNC: periodic two-way drift sync state. _relay_ts /
        # _relay_tombstones are per-account {url: epoch} stamps written by
        # the entry mutations (the local clock of the LWW merge); the timer
        # is armed by set_keys and must die with the session (account
        # switch teardown — no timer leaks).
        self._relay_ts = {}
        self._relay_tombstones = {}
        self._relay_autosync_source = None
        self._autosync_pending = False
        self._autosync_conflict_sig = None
        # GNOSTR-RELAYCFG-R5 (spec relay-config-ordering-truth-v1 §4
        # user-visible state): account-level publish confidence + the open
        # conflict set the relay page renders. relay_list_last_publish is
        # {ts, ok} for the NEWEST published 10002 (set from the OK handler);
        # relay_sync_conflicts is [{url, reason, remote_ts, remote_roles}]
        # (remote_roles None = the relay deleted the url). Both are account
        # state: swapped with the bucket on switch, cleared on logout.
        self.relay_list_last_publish = None
        self._relay_list_event_id = None
        self.relay_sync_conflicts = []
        # GNOSTR-RELAYCFG-R3: the open own-10002 collect window (None =
        # closed). Shape: {sub_id, count, seen, best, timer, reason} —
        # see pull_relay_list / _settle_relay_pull.
        self._relay_pull = None
        # P5 throttle: timestamps (time.time()) of new-conversation
        # initiations in the rolling hour. In-memory only by design — a
        # persisted counter would punish the user after a restart for sends
        # the relays already accepted.
        self._dm_initiation_times = collections.deque()
        self.metrics = {}
        # --- trust-shield-v1 (NIP-85 WoT spam collapse; default OFF) ---
        # All inert while `trust-shield` is false (flag-off = byte-for-byte
        # pre-feature behavior). In-memory by design: pending/revealed
        # describe this session; durable ranks live in the trust_ranks table.
        self._trust_pending = set()  # rendered authors awaiting a rank REQ
        # curation-packs P1 §8.4: TTL cache replaces the session-only
        # 'no rank' set — positives AND negatives ('provider answered: no
        # rank for X') cached 1 h. Negatives are load-bearing: the fetch
        # trigger is 'no fresh cache entry', so without them every render
        # of an unrated author re-fires a batch REQ.
        self._rank_ttl = trust_shield.RankTTLCache()
        self._trust_revealed = set()  # 'Show post' session reveals
        self._trust_batch = None  # in-flight {subjects, fallback} (single flight)
        self._trust_flush_source = None  # 30 s coalescing timer
        self._trust_seq = 0
        self._trust_dead = False  # provider unreachable -> shield inert this session
        # spam-rungs-v1 rung 2 state: rolling (digest, author) window of
        # rendered feed events for the cross-account duplicate detector.
        # In-memory like the rest of the session trust state.
        self._trust_dup_window = trust_shield.DuplicateWindow()
        self._trust_zero_rounds = 0  # consecutive #d-empty EOSE answers (Q1)
        self._trust_fallback_used = False  # limit:500 fallback fires once
        self._trust_follows = None  # follows cache; contacts-updated invalidates
        self.connect("contacts-updated", self._on_contacts_for_trust)
        # --- tor-v1-status (spec gnostr-tor-onion-support-v1 §A.2) ---
        # TorState is derived, never stored twice: proxy-enabled decides
        # DISABLED, the probe decides REACHABLE/DOWN. _tor_probe_reason
        # distinguishes the auth-required tooltip; _tor_probe_inflight keeps
        # overlapping schedule triggers from stacking worker threads;
        # _tor_retry_source is the single 30 s DOWN timer; _tor_onion_failures
        # counts consecutive proxy-refused onion connect failures while
        # REACHABLE (A.2.1 item 5).
        self.tor_state = (
            TorState.DISABLED
            if not proxy_settings.proxy_get("proxy-enabled")
            else TorState.DOWN
        )
        self._tor_probe_reason = "ok"
        self._tor_probe_inflight = False
        self._tor_retry_source = None
        self._tor_onion_failures = 0
        self.config_file = os.path.join(
            GLib.get_user_config_dir(), "gnostr", "config.json"
        )
        # Device state (spec multi-account-switching-v1 §B/§C): defaults so
        # the attributes exist even when load_config early-returns (missing
        # or corrupt config); load_config overwrites them.
        self.accounts_registry = {}
        self.current_account = None
        self.global_relay_entries = []
        # GNOSTR-RELAYCFG-R4: per-account user rank over the merged effective
        # view (spec relay-config-ordering-truth-v1 §2). Empty = today's
        # implicit order (account container order, then global).
        self.relay_order = []
        self.load_config()
        # Fresh install (no config yet): the default relays become entries
        # too, so the entry API always has a list to work with. Not saved
        # until the first mutation — a read-only startup writes no file.
        if self.relay_entries is None:
            self.relay_entries = gnostr.relay_entries.entries_from_legacy(
                DEFAULT_RELAYS
            )
        # A.2.1 item 1: probe at startup iff proxy-enabled.
        if proxy_settings.proxy_get("proxy-enabled"):
            self.probe_tor()

    def load_config(self):
        self._config_payload = {}
        self._legacy_cfg = {}
        # Device state (spec multi-account-switching-v1 §B/§C): reset first,
        # then restore from config.json — the registry, the startup target
        # and the global relay list are top-level and survive every switch.
        self.accounts_registry = {}
        self.current_account = None
        self.global_relay_entries = []
        self.relay_order = []
        if os.path.exists(self.config_file):
            try:
                with open(self.config_file, "r") as f:
                    data = json.load(f)
            except Exception:
                return
            if not isinstance(data, dict):
                return
            self._config_payload = data
            reg = data.get("accounts_registry")
            if isinstance(reg, dict):
                for k, v in reg.items():
                    pk = str(k or "").strip().lower()
                    if pk and isinstance(v, dict):
                        self.accounts_registry[pk] = {
                            "added_at": v.get("added_at"),
                            "last_used": v.get("last_used"),
                        }
            cur = data.get("current_account")
            if isinstance(cur, str) and cur.strip():
                self.current_account = cur.strip().lower()
            glob = gnostr.relay_entries.normalize_entries(
                data.get("global_relay_entries")
            )
            for e in glob:
                e["global"] = True
            self.global_relay_entries = glob
            re_ = gnostr.relay_entries.normalize_entries(data.get("relay_entries"))
            if re_:
                self.relay_entries = re_
            elif data.get("relays"):
                # Legacy migration (spec §A): derive entries from the flat
                # list (sorted, default roles) and persist immediately.
                self.relay_entries = gnostr.relay_entries.entries_from_legacy(
                    data.get("relays")
                )
                self.save_config()
            page = data.get("settings_page")
            if isinstance(page, str) and page:
                self.settings_page = page
            # GNOSTR-RELAYCFG-R4: unified order over the merged view (spec
            # relay-config-ordering-truth-v1 §2). Missing/empty = today's
            # implicit order — no migration.
            self.relay_order = gnostr.relay_entries.clean_relay_order(
                data.get("relay_order")
            )
            # Pre-login view = legacy top-level bucket; the first account to
            # bind adopts it (one-time), later accounts start from defaults.
            self._legacy_cfg = {
                "relay_entries": getattr(self, "relay_entries", None),
                "settings_page": getattr(self, "settings_page", None),
                "relay_order": list(getattr(self, "relay_order", None) or []),
            }

    def _apply_account_config(self, pub):
        """Swap relay_entries / settings_page to the bound account's bucket
        (spec nipw-accounts-v1 §2: relay config is account state, not device
        state — account B must never inherit account A's relay set).
        pub=None (logout) restores the pre-login legacy/default view."""
        payload = dict(getattr(self, "_config_payload", {}) or {})
        self._config_payload = payload
        accounts = payload.setdefault("accounts", {})
        pub = (pub or "").strip().lower()
        legacy = getattr(self, "_legacy_cfg", {}) or {}
        if not pub:
            self.relay_entries = list(
                legacy.get("relay_entries") or []
            ) or gnostr.relay_entries.entries_from_legacy(DEFAULT_RELAYS)
            self.settings_page = legacy.get("settings_page")
            # R4: the order is account state too — logout restores the
            # pre-login (legacy top-level) view.
            self.relay_order = list(legacy.get("relay_order") or [])
            # Pre-login view: the nag default (OFF) always applies logged out.
            self.ignore_backup_warning = False
            self._relay_ts = {}
            self._relay_tombstones = {}
            # R5: publish confidence + open conflicts are account state.
            self.relay_list_last_publish = None
            self.relay_sync_conflicts = []
            return
        sec = accounts.get(pub)
        if sec is None:
            # First login for this account on this install: adopt the legacy
            # top-level bucket when one exists, else start on defaults.
            sec = {}
            if legacy.get("relay_entries"):
                sec["relay_entries"] = legacy["relay_entries"]
            if legacy.get("settings_page"):
                sec["settings_page"] = legacy["settings_page"]
            if legacy.get("relay_order"):
                sec["relay_order"] = legacy["relay_order"]
            accounts[pub] = sec
            self._legacy_cfg = {}
            self.save_config()
        re_ = gnostr.relay_entries.normalize_entries(sec.get("relay_entries"))
        self.relay_entries = re_ or gnostr.relay_entries.entries_from_legacy(
            DEFAULT_RELAYS
        )
        # R4: per-account unified order (empty = implicit order).
        self.relay_order = gnostr.relay_entries.clean_relay_order(
            sec.get("relay_order")
        )
        # RELAY-AUTOSYNC: the LWW clocks are account state like the relay
        # set itself — account B must never inherit account A's stamps.
        self._relay_ts = _stamp_map(sec.get("relay_entry_ts"))
        self._relay_tombstones = _stamp_map(sec.get("relay_deleted_ts"))
        # R5: the publish-confidence line survives restarts with the account
        # bucket; a malformed/absent value degrades to "never published".
        lp = sec.get("relay_last_publish")
        try:
            self.relay_list_last_publish = (
                {"ts": int(lp["ts"]), "ok": bool(lp.get("ok"))}
                if isinstance(lp, dict)
                else None
            )
        except (TypeError, ValueError, KeyError):
            self.relay_list_last_publish = None
        # Open conflicts are transient (they describe one reconcile pass):
        # a restart re-derives them from the next pull, never from config.
        self.relay_sync_conflicts = []
        page = sec.get("settings_page")
        self.settings_page = page if isinstance(page, str) and page else None
        # BACKUP-DISMISS: the opt-out is account state — switching accounts
        # re-evaluates that account's flag (default OFF for a fresh bucket).
        self.ignore_backup_warning = bool(sec.get("ignore_backup_warning"))

    def purge_account(self, pubkey):
        """Delete every local row + config bucket belonging to pubkey
        (spec nipw-accounts-v1 §2 'delete account data'). Shared public
        caches (events/profiles/zaps) stay — they are not account data.
        The keyring entry is the caller's job (main.py logout flow).
        Call AFTER set_keys(None, None) so nothing rewrites the bucket."""
        pubkey = (pubkey or "").strip().lower()
        if not pubkey:
            return 0
        n = 0
        try:
            if getattr(self, "db", None) is not None:
                n += self.db.purge_account(pubkey)
        except Exception:
            traceback.print_exc()
        gw = getattr(self, "_groups_gateway", None)
        if gw is not None:
            try:
                n += gw.purge_account(pubkey)
            except Exception:
                traceback.print_exc()
        dm = getattr(self, "dm_gateway", None)
        if dm is not None and getattr(dm, "_our_pubkey_override", pubkey) == pubkey:
            try:
                dm.clear_all()
            except Exception:
                traceback.print_exc()
        try:
            payload = dict(getattr(self, "_config_payload", {}) or {})
            accounts = payload.get("accounts") or {}
            if pubkey in accounts:
                del accounts[pubkey]
                self._config_payload = payload
                if (getattr(self, "my_pubkey", None) or "").lower() != pubkey:
                    self.save_config()
        except Exception:
            traceback.print_exc()
        return n

    def set_settings_page(self, page_id):
        """Persist the last-used Settings page (spec §B AC6). No write when
        unchanged — page switches must not spam the config file."""
        if not page_id or page_id == self.settings_page:
            return
        self.settings_page = page_id
        self.save_config()

    def set_ignore_backup_warning(self, flag):
        """BACKUP-DISMISS: persist the per-account 'Ignore backup warning'
        opt-out into the config.json accounts:<pk> bucket (same store as
        settings_page). No write when unchanged."""
        flag = bool(flag)
        if flag == bool(getattr(self, "ignore_backup_warning", False)):
            return
        self.ignore_backup_warning = flag
        self.save_config()

    def save_config(self):
        d = os.path.dirname(self.config_file)
        if not os.path.exists(d):
            os.makedirs(d, exist_ok=True)
        try:
            payload = {}
            accounts = dict(
                (getattr(self, "_config_payload", {}) or {}).get("accounts") or {}
            )
            pub = (getattr(self, "my_pubkey", None) or "").strip().lower()
            if pub:
                # Per-account bucket (spec nipw-accounts-v1 §2): relay set
                # and last settings page follow the account, not the device.
                accounts[pub] = {
                    "relay_entries": getattr(self, "relay_entries", None) or [],
                    "settings_page": getattr(self, "settings_page", None),
                    # R4: unified order is account state (spec
                    # relay-config-ordering-truth-v1 §2).
                    "relay_order": list(getattr(self, "relay_order", None) or []),
                    "ignore_backup_warning": bool(
                        getattr(self, "ignore_backup_warning", False)
                    ),
                    # RELAY-AUTOSYNC LWW clocks (per-url change stamps and
                    # deletion tombstones) travel with the account bucket.
                    "relay_entry_ts": dict(getattr(self, "_relay_ts", None) or {}),
                    "relay_deleted_ts": dict(
                        getattr(self, "_relay_tombstones", None) or {}
                    ),
                    # R5: publish-confidence line ({ts, ok} of the newest
                    # accepted 10002) travels with the account bucket.
                    "relay_last_publish": getattr(
                        self, "relay_list_last_publish", None
                    ),
                }
                payload["accounts"] = accounts
            else:
                if getattr(self, "relay_entries", None):
                    payload["relay_entries"] = self.relay_entries
                    # Legacy mirror so older builds reading "relays" never
                    # lose the set (derived from entries, enabled only).
                    payload["relays"] = gnostr.relay_entries.enabled_urls(
                        self.relay_entries
                    )
                else:
                    payload["relays"] = list(self.relay_urls)
                if getattr(self, "settings_page", None):
                    payload["settings_page"] = self.settings_page
                if getattr(self, "relay_order", None):
                    # R4: pre-login (legacy top-level) view of the order.
                    payload["relay_order"] = list(self.relay_order)
                if accounts:
                    payload["accounts"] = accounts
            # Device state (spec multi-account-switching-v1 §B/§C): persisted
            # regardless of which account is bound — unlike the accounts:<pk>
            # buckets these survive logout and every account switch.
            payload["accounts_registry"] = (
                getattr(self, "accounts_registry", None) or {}
            )
            cur = getattr(self, "current_account", None)
            if cur:
                payload["current_account"] = cur
            payload["global_relay_entries"] = (
                getattr(self, "global_relay_entries", None) or []
            )
            # RELAY-AUTOSYNC device knob (sync interval minutes): the payload
            # is rebuilt from scratch each save, so carry the knob over or a
            # user-set interval would vanish on the first mutation.
            _prev = getattr(self, "_config_payload", {}) or {}
            if "relay_sync_interval_min" in _prev:
                payload["relay_sync_interval_min"] = _prev["relay_sync_interval_min"]
            with open(self.config_file, "w") as f:
                json.dump(payload, f)
            self._config_payload = payload
        except Exception:
            pass

    # --- account registry (spec multi-account-switching-v1 §B) --------------
    #
    # Device-level roster of accounts seen on this install, persisted
    # top-level in config.json. NO secrets and NO profile data — display
    # fields come from the profiles table via list_accounts(). Unlike the
    # accounts:<pk> buckets these survive logout and every switch.

    def add_account(self, pubkey):
        """Register an account (idempotent: an existing row is only touched).
        Returns True when a new row was added."""
        pubkey = (pubkey or "").strip().lower()
        if not pubkey:
            return False
        reg = getattr(self, "accounts_registry", None)
        if reg is None:
            reg = {}
            self.accounts_registry = reg
        now = int(time.time())
        if pubkey in reg:
            reg[pubkey]["last_used"] = now
            self.save_config()
            return False
        reg[pubkey] = {"added_at": now, "last_used": now}
        self.save_config()
        return True

    def touch_account(self, pubkey):
        """Refresh last_used (login / switch to an account)."""
        pubkey = (pubkey or "").strip().lower()
        reg = getattr(self, "accounts_registry", None) or {}
        row = reg.get(pubkey)
        if row is None:
            return False
        row["last_used"] = int(time.time())
        self.save_config()
        return True

    def set_current_account(self, pubkey):
        """Remember the startup target (spec §B). None clears it."""
        pubkey = (pubkey or "").strip().lower() or None
        if pubkey == getattr(self, "current_account", None):
            return
        self.current_account = pubkey
        self.save_config()

    def remove_account_row(self, pubkey):
        """Drop the registry row (Remove account flow). Clears
        current_account when it pointed at the removed account."""
        pubkey = (pubkey or "").strip().lower()
        reg = getattr(self, "accounts_registry", None) or {}
        if pubkey not in reg:
            return False
        del reg[pubkey]
        if getattr(self, "current_account", None) == pubkey:
            self.current_account = None
        self.save_config()
        return True

    def list_accounts(self):
        """Registry rows joined with local profile metadata, most-recently
        used first (spec §B). Display fields come from the profiles table
        (kind-0), never from the registry itself."""
        reg = getattr(self, "accounts_registry", None) or {}
        db = getattr(self, "db", None)
        out = []
        for pub, row in reg.items():
            item = {
                "pubkey": pub,
                "added_at": (row or {}).get("added_at"),
                "last_used": (row or {}).get("last_used"),
            }
            get_profile = getattr(db, "get_profile", None)
            if callable(get_profile):
                try:
                    profile = get_profile(pub)
                except Exception:
                    profile = None
                if isinstance(profile, dict):
                    for k in ("name", "display_name", "picture"):
                        item[k] = profile.get(k)
            out.append(item)
        out.sort(key=lambda r: (-(r.get("last_used") or 0), -(r.get("added_at") or 0)))
        return out

    # --- global relays (spec multi-account-switching-v1 §C) -----------------
    #
    # `global` is a LOCAL entry flag (same nature as search/sync — never a
    # wire marker). Global entries live in the device-level
    # global_relay_entries list (top-level config.json), NOT in the bound
    # account's bucket: logout/switch can never disable them because they
    # are structurally outside the account state. The effective connection
    # and routing set is always account entries ∪ global entries (dedupe by
    # url, global wins) — relay_urls, connect_all and the role routers all
    # see the merged set.

    def _effective_relay_entries(self):
        """Account entries ∪ global entries; a url present in both lists uses
        the GLOBAL entry (its roles/enabled win). GNOSTR-RELAYCFG-R4 (spec
        relay-config-ordering-truth-v1 §2): the merged view is then sorted by
        position in the per-account ``relay_order`` — membership stays in the
        containers, order lives in the one list. Urls absent from
        ``relay_order`` sort after all listed ones in today's implicit order
        (Python's sort is stable); empty/missing ``relay_order`` reproduces
        pre-R4 behavior exactly."""
        account = self.__dict__.get("relay_entries")
        glob = getattr(self, "global_relay_entries", None) or []
        if not glob:
            merged = account
        elif account is None:
            merged = list(glob)
        else:
            by_url = {e["url"]: e for e in glob}
            account_urls = {e["url"] for e in account}
            merged = [by_url.get(e["url"], e) for e in account]
            merged.extend(e for e in glob if e["url"] not in account_urls)
        order = getattr(self, "relay_order", None) or []
        if order and merged:
            pos = {u: i for i, u in enumerate(order)}
            merged = sorted(merged, key=lambda e: pos.get(e["url"], len(order)))
        return merged

    def effective_relay_entries(self):
        """Public accessor for the merged effective entries (account ∪
        global, dedupe by url, global wins). RELAY-GLOBAL-FIX: this is what
        the relay list renders AND what kind-10002 publishes, so the app's
        effective set and the user's published list converge."""
        return self._effective_relay_entries()

    def _entry_store(self, url):
        """(containing list, entry) for the EFFECTIVE entry of url: the
        global list wins over the account bucket (same precedence as
        _effective_relay_entries). (None, None) when unknown. Every entry
        mutation resolves through here so global entries stay
        editable/removable like any other row (RELAY-GLOBAL-FIX)."""
        url = str(url).rstrip("/")
        glob = getattr(self, "global_relay_entries", None) or []
        entry = gnostr.relay_entries.entry_for(glob, url)
        if entry is not None:
            return glob, entry
        entry = gnostr.relay_entries.entry_for(self.relay_entries or [], url)
        if entry is not None:
            return self.relay_entries, entry
        return None, None

    def set_relay_global(self, url, flag):
        """Move an entry between the account bucket and the device-level
        global list (roles + enabled preserved). flag=True globalizes an
        account entry; flag=False returns it to the account bucket.
        Returns True when the entry moved."""
        re_ = gnostr.relay_entries
        url = str(url or "").strip().rstrip("/")
        if not url:
            return False
        glob = getattr(self, "global_relay_entries", None)
        if glob is None:
            glob = []
            self.global_relay_entries = glob
        if getattr(self, "relay_entries", None) is None:
            self.relay_entries = []
        account = self.relay_entries
        if flag:
            entry = re_.entry_for(account, url)
            if entry is None:
                return False  # already global or unknown url
            account.remove(entry)
            entry.pop("global", None)
            entry["global"] = True
            glob.append(entry)
        else:
            entry = re_.entry_for(glob, url)
            if entry is None:
                return False
            glob.remove(entry)
            entry.pop("global", None)
            account.append(entry)
        self.save_config()
        self.emit("relay-list-updated")
        # RELAY-GLOBAL-FIX: the effective set (and thus the published 10002)
        # is usually unchanged by a move — but a shadow copy in the other
        # list can flip which entry wins, so always re-publish (debounced).
        self._schedule_relay_list_publish()
        return True

    # --- relay entries: derived relay_urls + entry API (spec §A) -----------
    #
    # Public surface for the Settings UI card (RELSET-3):
    #   relay_entries            list of {"url", "roles", "enabled"} (order =
    #                            user preference; mutate ONLY via the API below)
    #   relay_urls               derived set: enabled entries' urls (legacy)
    #   add_relay_entry(url, roles=None)     append (default roles read+write)
    #   remove_relay_entry(url)              delete entry + close connection
    #   set_relay_roles(url, roles)          replace roles (canonical order)
    #   set_relay_enabled(url, enabled)      park / unpark (intent persists)
    #   move_relay_entry(url, delta)         reorder (-1 up, +1 down)
    #   import_relays_from_profile(urls)     merge, keep roles/order
    # Every mutation persists via save_config() and emits relay-list-updated;
    # membership changes re-publish kind-10002 (debounced).

    @property
    def relay_urls(self):
        """Derived: urls of ENABLED entries, in preference order. When no
        entry model is present (legacy fakes / pre-migration), returns the
        plain set assigned directly."""
        entries = self.__dict__.get("relay_entries")
        if entries is not None:
            # multi-account-switching-v1 §C: effective set = enabled account
            # entries ∪ enabled global entries (dedupe by url, global wins).
            _eff = getattr(self, "_effective_relay_entries", None)
            eff = _eff() if callable(_eff) else entries
            return set(gnostr.relay_entries.enabled_urls(eff))
        return self.__dict__.get("_relay_urls_fallback", set())

    @relay_urls.setter
    def relay_urls(self, urls):
        urls = set(urls or [])
        # Global urls are device state (§C): a legacy set-assignment must
        # never clone them into the account bucket.
        urls -= {e["url"] for e in getattr(self, "global_relay_entries", None) or []}
        if self.__dict__.get("relay_entries") is not None:
            # Keep the entry model in sync: add missing, drop absent. Parked
            # entries survive — relay_urls only ever lists enabled urls, so
            # a legacy set-assignment must not silently delete parking.
            entries = self.relay_entries or []
            keep = [
                e for e in entries if e["url"] in urls or not e.get("enabled", True)
            ]
            added = {e["url"] for e in keep}
            keep.extend(
                gnostr.relay_entries.make_entry(u) for u in sorted(urls - added)
            )
            self.relay_entries = keep
        else:
            self.__dict__["_relay_urls_fallback"] = urls

    def _stamp_relay_change(self, url, deleted=False):
        """RELAY-AUTOSYNC local clock: stamp the per-url change time the
        LWW merge compares against the remote 10002 created_at. A delete
        becomes a tombstone (so a remote copy newer than the delete is not
        resurrected, and an unpublished delete still wins). No-op without
        the entry model (legacy fakes)."""
        url = str(url or "").strip().rstrip("/")
        if not url:
            return
        ts = int(time.time())
        stamps = self.__dict__.setdefault("_relay_ts", {})
        tombs = self.__dict__.setdefault("_relay_tombstones", {})
        if deleted:
            tombs[url] = ts
            stamps.pop(url, None)
        else:
            stamps[url] = ts
            tombs.pop(url, None)

    def add_relay_entry(self, url, roles=None):
        """Append an entry (list order = preference; new relays go last).
        Default roles [read, write]. Connects + re-publishes 10002."""
        re_ = gnostr.relay_entries
        entry = re_.make_entry(url, roles)
        if not entry["url"] or re_.entry_for(self.relay_entries, entry["url"]):
            return False
        glob = getattr(self, "global_relay_entries", None) or []
        if re_.entry_for(glob, entry["url"]):
            return False  # already present as a global entry
        self.relay_entries.append(entry)
        self._stamp_relay_change(entry["url"])
        self.save_config()
        if host_is_onion(entry["url"]) and self.tor_state != TorState.REACHABLE:
            self.probe_tor()
        self.add_relay_connection(entry["url"])
        self.emit("relay-list-updated")
        self._schedule_relay_list_publish()
        return True

    def remove_relay_entry(self, url):
        url = str(url).rstrip("/")
        # RELAY-GLOBAL-FIX: a global entry lives in the device-level list —
        # remove from BOTH lists so the row's trash button works for it.
        removed = False
        account = self.relay_entries or []
        for store in (
            account,
            getattr(self, "global_relay_entries", None) or [],
        ):
            entry = gnostr.relay_entries.entry_for(store, url)
            if entry is not None:
                store.remove(entry)
                removed = True
                # RELAY-AUTOSYNC: only the account bucket participates in
                # the LWW merge (global entries are preserved device state)
                # — tombstone exactly what left the account list.
                if store is account:
                    self._stamp_relay_change(url, deleted=True)
        if not removed:
            return False
        self.save_config()
        if url in self.active_relays:
            self.active_relays[url].close()
            del self.active_relays[url]
        self.emit("relay-list-updated")
        self._schedule_relay_list_publish()
        return True

    def set_relay_roles(self, url, roles):
        """Replace an entry's roles (canonical order applied). Resolves
        through _entry_store so global entries stay editable."""
        _store, entry = self._entry_store(url)
        if entry is None:
            return False
        entry["roles"] = gnostr.relay_entries.normalize_roles(roles)
        self._stamp_relay_change(url)
        self.save_config()
        # relay-roles-v2 §5: granting Write again IS the user re-enabling the
        # relay — lift the automatic quiet suspensions (blocked/PoW/kind).
        quiet = getattr(gnostr, "relay_quiet", None)
        if quiet is not None and "write" in (entry["roles"] or ()):
            quiet.reenable(str(url).rstrip("/"))
        self.emit("relay-list-updated")
        self._schedule_relay_list_publish()
        return True

    # -- NIP-50 search routing (RELAY-ROLES card) ----------------------------
    def _search_relays(self):
        """Connected relays carrying the search role. Deliberately STRICT:
        unlike read/write routing there is no fallback to the whole pool —
        a REQ with a "search" filter is noise on a relay the user did not
        opt into NIP-50.

        GNOSTR-SEARCH2 (spec §2.2 invariant 2): a relay whose NIP-11 doc is
        cached and does NOT list supported_nips 50 never gets a search REQ —
        the spec's fallback matrix says skip silently, no user-visible error.
        No cached doc = unknown capability; the user marked it search-role by
        hand, which is the explicit consent to tolerate unknown behavior."""
        re_ = gnostr.relay_entries
        _eff = getattr(self, "_effective_relay_entries", None)
        _entries = _eff() if callable(_eff) else getattr(self, "relay_entries", None)
        wanted = set(re_.urls_for_role(_entries or [], "search"))
        out = {}
        for u, r in self.active_relays.items():
            if u not in wanted:
                continue
            # groups.peek_nip11: (doc, ts) of the FRESH SUCCESS entry, or
            # None (never fetches; negative entries are invisible = unknown).
            hit = groups.peek_nip11(u)
            if hit is not None and not groups.nip11_supports_nip50(hit[0]):
                continue
            out[u] = r
        return out

    def search_text(
        self,
        query,
        kinds=None,
        since=None,
        limit=NIP50_RESULTS_LIMIT,
        kind_chip=None,
        since_chip=None,
        now=None,
    ):
        """NIP-50 full-text search: REQ {"search": query, ...} to search-role
        relays ONLY (never the read/write pool), snapshot-style (auto-close on
        EOSE). Returns the query_id (int) when routed; None when nothing is
        connected with the search role — the UI then shows the 'no search
        relays configured' hint. Results arrive exactly once on the
        note-search-results signal (query_id, JSON list), when every search
        relay echoed EOSE for the sub or after NIP50_SEARCH_TIMEOUT_S.

        GNOSTR-SEARCH2 P1 (spec §2.2/§2.3): the REQ frame is built by
        search_core.build_text_req — sub_id ``gsearch:<hash>:p<page>`` and
        the §9.2 payload vector — and the emitted result set has already
        passed the quality pipeline (§5.1 mute drop + §5.2 match
        verification); per-relay precision lands in
        ``self.search_quality_report``. ``kinds``/``since`` carry the §2.2
        chip state (None = the Notes/Any-time defaults); ``kind_chip``/
        ``since_chip``/``now`` are deterministic overrides for the wire
        vectors. Pagination (until/page>1) is P2 — no offset, ever (§7)."""
        query = (query or "").strip()
        if not query:
            return None
        relays = self._search_relays()
        if not relays:
            return None
        qid = getattr(self, "_search_seq", 0) + 1
        self._search_seq = qid
        if not hasattr(self, "_search_pending"):
            self._search_pending = {}
        now = int(time.time()) if now is None else int(now)
        sub_id, filt = search_core.build_text_req(
            query,
            kind_chip or search_core.chip_for_kinds(kinds),
            since_chip or search_core.chip_for_since(since, now),
            now=now,
            limit=limit,
        )
        # nip01_sub_id clamp (NIP-01 <64 guard, C6): 'gsearch:<8>:p1' is short
        # and passes through byte-identical — the wrap keeps the static audit
        # and the REQ/CLOSE same-id contract uniform across every producer.
        sub_id = nip01_sub_id(sub_id)
        self._search_pending[qid] = {
            "sub_id": sub_id,
            "results": {},  # event id -> event (dedup across relays)
            "eoses": 0,
            "expected": len(relays),
            "kind": "search",
            "tokens": search_core.tokenize_query(query),
            # relay url -> set of event ids that relay sent (precision
            # denominator, §5.2)
            "per_relay": {u: set() for u in relays},
        }
        for url, r in relays.items():
            watch = getattr(r, "watch_sub", None)
            if callable(watch):
                watch(
                    sub_id,
                    lambda ev, q=qid, u=url: self._search_note(q, ev, u),
                )
            r.subscribe(
                sub_id,
                filt,
                **_subscribe_kwargs(r, {"snapshot": True, "cls": CLS_SEARCH}),
            )
        GLib.timeout_add_seconds(
            NIP50_SEARCH_TIMEOUT_S, lambda: self._finish_search(qid) or False
        )
        return qid

    def search_lookup(self, stages, sequential=False):
        """§2.1 identifier point lookups: REQ each filter stage to ALL
        connected read relays (identifier filters are plain NIP-01
        ids/authors/#d — never gated on NIP-50). ``sequential`` stages only
        advance when the previous stage came back empty (the 64-hex 'event id
        or pubkey' case). Results land on note-search-results like a text
        query. Returns the query_id, or None with no read relays."""
        relays = self._read_relays()
        if not relays or not stages:
            return None
        qid = getattr(self, "_search_seq", 0) + 1
        self._search_seq = qid
        if not hasattr(self, "_search_pending"):
            self._search_pending = {}
        self._search_pending[qid] = {
            "sub_id": None,
            "results": {},
            "eoses": 0,
            "expected": len(relays),
            "kind": "lookup",
            "stages": list(stages),
            "stage": 0,
            "sequential": bool(sequential),
            "relays": relays,
        }
        self._send_lookup_stage(qid)
        return qid

    def _send_lookup_stage(self, qid):
        """REQ the current stage of a lookup query (one filter object per
        relay per §7; deterministic gsearch-family sub_id per stage)."""
        p = self._search_pending.get(qid)
        if p is None:
            return
        filt = p["stages"][p["stage"]]
        h = hashlib.sha256(
            json.dumps(filt, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()[:8]
        sub_id = nip01_sub_id(f"gsearch:lk:{h}:p{p['stage'] + 1}")
        p["sub_id"] = sub_id
        p["eoses"] = 0
        relays = p["relays"]
        for url, r in relays.items():
            watch = getattr(r, "watch_sub", None)
            if callable(watch):
                watch(sub_id, lambda ev, q=qid: self._search_note(q, ev))
            try:
                r.subscribe(
                    sub_id,
                    filt,
                    **_subscribe_kwargs(r, {"snapshot": True, "cls": CLS_SEARCH}),
                )
            except Exception:
                p["expected"] -= 1
        if p["expected"] <= 0:
            self._finish_search(qid)
            return
        GLib.timeout_add_seconds(
            NIP50_SEARCH_TIMEOUT_S, lambda: self._finish_search(qid) or False
        )

    def fetch_profiles_batch(self, pubkeys):
        """§3.2 profile enrichment: ONE batched kind-0 REQ for result authors
        missing from the local db (cap 50), snapshot-style to read relays.
        Events land through the normal ingest path (db.save_profile +
        'profile-updated'), so rows fill in place; no new signal."""
        pks, seen = [], set()
        for p in pubkeys or []:
            if p and p not in seen:
                seen.add(p)
                pks.append(p)
            if len(pks) >= 50:
                break
        if not pks:
            return
        self._meta_batch_seq = getattr(self, "_meta_batch_seq", 0) + 1
        sub_id = f"metabatch_{self._meta_batch_seq}"
        filt = {"kinds": [0], "authors": pks, "limit": len(pks)}
        for r in self._read_relays().values():
            try:
                r.request_once(sub_id, filt)
            except Exception:
                pass

    def _search_note(self, qid, ev, relay_url=None):
        """Per-relay collector for an open search/lookup query: dedup by
        event id (the same note can arrive from several relays) and record
        per-relay receipt for the §5.2 precision denominator."""
        p = getattr(self, "_search_pending", {}).get(qid)
        if not p or not isinstance(ev, dict) or not ev.get("id"):
            return
        if relay_url is not None and relay_url in p.get("per_relay", {}):
            p["per_relay"][relay_url].add(ev["id"])
        p["results"].setdefault(ev["id"], ev)

    def _search_eose(self, sub_id):
        """Called from _handle_eose for gsearch-family subs: a query settles
        as soon as every relay it was sent to has echoed EOSE. A sequential
        lookup whose current stage came back empty advances to the next stage
        instead of settling (§2.1 'then, if empty')."""
        qid = None
        for q, p in getattr(self, "_search_pending", {}).items():
            if p.get("sub_id") == sub_id:
                qid = q
                break
        if qid is None:
            return
        p = self._search_pending[qid]
        p["eoses"] += 1
        if p["eoses"] < p["expected"]:
            return
        if (
            p.get("kind") == "lookup"
            and p.get("sequential")
            and p["stage"] + 1 < len(p["stages"])
            and not p["results"]
        ):
            for r in p["relays"].values():
                w = getattr(r, "_sub_watch", None)
                if w:
                    w.pop(p["sub_id"], None)
            p["stage"] += 1
            self._send_lookup_stage(qid)
            return
        GLib.idle_add(self._finish_search, qid)

    def _finish_search(self, qid):
        """Emit note-search-results once (idempotent: second call is a
        no-op). Newest first — the UI shows a feed, not a history. Text
        queries additionally run the §5.1/§5.2 quality pipeline here: mute
        drop, match verification, and per-relay precision scoring (the
        precision numerator counts match-verified events only — mute drop is
        orthogonal to whether the relay actually matched)."""
        p = getattr(self, "_search_pending", {}).pop(qid, None)
        if p is None:
            return False
        for r in self.active_relays.values():
            w = getattr(r, "_sub_watch", None)
            if w and p.get("sub_id"):
                w.pop(p["sub_id"], None)
        events = sorted(
            p["results"].values(),
            key=lambda e: e.get("created_at", 0),
            reverse=True,
        )
        if p.get("kind") == "search":
            tokens = p.get("tokens") or []
            verified = [ev for ev in events if search_core.event_matches(ev, tokens)]
            muted = search_core.muted_pubkeys(self.db)
            events = [ev for ev in verified if ev.get("pubkey") not in muted]
            verified_ids = {ev["id"] for ev in verified}
            scorer = search_core.PrecisionScorer()
            report = {}
            for url, ids in (p.get("per_relay") or {}).items():
                kept_n = len(ids & verified_ids)
                scorer.record(url, len(ids), kept_n)
                report[url] = {
                    "received": len(ids),
                    "kept": kept_n,
                    "precision": scorer.precision(url),
                    "low_precision": scorer.is_low_precision(url),
                }
            self.search_quality_report = report
        self.emit("note-search-results", str(qid), json.dumps(events))
        return False

    def set_relay_enabled(self, url, enabled):
        """Park (False) or unpark (True) an entry. Parked entries persist but
        never connect — distinct from the idle-park mechanism (spec §A).
        Resolves through _entry_store so global entries stay parkable."""
        _store, entry = self._entry_store(url)
        if entry is None:
            return False
        entry["enabled"] = bool(enabled)
        self._stamp_relay_change(url)
        self.save_config()
        if entry["enabled"]:
            # §5: unparking an entry re-enables it — lift quiet suspensions.
            quiet = getattr(gnostr, "relay_quiet", None)
            if quiet is not None:
                quiet.reenable(str(url).rstrip("/"))
        if not entry["enabled"]:
            if url in self.active_relays:
                self.active_relays[url].close()
                del self.active_relays[url]
        else:
            self.add_relay_connection(url)
        self.emit("relay-list-updated")
        self._schedule_relay_list_publish()
        return True

    def move_relay_entry(self, url, delta):
        """Reorder one entry (-1 up, +1 down) on the MERGED effective view
        (GNOSTR-RELAYCFG-R4, spec relay-config-ordering-truth-v1 §2): swap
        url with its adjacent entry in the view, then write the full
        effective url order back to ``relay_order`` (materialized on first
        move). Cross-container moves become possible — a global relay can
        rank above account relays; membership never changes, only the order
        list. Same-container moves keep working (they just rewrite the same
        list). Persists + republishes the debounced 10002 (RELAY-GLOBAL-FIX:
        reorder is a mutation too — r-tag order follows preference order)."""
        url = str(url or "").strip().rstrip("/")
        view = self._effective_relay_entries() or []
        i = next((k for k, e in enumerate(view) if e["url"] == url), -1)
        if i < 0:
            return False
        j = max(0, min(len(view) - 1, i + int(delta)))
        if i == j:
            return False
        view = list(view)  # never mutate a container list in place
        view.insert(j, view.pop(i))
        self.relay_order = [e["url"] for e in view]
        self.save_config()
        self.emit("relay-list-updated")
        self._schedule_relay_list_publish()
        return True

    def import_relays_from_profile(self, urls, replace=False):
        """Import-from-profile. Default merge: new relays append with default
        roles, existing entries keep their roles and order. replace=True
        (explicit user Import click): local set becomes exactly the profile
        list; removed relays are disconnected, added ones are connected.
        Returns added urls.

        RELAY-GLOBAL-FIX: urls that already exist as GLOBAL entries are
        dropped from the incoming list before merging — the global entry is
        kept as-is (device state), so importing a 10002 that contains a
        global relay neither duplicates it into the account bucket nor
        hides it."""
        re_ = gnostr.relay_entries
        items = re_.coerce_items(urls)
        glob_urls = {
            e["url"] for e in getattr(self, "global_relay_entries", None) or []
        }
        if glob_urls:
            items = [it for it in items if it["url"] not in glob_urls]
        if replace and getattr(self, "relay_entries", None) is not None:
            added, removed = re_.replace_from_profile(self.relay_entries, items)
            if added or removed:
                self.save_config()
                for u in removed:
                    if u in self.active_relays:
                        self.active_relays[u].close()
                        del self.active_relays[u]
                for u in added:
                    self.add_relay_connection(u)
                self.emit("relay-list-updated")
            # No re-publish: the list came FROM the profile event.
            return added
        added = re_.merge_imported(self.relay_entries, items)
        if added:
            self.save_config()
            for u in added:
                self.add_relay_connection(u)
            self.emit("relay-list-updated")
            self._schedule_relay_list_publish()
        return added

    def _schedule_relay_list_publish(self):
        """Debounced kind-10002 re-publish (same pattern as today's relay
        add/remove): a burst of UI mutations lands one event. Falls back to
        an immediate publish when no main loop can arm the timer."""
        self._relay_list_dirty = True
        timer = getattr(self, "_relay_list_timer", None)
        if timer is not None:
            try:
                GLib.source_remove(timer)
                self._relay_list_timer = None
            except Exception:
                pass
        try:
            self._relay_list_timer = GLib.timeout_add_seconds(
                2, self._publish_relay_list_now
            )
        except Exception:
            self._publish_relay_list_now()
        return False

    def _publish_relay_list_now(self):
        self._relay_list_timer = None
        self._relay_list_dirty = False
        self.publish_relay_list()
        return False

    def flush_relay_list_publish(self):
        """Force the debounced kind-10002 publish immediately when dirty
        (spec multi-account-switching-v1 §D push / R2). The switch/logout
        flow calls this BEFORE set_keys(None, None) — after unbind there is
        no signer left to publish with. Returns True when an event went out."""
        timer = getattr(self, "_relay_list_timer", None)
        if timer is not None:
            try:
                GLib.source_remove(timer)
            except Exception:
                pass
            self._relay_list_timer = None
        if not getattr(self, "_relay_list_dirty", False):
            return False
        self._relay_list_dirty = False
        self.publish_relay_list()
        return True

    # --- RELAY-AUTOSYNC: periodic two-way drift sync ------------------------
    #
    # Timer lifecycle contract (acceptance: no leaks on account switch):
    # set_keys(pub) arms, set_keys(None, None) disarms — and switch_to_account
    # always passes through the unbind, so every switch tears the old timer
    # down before the new one arms. start is idempotent (replaces any live
    # source). The tick is a one-shot chain: each tick re-arms the next, so
    # the stored source id is always the ONLY live autosync timer.

    def _relay_sync_interval_s(self):
        """Interval from config.json top-level ``relay_sync_interval_min``
        (device setting; 0 disables). Default 15 min, clamped to
        [1, 1440] minutes so a typo can't DoS the relays."""
        try:
            raw = (getattr(self, "_config_payload", {}) or {}).get(
                "relay_sync_interval_min"
            )
            n = (
                int(raw)
                if raw is not None
                else gnostr.relay_autosync.DEFAULT_SYNC_INTERVAL_MIN
            )
        except (TypeError, ValueError):
            n = gnostr.relay_autosync.DEFAULT_SYNC_INTERVAL_MIN
        if n <= 0:
            return 0
        return max(1, min(n, 1440)) * 60

    def start_relay_autosync(self):
        """Arm the drift-sync timer (login / account switch in). First tick
        lands after FIRST_TICK_DELAY_S so the login replace-pull settles
        first, then every interval. No-op when signed out or disabled."""
        self.stop_relay_autosync()
        if not self.my_pubkey:
            return
        interval = self._relay_sync_interval_s()
        if interval <= 0:
            return
        delay = min(gnostr.relay_autosync.FIRST_TICK_DELAY_S, interval)
        try:
            self._relay_autosync_source = GLib.timeout_add_seconds(
                delay, self._relay_autosync_tick
            )
        except Exception:
            self._relay_autosync_source = None

    def stop_relay_autosync(self):
        """Disarm the timer and drop any in-flight pull flag (logout / switch
        out). Idempotent."""
        if getattr(self, "_relay_autosync_source", None) is not None:
            try:
                GLib.source_remove(self._relay_autosync_source)
            except Exception:
                pass
            self._relay_autosync_source = None
        # GNOSTR-RELAYCFG-R3: an open collect window belongs to the account
        # that opened it — never let candidates cross an account switch.
        self._cancel_relay_pull()

    def pull_relay_list(self, reason="pull"):
        """GNOSTR-RELAYCFG-R3 (spec relay-config-ordering-truth-v1 §4): the
        ONLY automatic own-10002 ingest path.

        REQs own kind-10002 to every read relay and COLLECTS candidates
        until every relay that received the REQ has echoed EOSE or the
        RELAYCFG_PULL_WINDOW_S window closes; then reconciles ONCE against
        the MAX-created_at candidate (newest-across-relays — never
        first-arrival) through _autosync_reconcile, so the tombstone /
        resurrection guard sits on the §D pull path (D1 fix). An open
        window absorbs repeat triggers (login, tick, replaced-policy), so a
        burst schedules exactly one reconcile. Returns True when a window
        was opened.
        """
        if not self.my_pubkey:
            return False
        if getattr(self, "_relay_pull", None) is not None:
            return False  # a window is already in flight — coalesce
        try:
            relays = self._read_relays()
        except Exception:
            relays = {}
        if not relays:
            # Nothing read-routable (pre-role entry model, legacy harness
            # fakes, or a session whose connected relays are write-only):
            # ask every connected relay rather than silently pull nothing.
            relays = dict(getattr(self, "active_relays", {}) or {})
        if not relays:
            return False
        # Builtins-only construction: ast-bound harnesses (tests/AGENTS.md)
        # bind this method into namespaces that do not import os/secrets.
        # Per-window monotonic seq keeps sub_ids unique without a module dep;
        # stays far under the NIP-01 64-char sub_id cap.
        self._relay_pull_seq = int(getattr(self, "_relay_pull_seq", 0)) + 1
        sub_id = "rp%s%x" % (self.my_pubkey[:12], self._relay_pull_seq)
        filt = {"kinds": [10002], "authors": [self.my_pubkey], "limit": 1}
        sent = 0
        for relay in relays.values():
            try:
                relay.request_once(sub_id, filt)
                sent += 1
            except Exception:
                pass
        if not sent:
            return False
        self._relay_pull = {
            "sub_id": sub_id,
            "count": sent,
            "seen": set(),
            "best": None,
            "timer": None,
            "reason": reason,
        }
        # _autosync_pending keeps its historical meaning — "an automatic
        # own-10002 fetch is in flight" — and is cleared when the window
        # settles, so the Import flag can never race a reconcile.
        self._autosync_pending = True
        try:
            self._relay_pull["timer"] = GLib.timeout_add(
                int(RELAYCFG_PULL_WINDOW_S * 1000), self._relay_pull_timeout
            )
        except Exception:
            pass
        return True

    def _cancel_relay_pull(self):
        """Drop an open collect window without reconciling (teardown)."""
        st = getattr(self, "_relay_pull", None)
        self._relay_pull = None
        self._autosync_pending = False
        if st and st.get("timer") is not None:
            try:
                GLib.source_remove(st["timer"])
            except Exception:
                pass

    def _relay_pull_collect(self, ev):
        """An own-10002 arrived while the window is open: it is a CANDIDATE,
        never an immediate state change (V4 — a first-arriving older event
        must not touch state; only the settle applies anything)."""
        st = getattr(self, "_relay_pull", None)
        if st is None:
            return
        best = st["best"]
        if best is None or (ev.get("created_at") or 0) > (best.get("created_at") or 0):
            st["best"] = ev

    def _relay_pull_eose(self, sub_id, relay_url):
        """Fan-in: the window closes when every relay that received the REQ
        has echoed EOSE for it (house settle pattern)."""
        st = getattr(self, "_relay_pull", None)
        if st is None or sub_id != st["sub_id"]:
            return
        st["seen"].add(relay_url)
        if len(st["seen"]) >= st["count"]:
            self._settle_relay_pull()

    def _relay_pull_timeout(self):
        """Wall-clock cap: a relay that never answers must not hold the
        window open forever. Returns False so the source is disarmed."""
        self._settle_relay_pull()
        return False

    def _settle_relay_pull(self):
        """Close the window and reconcile against the newest candidate."""
        st = getattr(self, "_relay_pull", None)
        if st is None:
            return
        self._relay_pull = None
        self._autosync_pending = False
        if st.get("timer") is not None:
            try:
                GLib.source_remove(st["timer"])
            except Exception:
                pass
        best = st["best"]
        if best is None:
            # No relay answered with an own-10002. Absence of an answer is
            # NOT drift — local state stands (only an EVENT with empty tags
            # means "the wire says the list is empty").
            return
        parsed = gnostr.relay_entries.parse_10002_tags(best.get("tags") or [])
        self._autosync_reconcile(parsed, best.get("created_at"))

    def _relay_autosync_tick(self):
        """One drift check: opens the same collect window as the §D pull
        (spec §4 — newest-across-relays, never first-arrival). Re-arms the
        next tick; returns False so exactly one source is ever live (and
        dies with stop/logout)."""
        self._relay_autosync_source = None
        if not self.my_pubkey:
            return False
        self.pull_relay_list("tick")
        interval = self._relay_sync_interval_s()
        if interval > 0:
            try:
                self._relay_autosync_source = GLib.timeout_add_seconds(
                    interval, self._relay_autosync_tick
                )
            except Exception:
                self._relay_autosync_source = None
        return False

    def _schedule_drift_reconcile(self):
        """Run one drift check NOW — the same collect window as a periodic
        autosync tick (newest own kind-10002 across relays; the answer
        routes through the same _autosync_reconcile ingest). Called by the
        replaced-rejection policy (relay-config-ordering-truth-v1 §4): the
        relays are ahead of the bytes we just tried to push, so convergence
        must not wait for the next tick. Coalescing: a drift REQ already in
        flight absorbs this trigger, so a burst of replaced rejections (one
        per event, or one per relay) schedules exactly one reconcile. No
        new timer is armed — the periodic chain owns itself."""
        self.pull_relay_list("replaced")

    def _autosync_reconcile(self, remote_entries, remote_ts):
        """Apply the LWW plan for a freshly fetched own kind-10002. Adds
        open connections, removals close them; conflicts are held back and
        surfaced once via relay-sync-conflicts (never silently). Returns the
        plan (tests assert on it)."""
        _eff = getattr(self, "_effective_relay_entries", None)
        eff = _eff() if callable(_eff) else (getattr(self, "relay_entries", None) or [])
        plan = gnostr.relay_autosync.reconcile(
            eff,
            remote_entries or [],
            remote_ts,
            getattr(self, "_relay_ts", None) or {},
            getattr(self, "_relay_tombstones", None) or {},
        )
        changed = False
        for entry in plan["add"]:
            if getattr(self, "relay_entries", None) is None:
                break  # legacy no-entry-model client: nothing to merge into
            self.relay_entries.append(gnostr.relay_entries.normalize_entry(entry))
            self.__dict__.setdefault("_relay_ts", {})[entry["url"]] = int(
                remote_ts or 0
            )
            self.add_relay_connection(entry["url"])
            changed = True
        for upd in plan["update"]:
            _store, entry = self._entry_store(upd["url"])
            if entry is None:
                continue
            entry["roles"] = gnostr.relay_entries.normalize_roles(upd["roles"])
            entry["enabled"] = bool(upd.get("enabled", True))
            self.__dict__.setdefault("_relay_ts", {})[upd["url"]] = int(remote_ts or 0)
            changed = True
        for url in plan["remove"]:
            entry = gnostr.relay_entries.entry_for(self.relay_entries or [], url)
            if entry is not None:
                self.relay_entries.remove(entry)
                if url in self.active_relays:
                    self.active_relays[url].close()
                    del self.active_relays[url]
                changed = True
        for url in plan["prune_tombstones"]:
            if (getattr(self, "_relay_tombstones", None) or {}).pop(
                url, None
            ) is not None:
                changed = True
        if changed:
            self.save_config()
            self.emit("relay-list-updated")
        if plan["publish"]:
            self._schedule_relay_list_publish()
        # RELAYCFG-R5 (spec §4): keep the conflict set structured so the relay
        # page can render one persistent row per url (reason + remote roles
        # for the Accept-relay override). The signal stays a (str,) summary —
        # the toast path is unchanged; the UI reads relay_sync_conflicts.
        if plan["conflicts"]:
            remote_roles = {}
            for e in remote_entries or []:
                try:
                    u = str(e.get("url", "")).rstrip("/")
                except Exception:
                    continue
                if u:
                    remote_roles[u] = [
                        r for r in (e.get("roles") or []) if r in ("read", "write")
                    ]
            self.relay_sync_conflicts = [
                {
                    "url": c["url"],
                    "reason": c.get("reason", ""),
                    "remote_ts": int(remote_ts or 0),
                    "remote_roles": remote_roles.get(c["url"]),
                }
                for c in plan["conflicts"]
            ]
            sig = f"{int(remote_ts or 0)}:" + ",".join(
                sorted(c["url"] for c in plan["conflicts"])
            )
            if sig != getattr(self, "_autosync_conflict_sig", None):
                self._autosync_conflict_sig = sig
                self.emit(
                    "relay-sync-conflicts",
                    gnostr.relay_autosync.conflict_summary(plan["conflicts"]),
                )
        elif getattr(self, "relay_sync_conflicts", None):
            # Conflicts cleared (a later reconcile converged): tell the UI to
            # drop the section. The toast handler ignores the empty summary.
            self.relay_sync_conflicts = []
            self._autosync_conflict_sig = None
            self.emit("relay-sync-conflicts", "")
        return plan

    def resolve_relay_conflict(self, url, choice):
        """RELAYCFG-R5 (spec §4): a manual override on one open reconcile
        conflict — the reconciler never guesses, so this runs ONLY from an
        explicit button press on the relay page.

        choice='mine'  — stamp the local entry newer than the remote event
                         (so the next reconcile keeps local truth) and
                         republish the local list (R2 clock: floor+1).
        choice='relay' — apply the remote wire roles (preserving the local
                         'dm' flag, same merge as the reconcile update path),
                         or apply the remote DELETION when the relay dropped
                         the url (remove + tombstone), then republish.

        Returns True when a conflict for url was open and resolved."""
        url = str(url or "").strip().rstrip("/")
        conflicts = getattr(self, "relay_sync_conflicts", None) or []
        rec = next((c for c in conflicts if c.get("url") == url), None)
        if rec is None:
            return False
        remote_ts = int(rec.get("remote_ts") or 0)
        stamps = self.__dict__.setdefault("_relay_ts", {})
        if choice == "mine":
            # Local wins from now on: an equal-or-newer stamp makes the next
            # reconcile take the `else: publish=True` branch (keep local).
            stamps[url] = max(int(stamps.get(url, 0) or 0), remote_ts)
        elif choice == "relay":
            remote_roles = rec.get("remote_roles")
            if remote_roles is not None:
                _store, entry = self._entry_store(url)
                if entry is not None:
                    keep = set(entry.get("roles") or []) & {"dm"}
                    entry["roles"] = gnostr.relay_entries.normalize_roles(
                        sorted(set(remote_roles) | keep)
                    )
                    entry["enabled"] = True
                    stamps[url] = remote_ts
            else:
                # The relay deleted it (conflict reason: removed on another
                # device): accept = remove locally + tombstone at remote_ts
                # so the next pull keeps it deleted (same as reconcile remove).
                entry = gnostr.relay_entries.entry_for(self.relay_entries or [], url)
                if entry is not None:
                    self.relay_entries.remove(entry)
                active = getattr(self, "active_relays", None) or {}
                if url in active:
                    try:
                        active[url].close()
                    except Exception:
                        pass
                    del active[url]
                self.__dict__.setdefault("_relay_tombstones", {})[url] = remote_ts
        else:
            return False
        rest = [c for c in conflicts if c.get("url") != url]
        self.relay_sync_conflicts = rest
        self._autosync_conflict_sig = (
            f"{rest[0].get('remote_ts', 0)}:" + ",".join(sorted(c["url"] for c in rest))
            if rest
            else None
        )
        self.save_config()
        self.emit("relay-list-updated")
        self._schedule_relay_list_publish()
        self.emit(
            "relay-sync-conflicts",
            gnostr.relay_autosync.conflict_summary(rest),
        )
        return True

    def relay_list_publish_pending(self):
        """RELAYCFG-R5 (spec §4): True while a kind-10002/10050 row is open in
        the device outbox — the list edit is queued, not on the wire yet
        (offline publish pending). Defensive getattr: ast-extracted fakes
        predating the outbox API keep working."""
        list_fn = getattr(self.db, "list_outbox", None)
        if list_fn is None:
            return False
        try:
            rows = list_fn(limit=200) or []
        except Exception:
            return False
        for row in rows:
            try:
                kind = json.loads(row.get("event") or "{}").get("kind")
            except Exception:
                continue
            if kind in (10002, 10050):
                return True
        return False

    def set_keys(self, pub, priv):
        self.my_pubkey = pub
        self.my_privkey = priv
        if pub is None:
            # Logout: the DM freshness poll must die with the session.
            self.stop_dm_poll()
        # ACCOUNT SCOPING (spec nipw-accounts-v1 §2): every local store binds
        # to the signing identity — kv buckets, outbox rows, group membership,
        # relay config — so nothing account A leaves behind can surface for
        # account B on the same install.
        try:
            if getattr(self, "db", None) is not None:
                self.db.bind_account(pub or "")
        except Exception:
            traceback.print_exc()
        gw = getattr(self, "_groups_gateway", None)
        if gw is not None:
            try:
                gw.bind_account(pub or "")
            except Exception:
                traceback.print_exc()
        try:
            self._apply_account_config(pub)
        except Exception:
            traceback.print_exc()
        # multi-account-switching-v1 §B/§D: sign-in registers/touches the
        # registry row, remembers the startup target, and arms the §D pull
        # (own kind-10002 replace-fetch on the first relay CONNECTED edge).
        # Runs AFTER _apply_account_config so save_config writes the NEW
        # account's bucket, never the previous account's relay set.
        try:
            if pub:
                self.add_account(pub)
                self.set_current_account(pub)
                self._relay_pull_pending = True
                # RELAY-AUTOSYNC: arm the periodic drift sync (login and
                # every account switch-in; the unbind below disarms it).
                self.start_relay_autosync()
            else:
                self._relay_pull_pending = False
                self.stop_relay_autosync()
        except Exception:
            traceback.print_exc()
        # P2 (#15): signing goes through a SignerBackend. A local key wraps
        # into LocalKeyBackend here so every publish path is backend-routed.
        # Imported lazily: signer imports gnostr.nostr_utils, and client.py is
        # itself imported by gnostr/__init__ — a top-level import would race
        # the package's partial initialization.
        from . import signer as _signer

        self.signer = _signer.LocalKeyBackend(priv) if priv is not None else None

    def set_signer(self, backend):
        """Install a SignerBackend (e.g. BunkerBackend). The backend owns all
        signing; my_pubkey mirrors its user pubkey and my_privkey stays None
        for remote signers (nothing in the UI path may assume a local key)."""
        self.signer = backend
        self.my_pubkey = backend.get_public_key()
        self.my_privkey = getattr(backend, "local_privkey", None)

    def _can_sign(self):
        return getattr(self, "signer", None) is not None or bool(self.my_privkey)

    def has_local_key(self):
        """LFCompose §2.2 local-key gate: True only when a local secret key
        is present (a Bunker session signs remotely and has none). Draft
        wraps are NIP-44 encrypted to self, so the compose entry point is
        hidden without this — the UI asks instead of naming key material
        (test_longform_ui.test_no_composer_anywhere keeps the token out of
        the UI layer)."""
        return bool(self.my_privkey)

    def set_relay_auth_key(self, url, privkey_hex):
        """GNOSTR-AUTH42 scope 2: authenticate <url> with a specific
        identity instead of the active account key (private relays often
        gate membership on a dedicated key). None clears the override.
        Session-scoped by design (config persistence + a UI picker are
        separate follow-ups); an already-AUTHed socket keeps its
        established session, the override applies from the next challenge
        or connection."""
        if privkey_hex and not gnostr.nostr_utils.is_valid_hex_key(privkey_hex):
            raise ValueError("relay auth key must be a 64-hex private key")
        keys = self.__dict__.setdefault("_relay_auth_keys", {})
        if privkey_hex:
            keys[url] = privkey_hex
        else:
            keys.pop(url, None)
        r = (
            self.active_relays.get(url)
            if isinstance(getattr(self, "active_relays", None), dict)
            else None
        )
        if r is not None:
            r._sign_auth = self._relay_auth_signer(url)

    def _relay_auth_signer(self, url):
        """AUTH signer for one relay: the per-relay override key when set,
        otherwise the client's _sign funnel (active account). Returns None
        exactly like the legacy getattr path when the client cannot sign."""
        keys = getattr(self, "_relay_auth_keys", None)
        key = keys.get(url) if isinstance(keys, dict) else None
        if not isinstance(key, str) or not key:
            return getattr(self, "_sign", None)

        def _signer(unsigned):
            event = dict(unsigned)
            if not event.get("pubkey"):
                event["pubkey"] = gnostr.nostr_utils.get_public_key(key)
            return gnostr.nostr_utils.sign_event(event, key)

        return _signer

    def _sign(self, event):
        """Single signing funnel: backend if installed, else legacy local key
        (kept for the mocked-GObject test fakes that set my_privkey directly).
        Fills a missing pubkey: compute_event_id requires it and not every
        builder sets it (blossom BUD-01 auth events arrive without one)."""
        if not event.get("pubkey"):
            pub = getattr(self, "my_pubkey", None)
            if pub:
                event = {**event, "pubkey": pub}
        backend = getattr(self, "signer", None)
        if backend is not None:
            return backend.sign_event(event)
        if not self.my_privkey:
            return None
        return gnostr.nostr_utils.sign_event(event, self.my_privkey)

    def _dispatch_signed(self, event, label, after=None):
        """Sign + publish an unsigned event through the active backend.

        Local backends sign inline (unchanged behaviour). A remote backend
        (BunkerBackend) needs a relay round-trip plus a user approval prompt,
        which can take seconds — so it runs on a worker thread and the UI
        path returns immediately; the real confirmation still arrives via the
        OK-ack publish-result signal. `after(signed)` runs post-publish side
        effects (DB writes + signals) on both paths."""
        backend = getattr(self, "signer", None)
        if backend is not None and not getattr(backend, "is_local", True):

            def _worker():
                signed = backend.sign_event(event)
                if signed:
                    sent = self.publish(signed)
                    self._track_publish(signed, label, sent_urls=sent)
                    if after:
                        GLib.idle_add(after, signed)

            threading.Thread(target=_worker, daemon=True).start()
            return True
        signed = self._sign(event)
        if signed:
            sent = self.publish(signed)
            self._track_publish(signed, label, sent_urls=sent)
            if after:
                after(signed)
            return True
        return False

    def connect_all(self):
        # Gate lives in add_relay_connection (A.2.2): inert onion relays are
        # never instantiated here either — no connect attempts, no retry
        # storms, and they never touch the aggregate status-changed.
        def _connect_loop():
            # Preference order (spec relays-and-settings-v1 §A): the entry
            # list order IS the user's preference, but the derived
            # relay_urls is a set — iterating it made first-connect order
            # arbitrary per run (PYTHONHASHSEED). Read the ordered entry
            # list directly (same __dict__ lookup as the relay_urls
            # property); fall back to the legacy set only when no entry
            # model exists (legacy fakes / pre-migration).
            # multi-account-switching-v1 §C: the effective set is account
            # entries ∪ global entries (global wins on url collisions), so
            # global relays connect for every account.
            _eff = getattr(self, "_effective_relay_entries", None)
            entries = _eff() if callable(_eff) else self.__dict__.get("relay_entries")
            if entries:
                urls = gnostr.relay_entries.enabled_urls(entries)
            else:
                urls = list(self.relay_urls)
            for url in urls:
                GLib.idle_add(self.add_relay_connection, url)
                time.sleep(0.2)

        threading.Thread(target=_connect_loop, daemon=True).start()

    def add_relay_connection(self, url):
        if url in self.active_relays:
            # If exists but disconnected, consider restarting?
            # Handled by check_connections
            return
        # tor-v1 skip gate (spec §A.2.2): an onion relay is inert unless the
        # proxy is enabled AND reachable. Inert relays stay in relay_urls
        # (persisted list untouched) but are never instantiated as NostrRelay.
        if onion_inert(url, proxy_get("proxy-enabled"), self.tor_state):
            return
        # Scheme policy (spec gnostr-tor-onion-support-v1 §3): ws:// (no TLS)
        # is only legal for .onion hosts reached through the SOCKS proxy.
        # A disallowed endpoint is a HARD FAIL with a visible error — the URL
        # is never rewritten and there is never a silent clearnet fallback.
        if not url_allowed(url, proxy_get("proxy-enabled")):
            self._log_relay(
                f"{url} refused: ws:// without TLS is only allowed for "
                ".onion relays with the SOCKS proxy enabled"
            )
            self._handle_status(url, ConnectionState.WARNING)
            return
        r = NostrRelay(
            url,
            # GNOSTR-VERIFY (t_74ae6ce2): relay events enter through the
            # verify-on-ingest gate, never straight into _handle_event.
            lambda ev, u=url: self._ingest_event(ev, relay_url=u),
            self._handle_status,
            on_ok=self._handle_ok,
            on_eose=self._handle_eose,
            # NIPW-UA 3.7 §4: refused live subs become the subscribe-failed
            # signal (the client dedupes notification and remembers filters).
            # getattr-guarded (house rule): ast-extracted FakeClients in the
            # tor-state / tor-ws-proxy suites predate the hook and pass None
            # -> the relay's no-op default keeps their assertions intact.
            on_sub_closed=getattr(self, "_handle_sub_closed", None),
            # longform-fanin-fix: every CLOSED (live or snapshot) feeds the
            # longform one-shot fan-in so a refusing relay counts as answered.
            on_closed_any=getattr(self, "_handle_longform_closed", None),
            # req-budget-v1 §6: sub_limit surfacing (a 'too many concurrent
            # REQs' NOTICE, a local budget drop, or a §4.3 parked event).
            # Throttled per relay per 10 min in _on_sub_limit. getattr guard
            # (house rule): ast-extracted FakeClients predate the hook.
            on_sub_limit=getattr(self, "_on_sub_limit", None),
            # NIP-42 (nipw2026-1210-nip42-auth-v1): hand the relay the
            # client's signing funnel so it can answer AUTH challenges.
            # GNOSTR-AUTH42 scope 2: per-relay AUTH identity — default is
            # the active account key; set_relay_auth_key() overrides it per
            # relay. getattr guard (house rule): ast-extracted FakeClients
            # predate both and must keep constructing relays unchanged
            # (None = the pre-AUTH skip path stands).
            sign_auth=(
                self._relay_auth_signer(url)
                if callable(getattr(self, "_relay_auth_signer", None))
                else getattr(self, "_sign", None)
            ),
            on_connect_error=(
                (lambda err, u=url: self._on_relay_connect_error(u, err))
                if host_is_onion(url)
                else None
            ),
        )
        r.start()
        self.active_relays[url] = r

    # --- tor-v1-status: probe schedule + transitions (spec §A.2.1/A.2.2) ---

    def probe_tor(self):
        """Run the SOCKS5 greeting probe on a worker thread; dispatch the
        resulting state via GLib.idle_add (house pattern). Overlapping
        triggers collapse into the in-flight probe (no thread stacking)."""
        if not proxy_get("proxy-enabled"):
            self._set_tor_state(TorState.DISABLED)
            return
        if self._tor_probe_inflight:
            return
        self._tor_probe_inflight = True
        host = proxy_get("proxy-host")
        port = proxy_get("proxy-port")

        def _worker():
            try:
                ok, reason = probe_socks5_detail(host, port)
            finally:
                self._tor_probe_inflight = False
            GLib.idle_add(
                self._set_tor_state,
                TorState.REACHABLE if ok else TorState.DOWN,
                reason,
            )

        threading.Thread(target=_worker, daemon=True).start()

    def on_proxy_setting_changed(self, _key=None):
        """Any proxy-* GSettings change re-probes immediately (A.2.1 item 2).
        proxy-enabled false→true re-probes first and connects onion relays
        only on REACHABLE; true→false demotes to DISABLED (relays inert)."""
        self.probe_tor()

    def _set_tor_state(self, state, reason="ok"):
        """Single mutation point for tor_state; runs on the main thread
        (probe dispatches here via GLib.idle_add)."""
        old = self.tor_state
        changed = state != old or reason != self._tor_probe_reason
        self.tor_state = state
        self._tor_probe_reason = reason
        if state == TorState.REACHABLE:
            self._tor_onion_failures = 0
            self._cancel_tor_retry()
            if old != TorState.REACHABLE:
                # A.2.2: connect exactly the previously-inert onion relays,
                # never a full connect_all().
                self._connect_inert_onion_relays()
                self._log_relay("tor: proxy reachable — onion relays enabled")
        elif state == TorState.DOWN:
            n = self._close_onion_relays()
            if old != TorState.DOWN:
                self._log_relay(f"tor: proxy down — {n} onion relay(s) skipped")
            self._start_tor_retry()
        else:  # DISABLED
            self._close_onion_relays()
            self._cancel_tor_retry()
        if changed:
            GLib.idle_add(self.emit, "tor-state-changed", state.value)
        return False  # usable directly from GLib.idle_add

    def _connect_inert_onion_relays(self):
        for url in list(self.relay_urls):
            if host_is_onion(url) and url not in self.active_relays:
                self.add_relay_connection(url)

    def _close_onion_relays(self):
        """Close live onion relays on a DOWN/DISABLED transition. Marked
        _idle_closed first so the intentional close stays quiet in the
        aggregate status (the sidebar must not sit red while clearnet relays
        are healthy and tor is merely down)."""
        n = 0
        for url in list(self.active_relays):
            if host_is_onion(url):
                r = self.active_relays.pop(url)
                r._idle_closed = True
                r.close()
                n += 1
        return n

    def _start_tor_retry(self):
        """While DOWN: one fixed 30 s retry timer (A.2.1 item 4)."""
        if self._tor_retry_source is not None:
            return

        def _tick():
            self._tor_retry_source = None
            if self.tor_state == TorState.DOWN:
                self.probe_tor()
            return GLib.SOURCE_REMOVE

        self._tor_retry_source = GLib.timeout_add_seconds(TOR_RETRY_INTERVAL, _tick)

    def _cancel_tor_retry(self):
        if self._tor_retry_source is not None:
            GLib.source_remove(self._tor_retry_source)
            self._tor_retry_source = None

    def _on_relay_connect_error(self, url, err):
        """A.2.1 item 5: while REACHABLE, 3 consecutive proxy-refused/
        unreachable connect failures on onion relays are proxy-died evidence
        and re-trigger the probe. Anything else is ordinary relay noise."""
        if self.tor_state != TorState.REACHABLE:
            return
        low = str(err).lower()
        if any(t in low for t in ("refused", "unreachable", "socks", "proxy")):
            self._tor_onion_failures += 1
            if self._tor_onion_failures >= TOR_ONION_FAILURE_REPROBE:
                self._tor_onion_failures = 0
                self.probe_tor()

    def check_connections(self):
        """Periodic sweep (main.py: every 300 s). Two jobs (issue #26):
        - reconnect disconnected relays through NostrRelay.restart(), which
          now applies randomized exponential backoff instead of hammering a
          relay that just dropped us (the ban spiral in the issue findings);
        - park relays with no traffic and no live subscription, so idle
          sockets do not count against per-IP connection caps."""
        for url, relay in self.active_relays.items():
            if relay.close_if_idle():
                self._log_relay(f"{url} parked: idle {int(IDLE_RELAY_TIMEOUT)}s")
            elif not relay.is_connected:
                relay.restart()

    def add_relay(self, url):
        # Legacy entry point (dialogs): now a thin alias for the entry API —
        # new relays append with default roles [read, write].
        self.add_relay_entry(url)

    def remove_relay(self, url):
        self.remove_relay_entry(url)

    def fetch_user_relays(self, replace=False):
        if not self.my_pubkey:
            return
        if not replace:
            # GNOSTR-RELAYCFG-R3: an automatic pull is a RECONCILE pull, not
            # an additive merge — route it through the collect window so the
            # tombstone / resurrection guard applies (spec §4 ingest rule).
            self.pull_relay_list()
            return
        # replace=True marks THIS fetch as an explicit user Import: the next
        # kind-10002 consumed by _merge_relays replaces the local set instead
        # of additively merging (flag consumed once, safe if never delivered).
        # R3 keeps this path for exactly one caller — the manual "Import from
        # profile" button, an explicit user override of local state.
        self._import_replace = True
        filter = {"kinds": [10002], "authors": [self.my_pubkey], "limit": 1}
        sub_id = f"relays_{self.my_pubkey[:8]}_{int(time.time())}"
        for r in self.active_relays.values():
            r.request_once(sub_id, filter)

    def request_once(self, sub_id, filters):
        # NIP-01: clamp at the client level too, so client-side maps keyed
        # by sub_id (backfill fan-in, dm-status probes) see the same id the
        # relay echoes back in EOSE/CLOSED. Idempotent — relay-side clamp
        # is a no-op on the already-legal id.
        sub_id = nip01_sub_id(sub_id)
        # Role routing (spec §A): one-shot REQs are reads — read-role relays.
        for r in self._read_relays().values():
            r.request_once(sub_id, filters)

    # --- zap receipts (spec zaps-payments-v1 §1.4/§2.3) --------------------

    def subscribe_zaps(self, pubkeys):
        """Live REQ for kind-9735 receipts whose recipient p-tag is one of
        `pubkeys` (followed profiles + self). Role routing comes free via
        subscribe() → _read_relays() (RELSET-2)."""
        authors = [p for p in dict.fromkeys(pubkeys or []) if p]
        if not authors:
            return
        # Engagement audit item 5: the limit applies ACROSS all followed
        # authors (up to 300), so 50 truncated the snapshot to the 50 newest
        # receipts for the whole follow graph — zaps on older-but-live posts
        # never arrived. 200 keeps startup verification cost bounded (every
        # receipt runs the LNURL verify worker) while covering realistic
        # follow-graph traffic.
        self.subscribe(
            "sub_zaps",
            {"kinds": [9735], "#p": authors[:300], "limit": 200},
        )

    def _enqueue_zap_receipt(self, ev):
        """Queue one 9735 for the single verification worker.

        Dedupe on the event id BEFORE any expensive work: relays re-send
        the whole receipt window on every (re)subscribe, and rejected
        receipts never enter seen_events, so without this the entire spam
        backlog is re-verified on every reconnect. Bounded FIFO so the
        dedupe set cannot grow without limit."""
        eid = ev.get("id") or ""
        if not eid or eid in self._zap_seen_set:
            return
        if len(self._zap_seen) == self._zap_seen.maxlen:
            self._zap_seen_set.discard(self._zap_seen[0])
        self._zap_seen.append(eid)
        self._zap_seen_set.add(eid)
        self._zap_queue.put(ev)
        if self._zap_worker is None:
            with self._zap_worker_lock:
                if self._zap_worker is None:
                    self._zap_worker = threading.Thread(
                        target=self._zap_worker_loop, daemon=True
                    )
                    self._zap_worker.start()

    def _zap_worker_loop(self):
        while True:
            ev = self._zap_queue.get()
            try:
                self._process_zap_receipt(ev)
            except Exception:
                pass  # one bad receipt must not kill the pipeline

    def _zap_metadata_lookup(self, recipient_pk):
        """Rule 1 helper: LNURL server nostrPubkey for `recipient_pk`.

        Cached kind-0 -> resolve_target -> lnurl.fetch_metadata (1h TTL
        cache + stale-if-error inside the ZAPS-A lnurl module).

        GNOSTR-ZAPLNURL (t_3dee0417) tri-state: returns the nostrPubkey on
        success; returns None only when the recipient is DEFINITIVELY not
        zapable (no profile, no LNURL target, or the endpoint answered and
        failed the §1.2 gate — caller treats that as a hard reject); and
        RAISES ZapHTTPError when the fetch failed transiently (timeout,
        refused, Tor flake). A transient failure is a network condition,
        not a fraud signal — the caller parks the receipt for re-check
        instead of dropping it.
        """
        from .zaps import lnurl as _lnurl

        now = time.monotonic()
        if self._zap_meta_negative.get(recipient_pk, 0) > now:
            return None
        if self._zap_meta_transient.get(recipient_pk, 0) > now:
            # Short negative: an outage must not cost a full HTTP timeout
            # per receipt on the worker thread; the parked-receipt waiter
            # bypasses this with a forced fetch.
            raise _lnurl.ZapHTTPError("LNURL metadata fetch in backoff")
        try:
            prof = self.db.get_profile(recipient_pk)
            if not prof:
                return None
            target = _lnurl.resolve_target(prof)
            if not target:
                return None
            return _lnurl.fetch_metadata(target)["nostrPubkey"]
        except _lnurl.ZapHTTPError:
            self._zap_meta_transient[recipient_pk] = (
                time.monotonic() + self.ZAP_META_TRANSIENT_NEG_S
            )
            raise
        except _lnurl.ZapError:
            # Definitive not-zapable. Negative cache (15 min): an endpoint
            # that answers-but-refuses costs the full 10s HTTP timeout per
            # receipt otherwise — a spam flood then stalls the worker for
            # minutes at a time.
            self._zap_meta_negative[recipient_pk] = time.monotonic() + 900
            return None
        except Exception as e:  # unexpected shape — treat as transient
            self._zap_meta_transient[recipient_pk] = (
                time.monotonic() + self.ZAP_META_TRANSIENT_NEG_S
            )
            raise _lnurl.ZapHTTPError(f"LNURL metadata lookup failed: {e}") from e

    ZAP_META_PARK_TTL_S = 300.0  # a parked receipt waits this long for kind-0
    ZAP_META_PARK_MAX = 256  # bounded: a spam flood cannot grow the park
    ZAP_META_TRANSIENT_NEG_S = 60.0  # short negative during an LNURL outage
    ZAP_META_RETRY_BACKOFF_S = 1.0  # first metadata retry delay (parked wait)
    ZAP_META_RETRY_BACKOFF_MAX_S = 8.0  # backoff ceiling

    def _process_zap_receipt(self, ev):
        """Off-main-thread §1.4 gate for one 9735 (see _handle_event)."""
        try:
            from .zaps import lnurl as _lnurl
            from .zaps.receipt import process_9735
            from .zaps.request import verify_event_sig

            recipient = None
            for t in ev.get("tags", []) if isinstance(ev, dict) else []:
                if len(t) >= 2 and t[0] == "p":
                    recipient = t[1]
                    break
            # GNOSTR-ZAPFETCH: an unknown recipient is not a permanent
            # reject — park the receipt, fetch the recipient's kind-0
            # off-thread, and re-verify when it lands (bounded TTL). Only
            # a full park falls through to the normal rejection below.
            if recipient and not self.db.get_profile(recipient):
                if self._park_zap_for_profile(ev, recipient):
                    return
            # GNOSTR-ZAPLNURL (t_3dee0417): resolve rule-1 metadata BEFORE
            # the gate so a transient LNURL fetch failure parks the receipt
            # for re-check instead of dropping it. The event sig is checked
            # first (cheap, local) so a forged flood never pays an HTTP
            # fetch per receipt; a genuine rule-1 signer mismatch still
            # rejects (the metadata key itself is the fraud signal there).
            lnurlp_pk = None
            if (
                recipient
                and isinstance(ev, dict)
                and ev.get("kind") == 9735
                and verify_event_sig(ev)
            ):
                try:
                    lnurlp_pk = self._zap_metadata_lookup(recipient)
                except _lnurl.ZapHTTPError:
                    if self._park_zap_for_metadata(ev, recipient):
                        return
                    lnurlp_pk = None  # park full: fall through to reject
            info, reason = process_9735(
                ev, self.db, metadata_lookup=lambda pk: lnurlp_pk
            )
            if info is not None:
                GLib.idle_add(self.emit, "zap-received", json.dumps(info))
                return
            # GNOSTR-ZAPFETCH (blade17 forensics 2026-12-18): a rule-1
            # signer mismatch WITH metadata present is the stale-provider-
            # key signature — primal rotated its LNURL nostrPubkey and the
            # 1 h metadata cache kept the old one (Amethyst rejects the same
            # receipt on the same host). Bust the cache, refetch once, and
            # re-verify before rejecting.
            if reason and reason.startswith("rule 1: signer"):
                try:
                    info = self._zap_rule1_retry(ev, recipient)
                except _lnurl.ZapHTTPError:
                    # GNOSTR-ZAPLNURL: the forced refetch hit the same
                    # transient outage — park and let the waiter retry.
                    if self._park_zap_for_metadata(ev, recipient):
                        return
                    info = None
                if info is not None:
                    GLib.idle_add(self.emit, "zap-received", json.dumps(info))
                    return
                reason += " (refetched nostrPubkey, still mismatched)"
            # Rate-limit: spam floods print the same reason hundreds
            # of times (one line per reason per minute). The recipient
            # pubkey makes the line attributable (GNOSTR-ZAPFETCH).
            prefix = (reason or "?").split(":")[0]
            now = time.monotonic()
            if now - self._zap_reject_logged.get(prefix, -60) >= 60:
                self._zap_reject_logged[prefix] = now
                print(f"🚫 zap receipt rejected [{(recipient or '?')[:8]}]: {reason}")
        except Exception as e:
            print(f"❌ zap receipt handling failed: {e}")

    def _park_zap_for_profile(self, ev, recipient_pk):
        """GNOSTR-ZAPFETCH: park one 9735 whose recipient kind-0 is missing
        and start (once per recipient) a waiter that fetches the profile and
        re-queues the receipt when it lands. Returns True when the receipt
        is parked (handled), False when the park is full and the caller must
        reject normally."""
        eid = ev.get("id") or ""
        with self._zap_meta_park_lock:
            if eid in self._zap_meta_park:
                return True
            if len(self._zap_meta_park) >= self.ZAP_META_PARK_MAX:
                return False
            self._zap_meta_park[eid] = (
                ev,
                recipient_pk,
                time.monotonic() + self.ZAP_META_PARK_TTL_S,
                "profile",
            )
            start = recipient_pk not in self._zap_meta_fetching
            if start:
                self._zap_meta_fetching.add(recipient_pk)
        if start:
            threading.Thread(
                target=self._zap_meta_fetch_waiter, args=(recipient_pk,), daemon=True
            ).start()
        return True

    def _park_zap_for_metadata(self, ev, recipient_pk):
        """GNOSTR-ZAPLNURL (t_3dee0417): park one 9735 whose recipient kind-0
        IS present but whose LNURL metadata fetch failed TRANSIENTLY (Tor
        flake, timeout, refused connection). Same bounded park as the
        kind-0 case; a per-recipient waiter retries the metadata fetch with
        backoff and re-queues the receipts when it resolves. Returns True
        when parked, False when the park is full (caller rejects)."""
        eid = ev.get("id") or ""
        with self._zap_meta_park_lock:
            if eid in self._zap_meta_park:
                return True
            if len(self._zap_meta_park) >= self.ZAP_META_PARK_MAX:
                return False
            self._zap_meta_park[eid] = (
                ev,
                recipient_pk,
                time.monotonic() + self.ZAP_META_PARK_TTL_S,
                "meta",
            )
            start = recipient_pk not in self._zap_meta_fetching
            if start:
                self._zap_meta_fetching.add(recipient_pk)
        if start:
            threading.Thread(
                target=self._zap_meta_metadata_waiter,
                args=(recipient_pk,),
                daemon=True,
            ).start()
        return True

    def _zap_meta_metadata_waiter(self, recipient_pk):
        """GNOSTR-ZAPLNURL (t_3dee0417): one thread per recipient with
        receipts parked on a TRANSIENT LNURL metadata failure.

        Retries the metadata fetch with exponential backoff (a Tor flake
        clears in seconds; a genuinely dead endpoint is caught by the
        bounded park TTL). When the fetch resolves — success OR a
        definitive gate failure — every parked receipt is re-queued for
        the normal path, which now has fresh metadata (or a definitive
        negative) and applies the real §1.4 rules: nothing is ever
        accepted unverified, only deferred. Expired parks get the
        attributable rejection log. The fetching flag is cleared under
        the park lock together with the exit decision (same race rule as
        _zap_meta_fetch_waiter)."""
        backoff = self.ZAP_META_RETRY_BACKOFF_S
        try:
            while True:
                time.sleep(backoff)
                backoff = min(backoff * 2, self.ZAP_META_RETRY_BACKOFF_MAX_S)
                resolved = False
                try:
                    from .zaps import lnurl as _lnurl

                    prof = self.db.get_profile(recipient_pk)
                    target = _lnurl.resolve_target(prof) if prof else None
                    if target:
                        _lnurl.fetch_metadata(target, force=True)
                    resolved = True
                except _lnurl.ZapHTTPError:
                    pass  # still down — retry with backoff
                except Exception:
                    resolved = True  # definitive gate failure: normal path rejects
                requeue = []
                expired_n = 0
                done = False
                with self._zap_meta_park_lock:
                    mine = {
                        eid: ent
                        for eid, ent in self._zap_meta_park.items()
                        if ent[1] == recipient_pk and ent[3] == "meta"
                    }
                    if not mine:
                        self._zap_meta_fetching.discard(recipient_pk)
                        return
                    now = time.monotonic()
                    expired = [eid for eid, ent in mine.items() if ent[2] <= now]
                    for eid in expired:
                        self._zap_meta_park.pop(eid, None)
                    if resolved:
                        self._zap_meta_transient.pop(recipient_pk, None)
                        # ZAP-PARK-POP: a resolved waiter must POP its entries
                        # (mirror _zap_meta_fetch_waiter). Re-queueing without
                        # popping left the eid parked: a later transient
                        # failure hit the `eid in park` early-return in
                        # _park_zap_for_metadata and stranded the receipt
                        # until TTL with no active waiter.
                        for eid in mine:
                            self._zap_meta_park.pop(eid, None)
                        requeue = [ent[0] for ent in mine.values()]
                        done = True
                    elif not (set(mine) - set(expired)):
                        expired_n = len(expired)
                        done = True
                    if done:
                        self._zap_meta_fetching.discard(recipient_pk)
                if done:
                    if expired_n:
                        print(
                            f"🚫 zap receipt rejected [{recipient_pk[:8]}]: "
                            "rule 1: recipient LNURL metadata unavailable "
                            "(transient fetch failed, retried until TTL)"
                        )
                    for ev in requeue:
                        self._zap_queue.put(ev)
                    return
        except Exception:
            with self._zap_meta_park_lock:
                self._zap_meta_fetching.discard(recipient_pk)

    def _zap_meta_fetch_waiter(self, recipient_pk):
        """One thread per recipient with parked receipts (GNOSTR-ZAPFETCH).

        Fetches the kind-0 once (bounded), then polls: when the profile
        lands, every parked receipt is re-queued for normal verification;
        when a park entry's deadline passes it is dropped with the usual
        attributable rejection log. The fetching flag is cleared under the
        park lock together with the exit decision, so a concurrent park can
        never orphan an entry without a waiter."""
        try:
            self.fetch_profile_now(recipient_pk, timeout=5.0)
            while True:
                time.sleep(0.5)
                requeue = []
                expired_n = 0
                done = False
                with self._zap_meta_park_lock:
                    mine = {
                        eid: ent
                        for eid, ent in self._zap_meta_park.items()
                        if ent[1] == recipient_pk
                    }
                    if not mine:
                        self._zap_meta_fetching.discard(recipient_pk)
                        return
                    now = time.monotonic()
                    landed = self.db.get_profile(recipient_pk) is not None
                    expired = [eid for eid, ent in mine.items() if ent[2] <= now]
                    for eid in expired:
                        self._zap_meta_park.pop(eid, None)
                    if landed:
                        for eid in mine:
                            self._zap_meta_park.pop(eid, None)
                        requeue = [ent[0] for ent in mine.values()]
                        done = True
                    elif not (set(mine) - set(expired)):
                        expired_n = len(expired)
                        done = True
                    if done:
                        self._zap_meta_fetching.discard(recipient_pk)
                if done:
                    if expired_n:
                        print(
                            f"🚫 zap receipt rejected [{recipient_pk[:8]}]: "
                            "rule 1: recipient LNURL metadata unavailable "
                            "(kind-0 fetch found none)"
                        )
                    for ev in requeue:
                        self._zap_queue.put(ev)
                    return
        except Exception:
            with self._zap_meta_park_lock:
                self._zap_meta_fetching.discard(recipient_pk)

    def _zap_rule1_retry(self, ev, recipient_pk):
        """GNOSTR-ZAPFETCH: force-refetch the recipient's LNURL metadata
        (busting the 1 h cache) and re-verify once. Returns the verified
        info or None. The provider may have rotated its nostrPubkey since
        the cached fetch — a stale key must not reject a valid receipt
        forever. GNOSTR-ZAPLNURL (t_3dee0417): a TRANSIENT refetch failure
        re-raises ZapHTTPError (the caller parks for retry) — only a
        completed refetch that still mismatches is a definitive None."""
        try:
            from .zaps import lnurl as _lnurl
            from .zaps.receipt import process_9735

            prof = self.db.get_profile(recipient_pk) if recipient_pk else None
            if not prof:
                return None
            target = _lnurl.resolve_target(prof)
            if not target:
                return None
            fresh = _lnurl.fetch_metadata(target, force=True)["nostrPubkey"]
        except _lnurl.ZapHTTPError:
            raise  # transient — caller parks and retries the refetch
        except Exception:
            return None
        try:
            info, _reason = process_9735(ev, self.db, metadata_lookup=lambda pk: fresh)
            if info is not None:
                print(
                    f"♻️ zap receipt accepted after nostrPubkey refetch "
                    f"[{(recipient_pk or '?')[:8]}]"
                )
            return info
        except Exception:
            return None

    # --- infinite-scroll phase 2: history backfill ---
    BACKFILL_MIN_INTERVAL = 2.0  # s between backfill REQs (relay courtesy)
    BACKFILL_TIMEOUT = 10.0  # s before a stalled batch settles anyway

    def request_backfill(self, sub_id, filters):
        """One-shot REQ for feed HISTORY older than the window tail.

        Courtesy rules (infinite-scroll phase 2): at most ONE backfill in
        flight per sub_id, and never two within BACKFILL_MIN_INTERVAL —
        a user flicking the scroll to the bottom must not turn into a REQ
        storm (issue #26 ban spiral). Returns False when throttled or
        nothing was sent; True when at least one relay got the REQ.
        'backfill-done' fires once every connected relay EOSEs (or the
        sweep times the batch out).
        """
        if sub_id in self._backfill_pending:
            return False
        now = time.time()
        for entry in self._backfill_pending.values():
            if now - entry["sent"] < self.BACKFILL_MIN_INTERVAL:
                return False
        # Drop stale batches (relays that died mid-flight never EOSE).
        for stale in [
            s
            for s, e in self._backfill_pending.items()
            if now - e["sent"] > self.BACKFILL_TIMEOUT
        ]:
            self._settle_backfill(stale)
        relay_count = len(self.active_relays)
        if relay_count == 0:
            return False
        self._backfill_pending[sub_id] = {
            "seen": set(),
            "relay_count": relay_count,
            "sent": now,
        }
        self.request_once(sub_id, filters)
        return True

    def _settle_backfill(self, sub_id):
        """Resolve one backfill batch exactly once (EOSE fan-in or timeout)."""
        if self._backfill_pending.pop(sub_id, None) is not None:
            GLib.idle_add(self.emit, "backfill-done", sub_id)

    ENGAGEMENT_BACKFILL_IDS = 64  # feed ids per engagement REQ
    ENGAGEMENT_BACKFILL_LIMIT = 500  # events per engagement REQ
    # UX-STABILITY: the full engagement set the feed cards show — replies
    # (kind 1 referencing the post), reposts (6), likes/emoji reactions (7)
    # and zap receipts (9735). The feed REQ is kinds:[1] from followed
    # authors only, so replies from unfollowed users, reactions and zaps
    # were never fetched for the window and the cards showed stale zeros.
    ENGAGEMENT_KINDS = [1, 6, 7, 9735]

    def seed_engagement_base(self, event_ids, tallies=None):
        """Seed session metrics from stored events so feed-card counts are
        durable across restarts (DB-SEEDED-METRICS, audit t_f330cafe Q3).

        Called at PostWidget creation with the tallies it already read (one
        DB pass per card). Live metrics-updated totals then ride on top of
        the seeded base instead of clobbering it with session-only counts.
        Returns the tallies map (also used to seed the widget labels).
        """
        if tallies is None:
            try:
                tallies = self.db.engagement_tallies_for_events(list(event_ids))
            except Exception:
                return {}
        merge_engagement_base(self.metrics, tallies)
        return tallies

    def request_engagement_backfill(self, event_ids):
        """Backfill stored engagement (ENGAGEMENT_KINDS: replies, reposts,
        reactions, zaps) for the current feed window
        (DB-SEEDED-METRICS, audit t_f330cafe Q3).

        The feed REQ is kinds:[1] only, so historical likes/reposts exist on
        relays but were never fetched — the DB tally can only be as good as
        what was stored. Arrivals land via the normal path (saved to DB +
        metrics-updated), so live cards tick up and later widget seeds see
        them. Shares the backfill courtesy rules (issue #26): throttled, at
        most one in flight, EOSE settles it silently for the feed view.
        """
        ids = [i for i in event_ids if i][: self.ENGAGEMENT_BACKFILL_IDS]
        if not ids:
            return False
        sub_id = f"eng_{int(time.time() * 1000)}"
        return self.request_backfill(
            sub_id,
            {
                "kinds": self.ENGAGEMENT_KINDS,
                "#e": ids,
                "limit": self.ENGAGEMENT_BACKFILL_LIMIT,
            },
        )

    def request_engagement_fetch(self, event_ids):
        """Targeted good-faith engagement fetch for a small batch of ids
        (UX-STABILITY: the live-flush metrics gate).

        Same REQ shape as request_engagement_backfill, but returns the
        sub_id so the caller can match the settle against 'backfill-done'
        (all relays EOSE'd = every count the relays have is now in the DB).
        Returns None when nothing was sent (empty batch, throttled, or no
        relays) — the caller treats that as "effort attempted, don't wait".
        """
        ids = [i for i in event_ids if i][: self.ENGAGEMENT_BACKFILL_IDS]
        if not ids:
            return None
        sub_id = f"englive_{int(time.time() * 1000)}"
        if not self.request_backfill(
            sub_id,
            {
                "kinds": self.ENGAGEMENT_KINDS,
                "#e": ids,
                "limit": self.ENGAGEMENT_BACKFILL_LIMIT,
            },
        ):
            return None
        return sub_id

    def subscribe(self, sub_id, filters, snapshot=False, cls=0):
        # NIP-01: clamp at the client level (see request_once) so every
        # relay receives — and later CLOSEs — the identical legal id.
        sub_id = nip01_sub_id(sub_id)
        # Role routing (spec §A): feed/REQ subscriptions go to read-role
        # relays only. Fallback to every connected relay when the entry
        # model is absent (legacy fakes) or no relay carries `read` — a
        # client that reads from nothing would show an empty feed.
        for url, r in self._read_relays().items():
            r.subscribe(
                sub_id,
                filters,
                **_subscribe_kwargs(r, {"snapshot": snapshot, "cls": cls}),
            )

    def _routed_relays(self, role):
        """Connected relays carrying `role`. When the entry model is absent
        (legacy fakes / pre-migration state) every connected relay qualifies;
        with entries present the routing is strict (acceptance criterion 2:
        a write-only relay receives no REQs, a read-only relay no EVENTs)."""
        active = self.active_relays
        # §C: role routing sees the merged account ∪ global entry set
        # (getattr guard: harness fakes ast-bind single methods and may
        # lack the merge helper — fall back to the raw account list).
        _eff = getattr(self, "_effective_relay_entries", None)
        entries = _eff() if callable(_eff) else getattr(self, "relay_entries", None)
        if not entries:
            out = dict(active)
        else:
            urls = set(gnostr.relay_entries.urls_for_role(entries, role))
            out = {u: r for u, r in active.items() if u in urls}
        if role == "read":
            # NIPW-P3-FIX-3 (Bug B): drop relays proven NIP-42 this session
            # (they CLOSED a REQ with auth-required) AND the known
            # auth-required set (pre-skipped so the FIRST communities visit
            # no longer logs an auth failure either). Publish (write role)
            # still targets them — blossom joins must reach blossom relays;
            # only the read fan-out skips them.
            # NIPW1126-P1 (spec nipw1126-p1-final-v1 §read_gate): the decision
            # moves to sentinel.read_allowed(cap, action), whose seed IS
            # KNOWN_AUTH_REQUIRED_READ (relay_entries stays the single source
            # of truth for the seed) plus live CLOSED 'auth-required:'
            # observations and NIP-11 limits.auth_required. cached_capability
            # is cache-only — routing never blocks on a doc fetch.
            sentinel = getattr(gnostr, "relay_sentinel", None)
            quiet = getattr(gnostr, "relay_quiet", None)
            keep = {}
            for u, r in out.items():
                if getattr(r, "_authenticated", False):
                    # NIP-42 (nipw2026-1210-nip42-auth-v1): AUTH was OK'd on
                    # THIS connection — the gate is proven passable, so the
                    # relay reads again (the skip below only stands while
                    # unauthenticated).
                    keep[u] = r
                    continue
                if quiet is not None and quiet.read_suspended(u):
                    # relay-roles-v2 §5 row 3: a failed NIP-42 auth round
                    # skips reads for the session (badge carries the reason)
                    # instead of re-failing every REQ.
                    continue
                if getattr(r, "_auth_required", False):
                    continue
                if sentinel is not None:
                    ok, _reason = sentinel.read_allowed(
                        sentinel.cached_capability(u), "read:*"
                    )
                    if not ok:
                        continue
                elif u in gnostr.relay_entries.KNOWN_AUTH_REQUIRED_READ:
                    continue  # pre-P1 fake gnostr without the sentinel
                keep[u] = r
            out = keep
        return out

    def _read_relays(self):
        return self._routed_relays("read")

    def _write_relays(self):
        return self._routed_relays("write")

    def publish(self, event):
        # Role routing (spec §A + relay-roles-v2 §2.4): the sync family
        # (3/10002/10050/10000/30078) fans out to the sync set when one exists,
        # otherwise the write set; all other kinds use the write set. The
        # fallback is decided on the role CONFIG, not connectivity — a
        # configured-but-offline sync relay keeps private list data off the
        # public write relays (the whole point of the role), and the retry
        # machinery reconnects it on demand.
        # NIPW1126-P1 (spec §write_gate): write_allowed gates each target on
        # its CACHED capability first, in the frozen gate order 1-6 — payment
        # posture, restricted_writes, observed write auth, then the tag/message
        # size backstops (a list-guard-sharded plan passes 4 by construction).
        # A relay the sentinel will not take this event from never sees it.
        targets = self._write_relays()
        _eff = getattr(self, "_effective_relay_entries", None)
        entries = _eff() if callable(_eff) else getattr(self, "relay_entries", None)
        if entries and event.get("kind") in gnostr.relay_entries.SYNC_FAMILY_KINDS:
            sync_urls = gnostr.relay_entries.urls_for_role(entries, "sync")
            if sync_urls:
                wanted = set(sync_urls)
                targets = {u: r for u, r in self.active_relays.items() if u in wanted}
        # NIPW-UA 3.7 §2: remember the denominator per event so _track_publish
        # can compute the "n of m" publish state without re-deriving targets.
        totals = getattr(self, "_publish_totals", None)
        # isinstance check, not just a None guard: harness fakes answer
        # getattr with a catch-all lambda (test_nipw1126_p1_client_seams
        # _FakeClient.__getattr__), and the recording is client-internal —
        # a fake that does not carry the dict simply does not record.
        if isinstance(totals, dict) and event.get("id"):
            totals[event["id"]] = len(targets)
        sentinel = getattr(gnostr, "relay_sentinel", None)
        quiet = getattr(gnostr, "relay_quiet", None)
        sent_urls = set()
        skipped = []
        for url, r in targets.items():
            if quiet is not None:
                # relay-roles-v2 §5: a relay that repeatedly blocked us (or
                # demands PoW) stays out of the default write fan-out until
                # the user re-enables it; a kind it refused as unsupported is
                # excluded from that relay for the session.
                if quiet.write_suspended(url):
                    skipped.append("blocked")
                    continue
                if quiet.kind_excluded(url, event.get("kind")):
                    skipped.append("kind-not-allowed")
                    continue
            if sentinel is not None:
                ok, reason = sentinel.write_allowed(
                    sentinel.cached_capability(url), event
                )
                if not ok:
                    skipped.append(reason)
                    continue
            # t_9776bfb7: filter disconnected relays BEFORE r.publish().
            # Relay.publish() printed 'publish skipped: relay not
            # connected' once per relay — rate-limited per relay, but
            # FLX1 2026-12-12 still logged ~20 of those lines across 19
            # relays within seconds. The aggregated 'skipped' line below
            # is now the single notice for the whole fan-out. getattr
            # default True keeps harness fakes (no attribute) publishing
            # exactly as before.
            if not getattr(r, "is_connected", True):
                skipped.append("relay-not-connected")
                continue
            if r.publish(event):
                sent_urls.add(url)
        # Surface how many relays actually received the EVENT — the like flow
        # must be observable, not silently swallowed.
        self._log_relay(
            f"[w] EVENT {event['id'][:8]} sent to "
            f"{len(sent_urls)}/{len(targets)} relay(s)"
        )
        if skipped:
            self._log_relay(
                "[w] EVENT gate skipped "
                f"{len(skipped)} write relay(s): {', '.join(sorted(set(skipped)))}"
            )
        return sent_urls

    def _build_and_publish(self, kind, content, tags, label="Event"):
        """Shared build → sign → publish for any event kind. Returns True on
        success. All social-action publishes route through here (DRY)."""
        if not self.my_pubkey or not self._can_sign():
            print("❌ No signer backend loaded")
            return False
        event = gnostr.nostr_utils.build_event(self.my_pubkey, kind, content, tags)
        return self._dispatch_signed(event, label)

    def _track_publish(self, event, label, sent_urls=None, candidates=None):
        """Register a just-published event for OK-ack resolution and DM-3
        resilient retry. The entry carries a 30s expiry; handle_ok resolves
        it, the timeout sweep retries untried candidates then emits a
        'not confirmed' result for dead relays. `sent_urls` = relays the
        EVENT already went out on; `candidates` = relays eligible for retry
        (defaults to the configured set at retry time)."""
        tried = set()
        if sent_urls:
            try:
                tried = set(sent_urls)
            except TypeError:  # fake relays in tests may return True/None
                tried = set()
        self.pending_publishes[event["id"]] = {
            "label": label,
            "expires": time.time() + 30,
            "event": event,
            "tried": tried,
            "answered": set(),
            "rejections": [],
            "candidates": set(candidates) if candidates else None,
        }
        # NIPW-UA 3.7 §2: what the failure card's state row will show —
        # relays the EVENT actually went out on vs the write-relay fan-out.
        stats = getattr(self, "publish_stats", None)
        if stats is not None:
            totals = getattr(self, "_publish_totals", {})
            stats[event["id"]] = {
                "label": label,
                "sent": len(tried),
                "total": max(totals.pop(event["id"], 0), len(tried)),
            }

    def _retry_publish(self, event_id, pending):
        """DM-3: send the tracked event on candidate relays not yet tried
        (connecting fallback relays on demand). True if a retry went out."""
        event = pending.get("event")
        if event is None:
            return False
        candidates = pending.get("candidates")
        if not candidates:
            # Role routing (spec §A + relay-roles-v2 §2.4): the default retry
            # set follows the same role as the original publish — the sync
            # family retries on the sync set when one is configured (a private
            # list must not leak to public write relays on retry), otherwise the
            # write set. A read-only relay must never receive an EVENT
            # (acceptance criterion 2). Legacy state retries every relay.
            entries = getattr(self, "relay_entries", None)
            if entries:
                kind = event.get("kind")
                role = (
                    "sync"
                    if kind in gnostr.relay_entries.SYNC_FAMILY_KINDS
                    and gnostr.relay_entries.urls_for_role(entries, "sync")
                    else "write"
                )
                candidates = gnostr.relay_entries.urls_for_role(entries, role)
            else:
                candidates = list(self.relay_urls)
        candidates = set(candidates)
        tried = pending.setdefault("tried", set())
        untried = [u for u in candidates if u not in tried]
        # relay-roles-v2 §5: a retry must not re-target a relay the quiet
        # layer already excluded (repeated block, PoW demand, or this kind
        # was refused as unsupported on that relay this session).
        quiet = getattr(gnostr, "relay_quiet", None)
        if quiet is not None:
            untried = [
                u
                for u in untried
                if not quiet.write_suspended(u)
                and not quiet.kind_excluded(u, event.get("kind"))
            ]
        if not untried:
            return False
        sent = [u for u in untried if self._send_to_relay(event, u)]
        tried.update(sent)
        if sent:
            self._log_relay(
                f"{pending['label']} {event_id[:8]} retry -> " + ", ".join(sent)
            )
        return bool(sent)

    def _send_to_relay(self, event, url):
        """Send an EVENT to one relay; a relay that isn't up yet (fallback
        still connecting) gets the event queued for its socket-open flush."""
        relay = self.active_relays.get(url)
        if relay is None:
            try:
                self.add_relay_connection(url)
            except Exception:
                return False
            relay = self.active_relays.get(url)
            if relay is None:
                return False
        if relay.publish(event):
            return True
        try:
            # Bounded: a permanently-down fallback relay must not accumulate
            # retries forever (oldest queued event is dropped past the cap).
            if len(relay.publish_queue) >= 20:
                relay.publish_queue.pop(0)
            relay.publish_queue.append(event)
            return True
        except AttributeError:
            return False

    def _fail_publish(self, event_id, pending):
        """Settle a publish as failed: one aggregated publish-result so the
        UI shows a single clear toast naming the rejecting relay."""
        self.pending_publishes.pop(event_id, None)
        rejections = pending.get("rejections") or []
        if rejections:
            last_url, last_msg = rejections[-1]
            detail = last_msg or "rejected"
            message = (
                detail
                if len(rejections) == 1
                else f"{detail} (all {len(rejections)} relays rejected)"
            )
            relay_url = last_url
        else:
            message, relay_url = "no relay acknowledged", ""
        # NIPW-UA 3.7 §3: the signed event survives this session — queued to
        # the device outbox ("Saved to your device" + card Retry now). A
        # duplicate rejection means the post IS on a server: clear the queue
        # row instead of queueing it (spec §3 anti-duplicate rule).
        self._queue_failed_publish(event_id, pending, message)
        # relay-roles-v2 §5 toast suppression: rate-limited refusals surface
        # at most one toast per relay per 10 min (the outbox queue above is
        # untouched — the post still survives silently). Everything else,
        # including duplicate's calm one-shot 'Already posted' card, passes.
        quiet = getattr(gnostr, "relay_quiet", None)
        if quiet is not None and not quiet.should_surface_publish_failure(
            relay_url, message
        ):
            return
        GLib.idle_add(
            self.emit,
            "publish-result",
            event_id,
            False,
            message,
            relay_url,
            pending["label"],
        )

    def _log_relay(self, line):
        """Append a relay-activity line to the bounded log and emit the
        relay-log-updated signal so the UI can show it live."""
        ts = time.strftime("%H:%M:%S")
        full = f"[{ts}] {line}"
        self.relay_log.append(full)
        GLib.idle_add(self.emit, "relay-log-updated", full)

    # --- NIPW-UA 3.7 device outbox + subscription retry (spec §3/§4) -------

    # Auto-round caps (spec §3 rule 4): policy rejections (rate-limit, payment,
    # auth, block, not-allowed) NEVER auto-refire — same ban-spiral rule issue
    # #26 adopted for REQs. Timeout/generic rejections re-fire on the 15s
    # publish sweep until the giveup cap, which mirrors NostrRelay's
    # _MAX_REOPEN_ATTEMPTS so publish and subscribe retry agree.
    AUTO_RETRY_MAX_ATTEMPTS = 3
    RETRY_GIVEUP_ATTEMPTS = 5
    AUTO_RETRY_POLICY_BUCKETS = (
        "rate_limit",
        "payment",
        "auth",
        "blocked",
        "not_allowed",
        "duplicate",
    )

    # relay-config-ordering-truth-v1 §4 (R1): replaceable kinds whose
    # 'replaced' rejection means the queued bytes are permanently dead (a
    # strictly newer event for this author+kind is already on the wire).
    # 'replaced' is deliberately NOT in AUTO_RETRY_POLICY_BUCKETS: the dead-
    # bytes policy is drop-the-row + one drift reconcile (see _handle_ok),
    # not park-until-manual-retry.
    REPLACED_RECONCILE_KINDS = (10002, 10050)

    def _queue_failed_publish(self, event_id, pending, message):
        """Persist a rejected signed event to the device outbox (spec §3).
        Idempotent via the DB primary key; a duplicate rejection clears the
        row instead (the post is already on a server)."""
        save = getattr(self.db, "save_outbox", None)
        if not callable(save) or not isinstance(pending, dict):
            return False
        event = pending.get("event")
        if not isinstance(event, dict) or not event.get("id"):
            return False
        try:
            bucket = gnostr.failure_copy.classify_rejection(str(message or ""))
        except Exception:
            bucket = "generic"
        if bucket == "duplicate":
            self._unqueue_accepted_publish(event_id)
            return False
        if bucket == "replaced" and event.get("kind") in self.REPLACED_RECONCILE_KINDS:
            # relay-config-ordering-truth-v1 §4 (R1): dead bytes never enter
            # the outbox — flush_device_queue would re-fire them (replaced is
            # not a parked policy bucket). Clear any row an earlier failure
            # shape left behind so the dead bytes cannot resurrect.
            self._unqueue_accepted_publish(event_id)
            return False
        try:
            if save(event, pending.get("label") or "Post", str(message or "")):
                GLib.idle_add(
                    self.emit, "device-queue-updated", self.device_queue_count()
                )
                return True
        except Exception as e:
            print(f"❌ device outbox save failed: {e}")
        return False

    def _unqueue_accepted_publish(self, event_id):
        """Delete a device-queue row once a relay has proven it accepted the
        event (spec §3: card count must match what actually happened)."""
        delete = getattr(self.db, "delete_outbox", None)
        if not callable(delete) or not event_id:
            return
        try:
            delete(event_id)
            stats = getattr(self, "publish_stats", None)
            if isinstance(stats, dict):
                stats.pop(event_id, None)
            GLib.idle_add(self.emit, "device-queue-updated", self.device_queue_count())
        except Exception as e:
            print(f"❌ device outbox delete failed: {e}")

    def device_queue_count(self):
        """How many signed events wait on this device. Defensive getattr so
        ast-extracted fakes predating the outbox API return 0, not raise."""
        fn = getattr(self.db, "outbox_count", None)
        if not callable(fn):
            return 0
        try:
            count = fn()
        except Exception:
            return 0
        return count if isinstance(count, int) else 0

    def flush_device_queue(self, manual=False):
        """Re-publish queued events (spec §3).

        Auto mode (the 15s publish sweep): only rows rejected as unreachable
        (timeout/generic) and under the attempt cap re-fire; policy buckets
        stay parked until the user acts. Manual mode (card "Retry now"): the
        user asked for this round, so attempts reset and every parked row
        counts. Returns the number of events re-fired."""
        list_fn = getattr(self.db, "list_outbox", None)
        if not callable(list_fn):
            return 0
        try:
            rows = list_fn() or []
        except Exception:
            return 0
        if manual:
            reset = getattr(self.db, "reset_outbox_attempts", None)
            if callable(reset):
                reset()
        delete = getattr(self.db, "delete_outbox", None)
        bump = getattr(self.db, "bump_outbox_attempt", None)
        resent = 0
        for row in rows:
            try:
                event_id = row["id"]
                attempts = int(row.get("attempts") or 0)
                event = json.loads(row["event"])
            except (KeyError, TypeError, ValueError):
                continue
            if not isinstance(event, dict) or not event.get("id"):
                continue
            last_error = str(row.get("last_error") or "")
            try:
                bucket = gnostr.failure_copy.classify_rejection(last_error)
            except Exception:
                bucket = "generic"
            if bucket == "duplicate":
                if callable(delete):
                    delete(event_id)
                continue
            if bucket in self.AUTO_RETRY_POLICY_BUCKETS and not manual:
                continue  # auto never re-fires a policy rejection (spec §3
                # rule 4); manual "Retry now" is user-requested so it counts
            if attempts >= self.RETRY_GIVEUP_ATTEMPTS:
                if not manual:
                    continue  # parked: card says Retry now, auto stays out
            elif not manual and attempts >= self.AUTO_RETRY_MAX_ATTEMPTS:
                continue
            try:
                sent = self.publish(event)
            except Exception:
                sent = set()
            if not sent:
                continue  # EVENT went nowhere — don't burn an attempt on it
            if callable(bump):
                try:
                    attempts = int(bump(event_id, last_error))
                except Exception:
                    attempts = 0
            # A capped row is PARKED, never discarded: the signed event must
            # survive until an ack or a manual retry (manual resets attempts
            # and re-opens the round; deleting here would lose the post).
            self._track_publish(event, row.get("label") or "Post", sent_urls=set(sent))
            resent += 1
        if resent:
            GLib.idle_add(self.emit, "device-queue-updated", self.device_queue_count())
        return resent

    def _handle_sub_closed(self, url, sub_id, reason, filters=None):
        """NostrRelay reports a refused live sub it could not re-open (spec
        §4). Notify once per (sub, relay) per session — a relay flapping over
        and over must not re-toast — and remember the filters so the card's
        Retry now can re-REQ."""
        if not sub_id:
            return
        reason_s = str(reason or "")
        # relay-roles-v2 §5 row 3: a failed NIP-42 auth round must not become
        # a per-sub toast storm — the quiet layer surfaces exactly ONE toast
        # per relay per session (the Sign-in badge + read-skip carry the
        # rest; a later successful AUTH re-opens reads via _routed_relays).
        quiet = getattr(gnostr, "relay_quiet", None)
        if (
            quiet is not None
            and "auth" in reason_s.lower()
            and not quiet.record_read_auth_failure(url, reason_s)
        ):
            return
        key = (sub_id, url)
        seen = getattr(self, "_subscribe_failed_seen", None)
        if seen is not None and key in seen:
            return
        if seen is not None:
            seen.add(key)
        failed = getattr(self, "_failed_subs", None)
        if failed is not None and filters:
            failed[key] = filters
        GLib.idle_add(self.emit, "subscribe-failed", str(sub_id), str(url), reason_s)

    def _on_sub_limit(self, url):
        """req-budget-v1 §6.2: surface a sub_limit event (a 'too many concurrent
        REQs' NOTICE, a local budget drop, or a §4.3 parked event) through the
        existing subscribe-failed layer, throttled to ONE event per relay per
        SUB_LIMIT_TOAST_WINDOW_S — the same 10-minute window QUIET5 introduced.
        The UI shows a single honest toast for reason 'sub_limit' instead of the
        generic 'Couldn't reach your sync servers' card."""
        quiet = getattr(gnostr, "relay_quiet", None)
        if quiet is not None and not quiet.should_surface_sub_limit(url):
            return
        GLib.idle_add(self.emit, "subscribe-failed", "", str(url), "sub_limit")

    def sweep_sub_budgets(self):
        """req-budget-v1 §3.1/§4.3: expire TTL'd queued subs and timed-out
        parked subs (drop + surface via §6) and admit any that now fit. Driven
        from a short periodic timer so a parked mandatory sub's bounded wait and
        a queued search's TTL are honoured even with no other relay activity.
        Cheap: relays with nothing pending return immediately."""
        for relay in list(getattr(self, "active_relays", {}).values()):
            try:
                budget_sweep(relay)
            except Exception:
                pass

    def retry_failed_subscriptions(self):
        """Card Retry now for subscriptions (spec §4): re-REQ the remembered
        refused filters and clear their seen-notify so a recurring refusal can
        notify again. Returns how many subs were re-REQ'd."""
        n = 0
        for (sub_id, url), filters in list(
            (getattr(self, "_failed_subs", None) or {}).items()
        ):
            if not filters:
                continue
            try:
                self.subscribe(sub_id, filters)
            except Exception:
                continue
            self._failed_subs.pop((sub_id, url), None)
            seen = getattr(self, "_subscribe_failed_seen", None)
            if seen is not None:
                seen.discard((sub_id, url))
            n += 1
        return n

    def _handle_ok(self, event_id, accepted, message, relay_url):
        """NIP-01 OK ack: [\"OK\", event_id, accepted, message]. Resolves the
        pending publish for this event_id (if tracked) and emits publish-result.

        DM-3 resilient publish: the first OK accepted=true settles the publish
        (dedupe — later acks from other relays are ignored). An OK accepted=false
        logs the rejecting relay and retries the event on any candidate relay not
        yet tried; publish-result fires only once every candidate has answered
        (or the 30s sweep expires the entry)."""
        # RELAYCFG-R5 (spec §4): the sync-confidence line reads the OK for the
        # NEWEST published 10002 only — an ack for a superseded list must not
        # roll the line back. Placed before the pending guard: the id match is
        # sufficient evidence even if the entry already settled elsewhere.
        if event_id and event_id == getattr(self, "_relay_list_event_id", None):
            self.relay_list_last_publish = {"ts": int(time.time()), "ok": bool(accepted)}
            try:
                self.save_config()
            except Exception:
                traceback.print_exc()
        pending = self.pending_publishes.get(event_id)
        if not pending:
            return
        tag = self._role_tag(relay_url)
        self._log_relay(
            f"{tag + ' ' if tag else ''}{pending['label']} "
            f"{'OK' if accepted else 'REJECTED'} {relay_url}"
            + (f" ({message})" if message else "")
        )
        # RELSET-3 §B: per-relay last publish result for the details expander.
        # Defensive getattr: ast-extracted fakes in the older suites predate
        # this dict and must keep working unchanged.
        store = getattr(self, "relay_last_publish", None)
        if store is not None:
            store[relay_url] = (
                f"{pending['label']} {'OK' if accepted else 'REJECTED'}"
                + (f" ({message})" if message else "")
            )
        # relay-roles-v2 §5: every refusal feeds the quiet layer (badge /
        # kind-exclusion / write-suspension state). Per-relay OKs never toast
        # on their own — the visible outcome is decided once, at the
        # aggregated settle in _fail_publish (should_surface_publish_failure).
        quiet = getattr(gnostr, "relay_quiet", None)
        if quiet is not None:
            if accepted:
                quiet.record_publish_success(relay_url)
            else:
                _kind = (pending.get("event") or {}).get("kind")
                action = quiet.record_publish_refusal(relay_url, message, _kind)
                GLib.idle_add(
                    self.emit,
                    "relay-refusal",
                    str(relay_url),
                    str(action["bucket"]),
                    str(action.get("badge") or ""),
                )
                if action.get("suggest_remove_write"):
                    GLib.idle_add(self.emit, "relay-write-suggest", str(relay_url))
        if accepted:
            # First acceptance wins: settle now, ignore later relay acks.
            self.pending_publishes.pop(event_id, None)
            # NIPW-UA 3.7 §3: an accepted publish is the proof to DELETE this
            # event's device-queue row — the card count must always match what
            # actually happened.
            self._unqueue_accepted_publish(event_id)
        else:
            _ev = pending.get("event") or {}
            # classify first: the constant lookup is only reached for
            # replaced-shaped messages (older ast fakes without the class
            # constant keep working for every other bucket).
            _bucket = gnostr.failure_copy.classify_rejection(str(message or ""))
            if _bucket == "replaced" and (
                _ev.get("kind") in self.REPLACED_RECONCILE_KINDS
            ):
                # relay-config-ordering-truth-v1 §4 (R1): dead bytes. The
                # relay holds a strictly newer event for this (author, kind),
                # so these exact bytes can never be accepted again — and
                # auto re-signing them is Bunker-hostile (the signer must
                # never be asked to re-sign dead bytes behind the user's
                # back). Never re-fire: settle now (no retry round to the
                # remaining candidates — they would get the same dead bytes),
                # drop the device-queue row (a second identical OK is a
                # no-op: the pending entry and the row are both gone), and
                # run the drift check now instead of waiting for the next
                # autosync tick — the reconcile republishes from current
                # local truth with a fresh clock when the projections
                # differ. No publish-result: nothing failed for the user,
                # the newer event is already on the wire.
                self.pending_publishes.pop(event_id, None)
                self._unqueue_accepted_publish(event_id)
                self._schedule_drift_reconcile()
                return
            pending.setdefault("answered", set()).add(relay_url)
            pending.setdefault("rejections", []).append((relay_url, message))
            if self._retry_publish(event_id, pending):
                return  # retry in flight — settle later
            answered = pending.get("answered", set())
            candidates = pending.get("candidates")
            # Effective candidate set: the DM-targeted list, else the relays
            # the EVENT actually went out on. All answered with rejection -> fail.
            effective = (
                set(candidates)
                if candidates is not None
                else pending.get("tried", set())
            )
            if effective and not (effective - answered):
                self._fail_publish(event_id, pending)
                return
            # Some candidates never answered: wait for the sweep to retry/fail.
            return
        GLib.idle_add(
            self.emit,
            "publish-result",
            event_id,
            accepted,
            message,
            relay_url,
            pending["label"],
        )

    def sweep_pending_publishes(self):
        """Retry then settle publishes that never got a full OK round.
        Call periodically (e.g. on a timer); idempotent."""
        now = time.time()
        for eid, p in list(self.pending_publishes.items()):
            if now <= p["expires"]:
                continue
            if self._retry_publish(eid, p):
                # DM-3: untried candidates existed — give them the full window.
                p["expires"] = now + 30
                continue
            self.pending_publishes.pop(eid, None)
            rejections = p.get("rejections") or []
            if rejections:
                self._fail_publish(eid, p)
                continue
            self._log_relay(f"{p['label']} NOT CONFIRMED (no relay ack in 30s)")
            # NIPW-UA 3.7 §3: a timeout settle must queue too — the spec
            # promises the signed event survives BOTH failure shapes (all
            # rejected and never-answered). Without this the post is lost
            # and the card has nothing for "Retry now" to re-fire.
            self._queue_failed_publish(eid, p, "no relay acknowledged within 30s")
            GLib.idle_add(
                self.emit,
                "publish-result",
                eid,
                False,
                "no relay acknowledged within 30s",
                "",
                p["label"],
            )

    def publish_post(self, content, reply_to=None, extra_tags=None):
        """kind-1 text post. `reply_to` = dict(root, parent, root_pk, parent_pk)
        to thread a reply per NIP-01 (root e-tag first, direct parent last).
        `extra_tags` = additional tag lists (e.g. NIP-92 imeta for media)."""
        if reply_to:
            tags = [
                ["e", reply_to["root"]],
                ["e", reply_to["parent"]],
                ["p", reply_to["root_pk"]],
                ["p", reply_to["parent_pk"]],
            ]
        else:
            tags = []
        if extra_tags:
            tags.extend(extra_tags)
        return self._build_and_publish(1, content, tags, label="Post")

    def publish_reaction(self, target_event_id, target_pubkey, content="+", emj=None):
        """NIP-25: kind-7 reaction. content '+' adds, '-' removes/undo.
        NIP-30: for emoji content pass emj=':shortcode:' (colon-wrapped) to
        add the matching emj tag; omitted for plain +/- exactly as before."""
        if not self.my_pubkey or not self._can_sign():
            print("❌ No signer backend loaded")
            return False
        event = gnostr.nostr_utils.build_reaction_event(
            self.my_pubkey, target_event_id, target_pubkey, content, emj=emj
        )
        label = (
            "Like" if content == "+" else ("Unlike" if content == "-" else "Reaction")
        )
        return self._dispatch_signed(event, label)

    def publish_repost(
        self, target_event_id, target_pubkey, target_kind=1, original_event=None
    ):
        """NIP-18: kind-6 generic repost. content = original event JSON.
        `original_event` is the DB row; falls back to fetching it."""
        if not self.my_pubkey or not self._can_sign():
            print("❌ No signer backend loaded")
            return False
        ev = original_event or self.db.get_event_by_id(target_event_id)
        if not ev:
            print("❌ Could not load original event for repost")
            return False
        event = gnostr.nostr_utils.build_repost_event(
            self.my_pubkey,
            target_event_id,
            target_pubkey,
            ev.get("kind", target_kind),
            ev,
        )
        return self._dispatch_signed(event, "Repost")

    def publish_contacts(self):
        """Publish the current follow list as a kind-3 contact-list event."""
        if not self._can_sign() or not self.my_pubkey:
            return False
        following = self.db.get_following_list(self.my_pubkey)
        if not following:
            # A replaceable kind-3 with zero p-tags WIPES the account's contact
            # list on every relay (observed 2026-12-30: an empty-list push
            # during a diagnostics session silently blanked 'My Feed' on all
            # devices). Only explicit follow/unfollow intent may clear it.
            self._log_relay("contacts publish refused: DB has 0 follows")
            return False
        self._publish_contact_list(following, label="Contacts")
        return True

    def sync_followers(self):
        """Manual 'Sync Followers' push: re-publish the DB following list to all
        relays (kind-3 is replaceable — relays swap the contact list wholesale),
        tracked for OK acks so the Relay Activity pane confirms the sync landed.
        Pairs with the startup pull (fetch_contacts → kind-3 → save_contacts)
        that reconciles the DB from the relays' newest view."""
        if not self._can_sign() or not self.my_pubkey:
            self._log_relay("follow-sync skipped: no keys")
            return False
        following = self.db.get_following_list(self.my_pubkey)
        if not following:
            self._log_relay(
                "follow-sync refused: DB has 0 follows — refusing to publish an "
                "empty contact list (kind-3 is replaceable; this would wipe the "
                "relay-side list). Pull first (fetch contacts) or follow someone."
            )
            return False
        self._log_relay(f"follow-sync: pushing {len(following)} follows")
        self._publish_contact_list(following, label="Follow Sync")
        return True

    def publish_profile(self, metadata):
        """Publish a kind-0 user-metadata event (NIP-01/NIP-24).

        `metadata` is a dict of profile fields (name, display_name, about,
        picture, banner, website, nip05, lud16, bot, birthday). Builds the
        stringified-JSON content, signs, publishes, tracks the OK ack, and
        persists locally. Returns True on success."""
        if not self.my_pubkey or not self._can_sign():
            print("❌ No signer backend loaded")
            return False
        content = json.dumps(metadata, separators=(",", ":"))
        event = gnostr.nostr_utils.build_event(self.my_pubkey, 0, content, [])

        def _after(signed):
            self.db.save_profile(self.my_pubkey, content, event["created_at"])
            GLib.idle_add(self.emit, "profile-updated", self.my_pubkey)

        return self._dispatch_signed(event, "Profile", after=_after)

    def publish_relay_list(self):
        if not self.my_pubkey or not self._can_sign():
            return
        entries = getattr(self, "relay_entries", None)
        if entries is not None:
            # RELAY-GLOBAL-FIX: publish the EFFECTIVE set (account ∪ global)
            # so the app's effective relay set and the user's published 10002
            # converge — other clients see the same configuration. The
            # `global` flag itself is never a wire marker (relay10002_tags).
            tags = gnostr.relay_entries.relay10002_tags(self._effective_relay_entries())
        else:
            # Legacy fallback (no entry model): relay_urls is already the
            # merged effective set here, globals included.
            tags = [["r", u] for u in self.relay_urls]
        event = {
            "pubkey": self.my_pubkey,
            # RELAYCFG-R2: monotonic publish clock (spec §4) — never tie with
            # a previous 10002/10050 on the replaceable chain.
            "created_at": self._relay_list_clock_ts(),
            "kind": 10002,
            "tags": tags,
            "content": "",
        }
        # R5: remember the newest published 10002 id so the OK handler can
        # settle relay_list_last_publish for exactly this event (the id is
        # sig-independent — compute before signing/dispatch).
        try:
            self._relay_list_event_id = gnostr.nostr_utils.compute_event_id(event)
        except Exception:
            self._relay_list_event_id = None
        self._dispatch_signed(event, "Relay list")

    def follow_user(self, target_pubkey):
        if not self.my_pubkey or not self._can_sign():
            return
        following = self.db.get_following_list(self.my_pubkey)
        if target_pubkey in following:
            return
        following.append(target_pubkey)
        self._publish_contact_list(following, label="Follow")
        print(f"✅ Followed {target_pubkey[:8]}...")

    def unfollow_user(self, target_pubkey):
        if not self.my_pubkey or not self._can_sign():
            return
        following = self.db.get_following_list(self.my_pubkey)
        if target_pubkey not in following:
            return
        following.remove(target_pubkey)
        self._publish_contact_list(following, label="Unfollow")
        print(f"✅ Unfollowed {target_pubkey[:8]}...")

    def _list_clock_ts(self):
        """Mono lists clock (spec nipw1126-p1-list-guard-v1): kinds 3 / 10000 /
        10021 / 30000 must never share a created_at, so each republish takes
        max(now, last_list_ts + 1). int() coercion keeps a non-numeric DB value
        (or a test double) from poisoning the clock."""
        try:
            last = int(self.db.get_last_list_ts() or 0)
        except (TypeError, ValueError, AttributeError):
            last = 0
        return max(int(time.time()), last + 1)

    def _relay_list_clock_ts(self):
        """Monotonic publish clock for kinds 10002 / 10050 (spec
        relay-config-ordering-truth-v1 §4 publish-clock, fixes D5 tied-
        created_at divergence): the two replaceable relay-list kinds share one
        per-account floor (db.get/set_relay_list_ts, same seam pattern as
        _list_clock_ts), so every stamp takes max(now, relay_list_ts + 1) and
        persists the floor AT STAMP TIME — deferring the persist to the OK ack
        would let two same-second publishes tie again while the first is still
        in flight, which is exactly the D5 bug.
        Poison guard: a stored floor more than 3600 s ahead of now means a bad
        clock poisoned the replaceable chain (every future event would be
        'too old' for honest relays) — reset the floor to 0 and stamp now.
        The defensive excepts keep a non-numeric value or a pre-R2 fake db
        (no seam) on the historical plain-now stamp path instead of crashing."""
        now = int(time.time())
        try:
            last = int(self.db.get_relay_list_ts() or 0)
        except (TypeError, ValueError, AttributeError):
            last = 0
        try:
            if last > now + 3600:
                self.db.set_relay_list_ts(0)
                return now
            ts = max(now, last + 1)
            self.db.set_relay_list_ts(ts)
        except (TypeError, ValueError, AttributeError):
            return now
        return ts

    def _list_write_caps(self):
        """ADVERTISED max_event_tags of the relays the sentinel gates as
        writeable. Kinds 3/10000 are sync-family (spec relay-roles-v2 §2.4), so
        the caps come from the same sync-or-write set the list actually targets
        — a sync relay's advertised cap is what the shard must respect. The
        shims never fabricate a cap; a None in the list means
        'this relay advertises nothing' and the planner applies
        DEFAULT_MAX_EVENT_TAGS itself. A relay-routing or sentinel failure must
        not block a republish, so it degrades to [None] (= default cap)."""
        sentinel = getattr(gnostr, "relay_sentinel", None)
        if sentinel is None:
            return [None]
        try:
            targets = self._write_relays()
            entries = getattr(self, "relay_entries", None)
            if entries:
                sync_urls = gnostr.relay_entries.urls_for_role(entries, "sync")
                if sync_urls:
                    wanted = set(sync_urls)
                    targets = {
                        u: r for u, r in self.active_relays.items() if u in wanted
                    }
            caps = [
                sentinel.sentinel_max_event_tags(url)
                for url in targets
                if sentinel.can_write(url)
            ]
        except Exception as e:
            print(f"⚠️ [list-guard] write caps unavailable ({e}); default cap")
            return [None]
        return caps or [None]

    def _publish_contact_list(self, following, label="Follow"):
        """Kind-3 republish, cap-guarded (NIPW1126-P1 list guard, spec
        nipw1126-p1-list-guard-v1). The historical uncapped single kind-3 was
        rejected outright by relays advertising limitation.max_event_tags
        (nostr.land: 2000, live-probed 2026-11-26). Plan:
          caps = the ADVERTISED max_event_tags of relays the sentinel gates as
                 writeable — None entries mean 'advertised nothing', and the
                 planner applies DEFAULT_MAX_EVENT_TAGS internally (the shim
                 never fabricates a cap);
          ts   = max(now, db.get_last_list_ts() + 1) — the mono lists clock
                 shared by kinds 3 / 10000 / 10021 / 30000;
          events = the planner's order (kind-30000 shards -> kind-10021 'a'
                 pointer -> kind-3 head <= cap-8 -> tombstones for shard
                 d_tags that dropped out), dispatched in that order.
        A pre-P1 client (fake gnostr without the sentinel, or a db without the
        list-state seams) keeps the historical single-event behavior."""
        following = list(following)
        # CENTRAL empty-list guard: kind-3 is replaceable, so publishing an
        # empty list silently WIPES the account's contact list on every relay
        # (observed 2026-12-30: an empty push blanked 'My Feed' on all
        # devices). Only explicit user follow/unfollow actions may clear the
        # list; sync/pack paths must never publish empty, whatever the DB
        # momentarily holds (e.g. before the startup kind-3 pull lands).
        if not following and label not in ("Follow", "Unfollow", "Friend add"):
            self._log_relay(
                f"kind-3 refused ({label}): empty follow list would wipe the "
                "relay-side contact list"
            )
            return False
        sentinel = getattr(gnostr, "relay_sentinel", None)
        planner = getattr(gnostr, "nip51", None)
        prior_d = getattr(self.db, "get_list_shard_d_tags", None)
        if sentinel is None or planner is None or prior_d is None:
            event = {
                "pubkey": self.my_pubkey,
                "created_at": int(time.time()),
                "kind": 3,
                "tags": [["p", pk] for pk in following],
                "content": "",
            }

            def _after_legacy(signed):
                self.db.save_contacts(self.my_pubkey, following)
                self.request_rank_sweep()  # algofeed-v1 §6.3 trigger
                GLib.idle_add(self.emit, "contacts-updated", self.my_pubkey)

            self._dispatch_signed(event, label, after=_after_legacy)
            return

        caps = self._list_write_caps()
        ts = self._list_clock_ts()
        plan = planner.build_contact_list_events(
            self.my_pubkey,
            following,
            caps,
            ts,
            prior_d_tags=list(prior_d() or ()),
        )
        d_tags = [
            t[1]
            for ev in plan["events"]
            if ev["kind"] == 30000
            for t in ev["tags"]
            if t and t[0] == "d" and len(t) > 1
        ]

        def _after(signed):
            self.db.save_contacts(self.my_pubkey, plan["canonical"])
            self.request_rank_sweep()  # algofeed-v1 §6.3 trigger
            self.db.set_list_shard_d_tags(d_tags)
            self.db.set_last_list_ts(ts)
            GLib.idle_add(self.emit, "contacts-updated", self.my_pubkey)

        events = plan["events"]
        last = len(events) - 1
        for i, ev in enumerate(events):
            # One DB/state pass per republish, attached to the final event.
            self._dispatch_signed(ev, label, after=_after if i == last else None)

    def publish_mute_list(self):
        """Publish the replaceable kind-10000 mute list (pseudocode pinned in
        nipw1126-p1-list-guard-v1 §client_seam_replacements). Mute state is
        local (db.get_mute_state); truncation is the planner's deterministic
        p > word > t > e prefix cut, so the LEAST actionable entries are the
        ones dropped when the list exceeds the strictest advertised cap."""
        planner = getattr(gnostr, "nip51", None)
        if planner is None:
            return False
        mutes = self.db.get_mute_state()
        caps = self._list_write_caps()
        ts = self._list_clock_ts()
        ev, cap, truncated = planner.build_mute_event(self.my_pubkey, mutes, caps, ts)
        # mute-ux-v1 §2.3: surface the list-guard truncation so the manager
        # can show its cap warning (the planner already dropped the
        # least-actionable prefix; the UI just reports it).
        self.last_mute_publish_truncated = bool(truncated)
        if truncated:
            print(
                "⚠️ [list-guard] mute list exceeds the strictest write cap "
                f"({cap} tags); least-actionable entries dropped"
            )

        def _after(signed):
            self.db.set_last_list_ts(ts)
            GLib.idle_add(self.emit, "mute-list-updated", self.my_pubkey)

        return self._dispatch_signed(ev, "Mute list", after=_after)

    def mute_user(self, pubkey, source="profile"):
        """One-tap mute (mute-ux-v1 §2.1): add to the own kind-10000 p set,
        stamp local-only meta, publish. Optimistic — the local write lands
        before the publish is acked (the publish rides the standard OK
        tracking). UI never edits the kv JSON directly; every mute goes
        through here (same doctrine as the shield settings rows).
        Returns True when the list changed and a publish was dispatched."""
        if not pubkey or pubkey == self.my_pubkey:
            return False  # §5: you cannot mute yourself (defensive no-op)
        state = self.db.get_mute_state()
        if pubkey in state["p"]:
            return False  # already muted — no-op, no duplicate publish
        state["p"].add(pubkey)
        self.db.set_mute_state(state)
        self.db.set_mute_meta_entry(pubkey, source=source)
        return self.publish_mute_list()

    def unmute_user(self, pubkey):
        """Remove one pubkey from the own mute list and publish (manager row
        / profile pill Unmute). set_mute_state prunes the mute_meta entry.
        Returns True when the list changed and a publish was dispatched."""
        state = self.db.get_mute_state()
        if pubkey not in state["p"]:
            return False
        state["p"].discard(pubkey)
        self.db.set_mute_state(state)
        return self.publish_mute_list()

    def unmute_all(self):
        """Bulk unmute (manager, behind the confirm dialog): clear the whole
        p set and publish EXACTLY ONE kind-10000 (§5), not N. Returns True
        when something was removed and a publish was dispatched."""
        state = self.db.get_mute_state()
        if not state["p"]:
            return False
        state["p"] = set()
        self.db.set_mute_state(state)  # prunes every mute_meta entry
        return self.publish_mute_list()

    def mute_publish_truncated(self):
        """True when the last mute-list publish was cut by the list guard
        (mute-ux-v1 §2.3 cap warning row in the manager)."""
        return bool(getattr(self, "last_mute_publish_truncated", False))

    def fetch_own_mute_list(self):
        """OWN-list-only kind-10000 read (contract disposition on Q5): gnostr
        reads its OWN mute list and nobody else's — authors=[self]. Lands
        through the normal event path (see the kind-10000 branch in
        _handle_event)."""
        if not self.my_pubkey:
            return
        self.request_once(
            f"own_mutes_{self.my_pubkey[:8]}",
            {"kinds": [10000], "authors": [self.my_pubkey], "limit": 1},
        )

    # --- Community Shield (proposal P1: 10026 -> 30029 overlay) -----------
    # Every entry point is flag-gated: community-shield OFF (the default)
    # makes this entire section inert — zero REQs, zero emits, zero state.

    def _shield_on(self):
        return bool(shield_settings.shield_get("community-shield"))

    def fetch_subscribed_mute_sets(self):
        """Community Shield startup pass: own 10026 list REQ + already-known
        subscribed set resolution (chunked kind-30029 REQs to the DEFAULT
        relay pool — v1 decision, no author outbox chase) + a live tail on
        OWN 10026 only (the proposal's shape: pull at login / settings,
        never a permanent subscription on 30029 content)."""
        if not self.my_pubkey or not self._shield_on():
            return
        self.request_once(
            f"own_sets_{self.my_pubkey[:8]}",
            {"kinds": [10026], "authors": [self.my_pubkey], "limit": 1},
        )
        for url in list(self._read_relays()):
            try:
                # concurrent fan: subscribe_on_relay never touches the
                # exclusive slot the feed/DM subs live on (issue #26 economy)
                self.subscribe_on_relay(
                    url,
                    "sub_shield_own",
                    {"kinds": [10026], "authors": [self.my_pubkey], "limit": 1},
                )
            except Exception:
                pass
        coords = self.db.get_subscribed_mute_sets()
        if coords:
            self._resolve_subscribed_sets(coords)

    def _resolve_subscribed_sets(self, coords):
        """Chunked kind-30029 REQ filters (nip51.resolve_sets_req) as
        one-shot snapshot subs (auto-close at EOSE, never replayed)."""
        for req_seq, filt in enumerate(gnostr.nip51.resolve_sets_req(coords or ())):
            self.request_once(f"shield_resolve_{req_seq}", filt)

    def add_subscribed_mute_set(self, coord):
        """Local subscribe of a '30029:<author>:<d>' mute set coordinate
        (npub author form accepted: npub authors resolve to hex). Persists to
        the local subscription list and resolves the set from the relay pool.
        Returns False for any coordinate that fails parse_mute_set_coord.
        (Editing the on-relay 10026 list itself is not P1 scope — the local
        list is the applied overlay.)"""
        coord = str(coord or "").strip()
        parsed = gnostr.nip51.parse_mute_set_coord(coord)
        if parsed is None:
            parts = coord.split(":", 2)
            if len(parts) == 3 and parts[1].startswith("npub"):
                author = gnostr.nostr_utils.npub_to_hex(parts[1])
                if author:
                    coord = gnostr.nip51.mute_set_coord(author, parts[2])
                    parsed = gnostr.nip51.parse_mute_set_coord(coord)
        if parsed is None:
            return False
        coords = self.db.get_subscribed_mute_sets()
        if coord not in coords:
            coords.append(coord)
            self.db.set_subscribed_mute_sets(coords)
        self._resolve_subscribed_sets([coord])
        GLib.idle_add(self.emit, "mute-sets-updated", coord)
        return True

    def remove_subscribed_mute_set(self, coord):
        coords = [c for c in self.db.get_subscribed_mute_sets() if c != coord]
        self.db.set_subscribed_mute_sets(coords)
        GLib.idle_add(self.emit, "mute-sets-updated", coord)
        return True

    def add_shared_lists_by_author(self, author):
        """keyword-filter-v1 §9.2 'add by npub': one bounded REQ for that
        author's kind-10026; when it lands, every set listed there is
        subscribed and resolved through the existing _land_mute_set path.
        Accepts npub or raw hex. Returns False on a malformed author (UI
        marks the entry error). Local-first: nothing is published here."""
        import re

        hex_key = str(author or "").strip()
        if hex_key.startswith("npub"):
            hex_key = gnostr.nostr_utils.npub_to_hex(hex_key) or ""
        if not re.fullmatch(r"[0-9a-fA-F]{64}", hex_key or ""):
            return False
        hex_key = hex_key.lower()
        wanted = getattr(self, "_author_lists_wanted", None)
        if wanted is None:
            wanted = self._author_lists_wanted = set()
        wanted.add(hex_key)
        self.request_once(
            f"authorlists:{hex_key[:12]}",
            {
                "kinds": [gnostr.nip51.KIND_SUBSCRIBED_MUTE_LISTS],
                "authors": [hex_key],
                "limit": 1,
            },
        )
        return True

    def set_shield_set_enabled(self, coord, enabled):
        """Per-set local toggle (UI provenance rows). Applied at the next
        filter build — the overlay consults get_disabled_mute_sets()."""
        self.db.set_mute_set_enabled(coord, enabled)
        GLib.idle_add(self.emit, "mute-sets-updated", coord)

    def on_shield_setting_changed(self, key=None):
        """community-shield / friend-mute-bridge GSettings change (MainWindow
        holds the watch ref). Flag ON: run the startup pull now. Flag OFF:
        nothing — the feed is byte-for-byte the pre-feature app."""
        if key == "community-shield" and self.my_pubkey and self._shield_on():
            GLib.idle_add(self.fetch_subscribed_mute_sets)
        if key == "friend-mute-bridge" and self.my_pubkey and self._friend_bridge_on():
            GLib.idle_add(self.fetch_friend_mute_lists, True)

    # --- Mute Carrier Bridge (proposal P3: friend kind-10000 second carrier)
    # Every entry point is flag-gated: friend-mute-bridge OFF (the gschema
    # default) makes this section inert — zero REQs, zero emits, zero state.

    def _friend_bridge_on(self):
        return bool(shield_settings.shield_get("friend-mute-bridge"))

    def fetch_friend_mute_lists(self, force=False):
        """Bridge pull pass: one follow-only snapshot REQ per followed friend
        (nip51.friend_bridge_reqs — the pinned {"kinds":[10000],
        "authors":[<friend>],"limit":1} shape). Snapshot REQs auto-close at
        EOSE; no live sub on friends' 10000 (relay economy: the follow set
        is the only author set, refreshed on the existing set-refresh
        cadence — first connect, flag flip, own contacts-updated).

        Debounced at 60 s (login fires first-connect AND own
        contacts-updated back to back); force=True bypasses for a flag flip.

        GNOSTR-MAINSTALL: call sites dispatch this via GLib.idle_add, so the
        body used to run ON the main thread — get_following_list fetchall
        behind the shared Database lock plus a REQ per friend stalled the
        loop during write bursts. The cheap flag/debounce checks stay on the
        caller; the DB read + REQ fan-out run on a daemon worker (request_once
        only enqueues onto the relay send queue — thread-safe by design)."""
        if not self.my_pubkey or not self._friend_bridge_on():
            return
        now = time.time()
        if not force and now - getattr(self, "_friend_bridge_ts", 0) < 60:
            return
        self._friend_bridge_ts = now

        def _worker():
            follows = self.db.get_following_list(self.my_pubkey) or []
            for req_seq, filt in enumerate(
                gnostr.nip51.friend_bridge_reqs(follows, self_pubkey=self.my_pubkey)
            ):
                self.request_once(f"friend_list_{req_seq}", filt)

        threading.Thread(target=_worker, daemon=True).start()

    def get_ref_id(self, tags):
        for t in tags:
            if t[0] == "e":
                return t[1]
        return None

    def _buffer_event(self, ev):
        """Queue a plain ingestion event for batched persistence
        (gnostr-startup-2). Called from relay reader threads per event.

        The batch lands in ONE executemany+commit either when it reaches
        EVENT_BATCH_SIZE (flushed here, synchronously, on the calling
        thread) or on the next main-loop idle hop — a single idle is
        attached only when the buffer transitions empty -> non-empty, so a
        lone straggler still lands within the flush window without
        re-attaching a source per event. Dedup already happened via
        seen_events; INSERT OR IGNORE covers relay echoes inside a batch."""
        flush_now = False
        schedule_idle = False
        with self._event_buffer_lock:
            self._event_buffer.append(ev)
            if len(self._event_buffer) >= EVENT_BATCH_SIZE:
                flush_now = True
            elif not self._flush_scheduled:
                self._flush_scheduled = True
                schedule_idle = True
        # Never call out while holding the buffer lock: the flush re-takes it
        # (threading.Lock is not reentrant), and the idle_add/flush must stay
        # outside the critical section for any synchronous idle stub too.
        if flush_now:
            self._flush_event_buffer()
        elif schedule_idle:
            GLib.idle_add(self._flush_event_buffer)

    def _flush_event_buffer(self):
        """Drain the event buffer into the DB with ONE executemany+commit.
        Safe from any thread (Database.save_events takes the DB lock).
        Returns False so it doubles as a one-shot GLib idle callback."""
        with self._event_buffer_lock:
            batch = self._event_buffer
            self._event_buffer = []
            self._flush_scheduled = False
        if batch:
            self.db.save_events(batch)
        return False

    def _flush_and_emit(self, signal_name, *args):
        """Idle callback preserving the 'saved before emitted' contract:
        UI handlers read the just-arrived row out of the DB
        (main.on_event_received -> get_event_by_id, thread_view ->
        get_replies), so the buffer MUST be committed before the signal
        fires. Commit first, then emit. Returns False (one-shot idle)."""
        self._flush_event_buffer()
        self.emit(signal_name, *args)
        return False

    # --- GNOSTR-VERIFY (t_74ae6ce2): verify-on-ingest ----------------------
    # Every relay event passes here BEFORE the DB/UI: id recompute +
    # BIP-340 against pubkey, failures dropped and counted. Verification
    # runs on a dedicated worker (house pattern: _zap_worker) so socket
    # threads never block on crypto; bursts drain through the randomized
    # batch MSM in gnostr.verify, which amortizes ~2.3x vs per-event.
    # Events already in seen_events (verified earlier this session) or
    # persisted in the DB (admitted by a valid verdict earlier) skip
    # re-verification per the card's performance constraint.

    def _ingest_event(self, ev, relay_url=None):
        """Relay-boundary gate wired from the main relay socket callback."""
        from .verify import parse_event_fields  # local import: ast harnesses

        ok, _reason = parse_event_fields(ev)
        if not ok:
            self._count_dropped_event(ev, relay_url)
            return
        if ev["id"].lower() in self.seen_events:
            # Verified earlier this session; _handle_event dedups.
            self._handle_event(ev, relay_url=relay_url)
            return
        try:
            self._verify_pending += 1  # GNOSTR-AGT: before put — no gap
            self._verify_queue.put_nowait((ev, relay_url))
        except queue.Full:
            self._verify_pending -= 1
            self._count_dropped_event(ev, relay_url)
            return
        if self._verify_worker is None:
            with self._verify_worker_lock:
                if self._verify_worker is None:
                    self._verify_worker = threading.Thread(
                        target=self._verify_worker_loop, daemon=True
                    )
                    self._verify_worker.start()

    def _verify_worker_loop(self):
        while True:
            batch = [self._verify_queue.get()]
            try:
                while len(batch) < 256:
                    batch.append(self._verify_queue.get_nowait())
            except queue.Empty:
                pass
            try:
                self._verify_batch(batch)
            except Exception:
                pass  # one bad batch must not kill the pipeline
            finally:
                self._verify_pending -= len(batch)  # GNOSTR-AGT drain

    def _verify_batch(self, batch):
        from .verify import batch_verify, verify_event

        # GNOSTR-MAINSTALL: ONE chunked existence query for the whole batch.
        # The old per-event db.has_event took the shared Database lock once
        # per event; during a relay write burst that saturated the lock and
        # starved main-thread reads (FLX1 stalls up to 6.9 s).
        eids = [ev["id"].lower() for ev, _ in batch]
        known = self.db.has_events(eids)
        pending = []
        for (ev, url), eid in zip(batch, eids):
            if eid in self.seen_events or eid in known:
                # Already carries a valid verdict (this session / persisted).
                self._handle_event(ev, relay_url=url)
                continue
            pending.append((ev, url))
        if not pending:
            return
        # GNOSTR-FLX3 A: precomputed mute verdicts. The feed filter used to
        # re-normalize post text against every mute rule on the MAIN THREAD
        # for every appended row (FLX1 stall dumps: 13.5 s). The verdict is
        # computed HERE (verify worker, already off-thread) once per event
        # and persisted with the row; the filter reads the flag. getattr
        # guard: _verify_batch is ast-bound onto fakes lacking the hook.
        _attach = getattr(self, "_attach_mute_verdicts", None)
        if _attach is not None:
            _attach([ev for ev, _ in pending])
        if batch_verify([ev for ev, _ in pending]):
            for ev, url in pending:
                self._handle_event(ev, relay_url=url)
            return
        # Batch failed (or malformed input): per-event verdicts so one bad
        # event never poisons its valid siblings.
        for ev, url in pending:
            if verify_event(ev):
                self._handle_event(ev, relay_url=url)
            else:
                self._count_dropped_event(ev, url)

    def _count_dropped_event(self, ev, relay_url):
        self.dropped_invalid_events += 1
        self.metrics["events_dropped_invalid"] = self.dropped_invalid_events
        now = time.monotonic()
        if now - self._drop_log_ts > 10.0:  # rate-limit the diagnostics line
            self._drop_log_ts = now
            eid = ev.get("id", "?")[:8] if isinstance(ev, dict) else "?"
            self._log_relay(
                f"dropped invalid event {eid} from {relay_url or '?'} "
                f"(total {self.dropped_invalid_events})"
            )

    # ------------------------------------------------ GNOSTR-FLX3 verdicts
    def _attach_mute_verdicts(self, events):
        """Stamp ev['_mute_flag'/'_mute_reason'/'_mute_ver'] on kind-1
        events using ONE mute snapshot per batch (own list + shield
        overlay + version, read via the _mute_snapshot_fn main installs at
        login). Runs on the verify worker — this is where the text
        normalization moved OFF the main thread. Never raises: a failed
        verdict leaves the row NULL and the filter's sync fallback plus the
        lazy recheck cover it."""
        snap_fn = getattr(self, "_mute_snapshot_fn", None)
        if snap_fn is None:
            return
        try:
            ver, own, active = snap_fn()
        except Exception:
            return
        from . import nip51

        for ev in events:
            if ev.get("kind") != 1:
                continue
            try:
                hit = nip51.mute_set_match(own, active, ev) if (own or active) else None
                ev["_mute_flag"] = 1 if hit is not None else 0
                ev["_mute_reason"] = (
                    f"{hit.origin}:{hit.tag_type}" if hit is not None else ""
                )
                ev["_mute_ver"] = ver
            except Exception:
                continue

    def request_mute_recheck(self):
        """FLX3 A: the mute-set version moved (own list edit, overlay
        change, login) — re-stamp stored verdicts off-thread, bounded per
        tick (one chunk of rows per pass with a sleep between passes so the
        main thread's feed reads keep the DB lock). Idempotent: a bump that
        lands while a pass is running just keeps the loop alive one more
        round. getattr-guarded on the snapshot hook: no login, no recheck."""
        if getattr(self, "_mute_snapshot_fn", None) is None:
            return
        lock = getattr(self, "_mute_recheck_lock", None)
        if lock is None:
            return
        with lock:
            if self._mute_recheck_worker is None:
                self._mute_recheck_worker = threading.Thread(
                    target=self._mute_recheck_loop, daemon=True
                )
                self._mute_recheck_worker.start()

    def _mute_recheck_loop(self):
        rebind_fired = False
        while True:
            try:
                n = self._mute_recheck_tick()
            except Exception:
                n = 0
            if n == 0:
                with self._mute_recheck_lock:
                    self._mute_recheck_worker = None
                return
            # The first chunk covers the newest rows (the feed window):
            # rebind once so the visible rows flip to their fresh flags;
            # older chunks refresh content nobody is looking at.
            if not rebind_fired:
                rebind_fired = True
                done = getattr(self, "_mute_recheck_done_fn", None)
                if done is not None:
                    GLib.idle_add(done)
            time.sleep(0.05)

    def _mute_recheck_tick(self, limit=200):
        """One bounded pass: re-stamp at most `limit` stale kind-1 rows
        (verdict never computed, or stamped at an older version). Returns
        the number stamped — 0 means nothing is stale / no snapshot."""
        snap_fn = getattr(self, "_mute_snapshot_fn", None)
        if snap_fn is None:
            return 0
        ver, own, active = snap_fn()
        rows = self.db.mute_recheck_candidates(ver, limit)
        if not rows:
            return 0
        from . import nip51

        updates = {}
        for ev in rows:
            hit = nip51.mute_set_match(own, active, ev) if (own or active) else None
            updates[ev["id"]] = (
                1 if hit is not None else 0,
                f"{hit.origin}:{hit.tag_type}" if hit is not None else "",
                ver,
            )
        self.db.set_mute_verdicts(updates)
        return len(updates)

    def request_rank_sweep(self):
        """algofeed-v1 §6.3: the post_stats decay sweep is owed (login /
        account switch, follow-set change, or startup). Same idempotent-
        bump shape as request_mute_recheck: a bump that lands while the
        loop is running just wakes the next pass early; the loop never
        exits (daemon thread, §6.1). The first pass runs the §12 backfill
        when post_stats was just introduced, then sweeps."""
        lock = getattr(self, "_rank_sweep_lock", None)
        if lock is None:
            return
        with lock:
            self._rank_sweep_wake.set()
            if self._rank_sweep_worker is None:
                self._rank_sweep_worker = threading.Thread(
                    target=self._rank_sweep_loop, daemon=True
                )
                self._rank_sweep_worker.start()

    def _rank_sweep_loop(self):
        """Periodic decay sweep (§6.1): backfill-if-pending, sweep, wait
        SWEEP_INTERVAL_S (900 s) or until a §6.3 trigger bumps the wake
        event. Every statement is a single SQL UPDATE under the DB lock,
        so feed reads interleave; nothing here runs on the main thread."""
        while not self._rank_sweep_stop.is_set():
            try:
                if self.db.rank_backfill_pending():
                    self.db.rank_backfill(owner_pubkey=self.my_pubkey or "")
                self.db.rank_sweep(self.my_pubkey or "")
            except Exception as e:
                print(f"⚠️ rank sweep pass failed: {e}")
            if self._rank_sweep_wake.wait(RANK_SWEEP_INTERVAL_S):
                self._rank_sweep_wake.clear()

    def _ephemeral_event_gate(self, ev, url, state):
        """GNOSTR-VERIFY: per-event gate for _open_ephemeral snapshot events
        (arbitrary-relay fetches: quote cards, trust providers)."""
        from .verify import verify_event

        eid = ev.get("id", "") if isinstance(ev, dict) else ""
        if (eid and self.db.has_event(eid.lower())) or verify_event(ev):
            state["events"].append(ev)
        else:
            self._count_dropped_event(ev, url)

    def _handle_event(self, ev, relay_url=None):
        try:
            eid = ev.get("id")
            kind = ev["kind"]
            pubkey = ev["pubkey"]
            tags = ev.get("tags", [])
        except KeyError as e:
            print(f"❌ ERROR: Malformed Event: {e}")
            return

        # NIP-46 transport events are signer plumbing, not feed content: route
        # them to the active BunkerBackend and keep them out of the DB, the
        # dedup set, and every feed signal.
        if ev.get("kind") == 24133:
            backend = getattr(self, "signer", None)
            if backend is not None and hasattr(backend, "handle_event"):
                try:
                    backend.handle_event(ev)
                except Exception as e:
                    print(f"❌ NIP-46 response handling failed: {e}")
            return

        # Zap receipts (spec zaps-payments-v1 §1.4): the §1.4 gate runs off
        # the main thread (rule 1 may fetch LNURL metadata); verified
        # receipts persist to the zaps table and fire zap-received. An
        # unverified receipt is dropped here and never reaches the DB or
        # any feed signal — indistinguishable from absent (card constraint).
        if kind == 9735:
            self._enqueue_zap_receipt(ev)
            return

        # NIPW1123-P1-C3 relay attribution: every relay a 30023 ARRIVES from
        # hosts that article — comment posts should ride the same relays.
        # Runs BEFORE dedup on purpose: the same article seen via relay B
        # after relay A is evidence B hosts it too. Literal kind + getattr
        # (house rule: _handle_event is ast-bound onto fakes lacking the
        # longform attrs — the hook must stay invisible to them).
        if kind == 30023 and relay_url and eid:  # longform KIND_ARTICLE
            _lf_article = getattr(self, "_note_article_relay", None)
            if _lf_article is not None:
                _lf_article(eid, relay_url)

        # GNOSTR-AGT: the longform fetch capture ALSO runs before dedup,
        # for the same reason as the attribution hook above — a re-fetched
        # event the client already saw this session (its own draft wrap
        # after publish, a comment refreshed after ingest) must still reach
        # an open fetch state machine, otherwise a drafts/comments re-fetch
        # settles empty (cli list-drafts #2, GUI drafts refresh after
        # publish). Literal kinds + getattr: house tests ast-bind
        # _handle_event onto fakes that lack the longform module/attrs —
        # keep this hot-path hook invisible to them. _longform_note dedups
        # per-fetch by event_id, so a multi-relay duplicate stays one row.
        if kind in (1111, 31234, 30024, 9041, 30023):  # longform comment/draft/goal/article kinds
            _lf_note = getattr(self, "_longform_note", None)
            if _lf_note is not None:
                _lf_note(ev, relay_url)

        # Dedup FIRST so re-subscribed events (e.g. thread refresh) are never
        # re-counted into metrics or re-saved/re-emitted.
        if eid in self.seen_events:
            return
        self.seen_events.add(eid)

        # Interest packs (nipw-find-your-people-v1 §5.2/§6.5): kind-39089
        # People lists are pack data, not feed content — same posture as
        # group metadata. The §7 gate (id recompute + BIP-340, house
        # verifier) runs BEFORE anything renders: a poisoned pack never
        # reaches a member list. Invalid events are dropped silently here;
        # the page layer surfaces a legible failure when a fetch yields
        # nothing valid. Kind literal + local import are deliberate: tier-1
        # ast-extract harnesses compile this method without module imports
        # (NIPW-P3-HARDEN inline-constant rule).
        if kind == 39089:  # packs.PACK_KIND
            from . import packs as _packs

            if _packs.validate_pack_event(ev):
                GLib.idle_add(
                    self.emit, "pack-event-received", json.dumps(ev), relay_url or ""
                )
            return

        # NIPW1207-P1 (nipw-shield-sync-v1): own kind-30078 app-data events
        # feed the shield-sync coordinator (main.py installs it at login and
        # clears it at logout). getattr guard (house rule): ast-bound fakes
        # lack the hook. idle_add because relay callbacks arrive on the
        # socket thread and apply() touches GSettings + UI reactions; the
        # wrapper returns False so the idle source is removed.
        if kind == 30078:
            _ss = getattr(self, "_shield_sync", None)
            if _ss is not None:

                def _ingest_appdata(_ev=ev, _ss=_ss):
                    try:
                        _ss.ingest(_ev)
                    except Exception as e:
                        print(f"❌ appdata ingest failed: {e}")
                    return False

                GLib.idle_add(_ingest_appdata)

        # NIP-29 routing (spec nipw-communities-v1 §3): group traffic is
        # h-tagged or in the 39000-39005 range and belongs to the GROUP page
        # only — it must never leak into the general feed signals or the
        # general events table. Emitted on the main thread like every other
        # signal (RelayConnection callbacks arrive on the socket thread).
        if relay_url and groups.is_group_event(ev):
            _gid, _kind = groups.group_of(ev)
            GLib.idle_add(self.emit, "group-event-received", relay_url, json.dumps(ev))
            # Cache group timeline traffic only. 39000-39005 metadata is NOT
            # persisted here — the page layer persists it only after the
            # NIP-11 self-key signature gate (parse_group_metadata) passes.
            gw = getattr(self, "_groups_gateway", None)
            if (
                gw is not None
                and _gid
                and _kind is not None
                and not (39000 <= _kind <= 39005)
            ):
                try:
                    gw.save_event(relay_url, _gid, ev)
                except Exception as e:
                    print(f"❌ groups gateway: {e}")
            return

        target = self.get_ref_id(tags)
        if target:
            if target not in self.metrics:
                self.metrics[target] = {"likes": 0, "reposts": 0, "replies": 0}
            updated = False
            if kind == 7:
                # NIP-25 + EMOJI-TALLY (audit t_f330cafe item 3): bucket the
                # reaction content at the metrics layer so emoji — which
                # outnumber plain '+' likes in the wild (710 vs 678 in the
                # 24h probe) — no longer hide inside the heart count.
                # like bucket ('', '+', free text) increments; a retraction
                # ('-') decrements when the count can take it (#129 rebase-port
                # collision #126 skip x #129 decrement: with the per-author
                # DB-seeded base from engagement_tallies_for_events,
                # decrementing is the consistent live semantics — a like
                # followed by its own '-' nets to zero, matching the DB tally;
                # a lone '-' floors at 0 — the #126 negative-count guard).
                # Emoji rides the per-emoji 'reactions' tally + the
                # reactions-updated signal instead. Relay re-delivery is
                # already dropped by the seen_events dedup above.
                # Live/DB divergence (documented, same class as #129's floor
                # case): the live path only increments emoji buckets —
                # per-author netting (latest wins) is resolved by
                # engagement_tallies_for_events in the seeded path, which
                # remains the source of truth for durable cards.
                bucket = gnostr.nostr_utils.reaction_bucket(ev.get("content"))
                if bucket == "emoji":
                    rx = self.metrics[target].setdefault("reactions", {})
                    em = gnostr.nostr_utils.normalize_reaction_emoji(ev.get("content"))
                    rx[em] = rx.get(em, 0) + 1
                    GLib.idle_add(
                        self.emit, "reactions-updated", target, json.dumps(rx)
                    )
                elif bucket == "dislike":
                    if self.metrics[target]["likes"] > 0:
                        self.metrics[target]["likes"] -= 1
                        updated = True
                else:
                    self.metrics[target]["likes"] += 1
                    updated = True
            elif kind == 6:
                self.metrics[target]["reposts"] += 1
                updated = True
            elif kind in (1, 1111):
                # NIP-22 comments count as replies next to NIP-10 replies
                # (audit item 4). No double-count: a 1111 and a kind-1 reply
                # are distinct events, and relay re-delivery is already
                # dropped by the seen_events dedup above.
                self.metrics[target]["replies"] += 1
                updated = True
            if updated:
                m = self.metrics[target]
                GLib.idle_add(
                    self.emit,
                    "metrics-updated",
                    target,
                    m["likes"],
                    m["reposts"],
                    m["replies"],
                )

        # Update metrics for this event's own ID for likes/reposts
        if kind == 1:
            if eid not in self.metrics:
                self.metrics[eid] = {"likes": 0, "reposts": 0, "replies": 0}

        # gnostr-startup-2: plain events (including the kind-4 rumor row in
        # the events table) go through the batched buffer — ONE
        # executemany+commit per flush window instead of one fsync per event.
        # The DM gateway's gw.save_event below deliberately stays per-event:
        # dm_conversations rollups (unread_count, last_activity, direction)
        # are per-rumor bookkeeping, and DM volume (one poll per minute,
        # limit 50) never contributes to the ingestion storm.
        self._buffer_event(ev)

        # Fire the quote-event signal for EVERY kind so pending quote/naddr
        # cards can populate on arrival. Addressable events (kind 30000-39999)
        # never hit the kind-1 event-received path, so this is their only route.
        GLib.idle_add(self.emit, "quote-event-received", json.dumps(ev))

        # (GNOSTR-AGT: the longform comment/draft/goal capture hook moved
        # earlier in this method — BEFORE the seen_events dedup — so a
        # re-fetched event already seen this session still feeds an open
        # longform fetch; see the hook under the 30023 attribution block.)

        if kind == 0:
            self.db.save_profile(pubkey, ev["content"], ev["created_at"])
            GLib.idle_add(self.emit, "profile-updated", pubkey)

        elif kind == 10011:
            # NIP-39 external identities
            ids = gnostr.profile_nips.parse_external_identities(ev)
            if ids:
                self.db.save_external_identities(pubkey, ids)
                GLib.idle_add(self.emit, "external-identities-updated", pubkey)

        elif kind == 10008:
            # NIP-58 profile badges (ordered a/e pairs)
            badges = gnostr.profile_nips.parse_profile_badges(ev)
            if badges:
                self.db.save_profile_badges(pubkey, badges)
                # P0 fetch gap (spec badges-ux-v1 §Q2): definitions were only
                # ever stored by accident. Pull any coord not yet cached.
                missing = [c for c, _ in badges if not self.db.get_badge_definition(c)]
                if missing:
                    self.fetch_badge_definitions(missing)
                GLib.idle_add(self.emit, "badges-updated", pubkey)

        elif kind == 8:
            # NIP-58 badge award — store the date for 'awarded <date>' (P1)
            self.db.save_badge_award(ev)

        elif kind == 30009:
            # NIP-58 badge definition — store for later image resolution
            self.db.save_badge_definition(ev)
            # Let an open ProfileView re-render its chips without a reload
            d_tag = ""
            for t in ev.get("tags", []):
                if len(t) >= 2 and t[0] == "d":
                    d_tag = t[1]
                    break
            if d_tag:
                GLib.idle_add(
                    self.emit, "badge-definition-updated", f"30009:{pubkey}:{d_tag}"
                )

        elif kind == 10063:
            # NIP-B7: author's Blossom server list (NIPW-P1 read-side media
            # recovery). Forwarded whole; media_resolver parses + caches it.
            GLib.idle_add(self.emit, "blossom-servers-updated", json.dumps(ev))

        elif kind == 38384 or kind == 38386:
            # GNOSTR-REP (Miku proposal P3): addressable reputation feedback
            # — Mostro rating snapshot (38384) or gnostr-native endorsement
            # (38386), `d` = subject pubkey. The house verifier runs inside
            # parse_feedback_event (id recompute + BIP-340, same gate as
            # 9735/39000/39089): a lying relay cannot forge reputation by
            # copying pubkey fields; invalid events drop silently. Kind
            # literal + local import: _handle_event is ast-bound onto fakes
            # without module imports (NIPW-P3-HARDEN inline rule).
            from . import reputation as _rep

            _rep_row = _rep.parse_feedback_event(ev)
            if _rep_row:
                self.db.save_reputation_event(_rep_row)
                GLib.idle_add(self.emit, "reputation-updated", _rep_row["subject"])

        elif kind == 3:
            # PULL reconciliation for ANY author: the newest kind-3 is that
            # author's authoritative contact list — save_contacts replaces
            # that owner's following rows wholesale (the table is
            # owner-keyed, so foreign lists populate their own rows).
            c = gnostr.nostr_utils.extract_followed_pubkeys(ev)
            self.db.save_contacts(pubkey, c)
            # algofeed-v1 §6.3: any author's follow-set change moves the
            # pulse follow-weight and the filtered spam heuristic.
            self.request_rank_sweep()
            if pubkey == self.my_pubkey:
                self._log_relay(f"kind-3 received: {len(c)} follows reconciled")
                # NIP-02 relay hints are DEPRECATED (replaced by NIP-65
                # kind-10002, merged below). Merging the kind-3 content map
                # into our own relay set re-infected the config with dead/
                # junk relays from ancient contact lists on every start —
                # the REQ storm starved profile fetches (stale NIP-05 on
                # every account). Own relay set is now sourced from local
                # config + kind-10002 only.
            GLib.idle_add(self.emit, "contacts-updated", pubkey)

        elif kind == 10000 and pubkey == self.my_pubkey:
            # NIPW1126-P1 list guard: OWN mute list only (Q5 disposition —
            # reading other users' kind-10000 is not part of P1). Highest
            # created_at wins, with OUR lists clock as the floor: a lagging
            # relay's stale copy never overwrites a fresher list, and a truly
            # newer own list (published elsewhere) advances the clock.
            get_ts = getattr(self.db, "get_last_list_ts", None)
            floor = get_ts() if get_ts is not None else 0
            if ev.get("created_at", 0) >= floor:
                try:
                    state = gnostr.nip51.parse_mute_event(ev)
                except Exception:
                    state = None
                if state is not None:
                    self.db.set_mute_state(state)
                    self.db.set_last_list_ts(ev["created_at"])
                    GLib.idle_add(self.emit, "mute-list-updated", self.my_pubkey)

        elif kind == 10000 and self._friend_bridge_on():
            # Mute Carrier Bridge (proposal P3): a FOLLOWED friend's kind-10000
            # as a second carrier (arrives on the per-friend snapshot REQs).
            # The follow set is the ingest gate — a stranger's 10000 landing
            # opportunistically is never ingested. PUBLIC tags only: a friend's
            # private entries are NIP-44-encrypted to the friend, unreadable
            # by design. Replaceable upsert (newest created_at wins) lives in
            # db.set_friend_mute_list.
            follows = self.db.get_following_list(self.my_pubkey or "") or []
            if pubkey in follows:
                rec = gnostr.nip51.parse_friend_mute_list(ev)
                if rec is not None:
                    self.db.set_friend_mute_list(rec)
                    GLib.idle_add(self.emit, "friend-lists-updated", pubkey)

        elif (
            kind == gnostr.nip51.KIND_SUBSCRIBED_MUTE_LISTS
            and pubkey != self.my_pubkey
            and pubkey in getattr(self, "_author_lists_wanted", ())
        ):
            # keyword-filter-v1 §9.2: an author's 10026 landed from the
            # 'add by npub' REQ — subscribe every set it lists, then
            # resolve their content. Deliberately NOT gated on
            # _shield_on(): adding a list is an explicit opt-in (the
            # Settings handler flips the gate itself); the REQ is one-shot
            # so this branch runs once per add.
            coords = gnostr.nip51.parse_subscribed_mute_sets(ev)
            current = list(self.db.get_subscribed_mute_sets())
            added = [c for c in coords if c not in current]
            added = [c for c in added if gnostr.nip51.parse_mute_set_coord(c)]
            if added:
                self.db.set_subscribed_mute_sets(current + added)
                self._resolve_subscribed_sets(added)
            self._author_lists_wanted.discard(pubkey)
            GLib.idle_add(self.emit, "mute-sets-updated", pubkey)

        elif (
            kind == gnostr.nip51.KIND_SUBSCRIBED_MUTE_LISTS
            and pubkey == self.my_pubkey
            and self._shield_on()
        ):
            # Community Shield (proposal P1): OWN kind-10026 landing. The
            # own list is the authority and reconciles wholesale (the
            # kind-3 shape). OUR subscribed-sets clock is the floor: a
            # lagging relay's stale copy never wins over a fresher list.
            # An encrypted content list reads as empty in v1 (graceful
            # contract) — an unreadable list must not wipe local adds; a
            # plain EMPTY list is a real "user cleared subscriptions".
            floor = self.db.get_subscribed_sets_ts()
            if ev.get("created_at", 0) >= floor:
                coords = gnostr.nip51.parse_subscribed_mute_sets(ev)
                if coords or not str(ev.get("content") or "").strip():
                    self.db.set_subscribed_mute_sets(coords)
                self.db.set_subscribed_sets_ts(ev.get("created_at", 0))
                resolved = self.db.get_mute_sets()
                missing = [c for c in coords if c not in resolved]
                if missing:
                    self._resolve_subscribed_sets(missing)
                GLib.idle_add(self.emit, "mute-sets-updated", self.my_pubkey)

        elif kind == gnostr.nip51.KIND_SHAREABLE_MUTE_SETS and self._shield_on():
            # Opportunistic capture (impl decision 2): a 30029 that lands
            # on ANY sub (resolve REQ or quote card) persists iff its
            # coordinate is in the subscribed list — the overlay never
            # ingests mute data the user did not subscribe to. Replaceable
            # upsert (newest created_at wins) lives in db.set_mute_set.
            rec = gnostr.nip51.parse_shareable_mute_set(ev)
            if rec is not None and rec["coord"] in self.db.get_subscribed_mute_sets():
                self.db.set_mute_set(rec)
                GLib.idle_add(self.emit, "mute-sets-updated", rec["coord"])

        elif kind == 10002:
            # NIP-65 ingest (GNOSTR-RELAY-ROLES): parse read/write markers
            # back into roles instead of flattening to bare urls. Own list
            # merges into the local entry model (explicit Import replaces);
            # a peer's list is stored marker-parsed for outbox routing.
            parsed = gnostr.relay_entries.parse_10002_tags(tags)
            if pubkey == self.my_pubkey:
                # GNOSTR-RELAYCFG-R3 (spec relay-config-ordering-truth-v1
                # §4 ingest rule): an own-10002 never changes state on
                # arrival. The manual Import (button) keeps its wholesale
                # replace — explicit user override wins when both are set.
                # Otherwise the event is only a CANDIDATE for the open
                # collect window and state moves exclusively at the settle,
                # through _autosync_reconcile (tombstone / resurrection
                # guard). With no window open the event is dropped: a random
                # stale own-10002 on a live feed sub is not a sync signal
                # (D2 fix — the old additive _merge_relays path is gone).
                if getattr(self, "_import_replace", False):
                    if parsed:
                        self._merge_relays(parsed)
                else:
                    _collect = getattr(self, "_relay_pull_collect", None)
                    if callable(_collect):
                        _collect(ev)
            elif parsed:
                # getattr guard: tier-1 harnesses ast-bind _handle_event onto
                # fakes that predate the peer store.
                _store = getattr(self, "_store_peer_relay_list", None)
                if callable(_store):
                    _store(pubkey, parsed, ev.get("created_at"))
                # GNOSTR-OUTBOX: every observed peer 10002 refreshes the
                # outbox TTL cache and settles open lookups (getattr guard,
                # same rule — fakes predating the outbox methods unchanged).
                _note = getattr(self, "_note_peer_10002_outbox", None)
                if callable(_note):
                    _note(pubkey)

        elif kind == 10050:
            # NIP-17 DM relays: settle any open lookup for this author and
            # refresh the TTL cache so the next send skips the fetch.
            # P3 tag-name tolerance: NIP-17's example uses ["relay", ...]
            # while nostr-tools/NIP-65 convention publish ["r", ...] — parse
            # BOTH (publish stays "r"), or a spec-literal peer's list reads
            # as empty -> false "unreachable".
            nr = [t[1] for t in tags if t[0] in ("r", "relay") and len(t) > 1]
            self._dm_status_event(pubkey, nr)
            self._resolve_dm_relays(pubkey, nr or None)

        elif kind in (1, 1111):
            # Invariant (main.on_event_received hydrates the row via
            # get_event_by_id, thread_view via get_replies): the event must
            # be committed BEFORE the signal fires. _flush_and_emit commits
            # the buffer first, then emits — batching stays intact because
            # the flush drains every event queued so far, not just this one.
            # 1111 rides the same path (audit item 4) so a live NIP-22
            # comment renders in the open thread immediately; the feed stays
            # clean because FeedSource.accepts only admits kind-1 rows.
            GLib.idle_add(
                self._flush_and_emit,
                "event-received",
                eid,
                pubkey,
                ev["content"],
                json.dumps(tags),
            )

        elif kind == 4:
            # NIP-04 DM rumor addressed to us (since-tag). Persist the raw
            # rumor via the DM gateway — save_event rolls up dm_conversations
            # (unread_count, last_activity) using the gateway's bound pubkey —
            # then route the raw rumor through DMService for off-thread
            # decryption. Skeleton/placeholder: the row is visible immediately
            # with the raw payload and resolves to plaintext as the worker
            # finishes.
            gw = getattr(self, "dm_gateway", None)
            if gw is not None:
                try:
                    # Our own echo collides with the plaintext self-copy's id
                    # (PRIMARY KEY) and aborts harmlessly — same no-op path as
                    # relay dedup; the row keeps its plaintext.
                    gw.save_event(ev)
                    peer = ev.get("pubkey") or ""
                    GLib.idle_add(self.emit, "dm-conversations-updated", peer)
                except Exception as e:
                    print(f"❌ DM Gateway save failed: {e}")
            # Never decrypt our own echo: the self-copy already holds the
            # plaintext and update_content would clobber it with ciphertext.
            if (
                getattr(self, "dm_service", None) is not None
                and ev.get("pubkey") != self.my_pubkey
            ):
                self.dm_service.schedule_decrypt(ev)

        elif kind in (13, 1059):
            # NIP-59 gift wrap addressed to us (13 = legacy-era wrap, 1059 =
            # current wrap — the same #p REQ admits both; 14 seals and 4/44
            # sealed-direct rumors ride INSIDE them, never subscribed bare).
            # Unwrap + decrypt off-thread; the worker persists the unwrapped
            # rumor through the DM gateway as a plaintext row, so inbox and
            # thread render the conversation exactly like a native kind-4 —
            # the wrap envelope itself is never surfaced. Unwrap failures are
            # dropped silently on purpose: wraps are signed with one-time
            # keys, so any stranger can push undecryptable garbage addressed
            # to us, and a toast on each one would be a free UI spam vector.
            if getattr(self, "dm_service", None) is not None:

                def _on_unwrap(rumor, error):
                    # Runs on the schedule_unwrap worker thread; the refresh
                    # signal must hop onto the main context. Views re-query
                    # the gateway on it and pick up the already-saved row.
                    if rumor is not None:
                        GLib.idle_add(
                            self.emit,
                            "dm-conversations-updated",
                            rumor.get("pubkey") or "",
                        )

                self.dm_service.schedule_unwrap(ev, callback=_on_unwrap)

    def _merge_relays(self, new_list):
        # Import-from-profile merge (spec §A): entries keep roles/order, new
        # relays append with defaults. An explicit user Import (flag set by
        # fetch_user_relays(replace=True)) replaces the local set instead.
        # The legacy set path stays for fakes that carry no entry model.
        replace = getattr(self, "_import_replace", False)
        self._import_replace = False
        if getattr(self, "relay_entries", None) is not None:
            self.import_relays_from_profile(new_list, replace=replace)
            return
        changed = False
        for item in gnostr.relay_entries.coerce_items(new_list):
            r = item["url"]
            if r.startswith("ws") and r not in self.relay_urls:
                self.relay_urls.add(r)
                self.add_relay_connection(r)
                changed = True
        if changed:
            self.save_config()
            GLib.idle_add(self.emit, "relay-list-updated")

    def _store_peer_relay_list(self, pubkey, entries, created_at):
        """Peer kind-10002 storage (NIP-65 outbox groundwork): keep the
        marker-parsed url->roles map of the NEWEST announced list. The
        outbox card reads it through get_peer_relay_roles()."""
        store = getattr(self, "_peer_relay_roles", None)
        if not isinstance(store, dict):
            store = {}
            self._peer_relay_roles = store
        prev = store.get(pubkey)
        if isinstance(prev, dict) and (prev.get("created_at") or 0) > (created_at or 0):
            return
        store[pubkey] = {
            "created_at": created_at,
            "roles": {e["url"]: list(e.get("roles") or []) for e in entries},
        }

    def get_peer_relay_roles(self, pubkey):
        """url -> roles announced by `pubkey` in its newest kind-10002, or
        None when no parsed list has been seen for that peer."""
        entry = getattr(self, "_peer_relay_roles", {}).get(pubkey)
        if not isinstance(entry, dict):
            return None
        roles = entry.get("roles")
        return dict(roles) if isinstance(roles, dict) and roles else None

    # --- GNOSTR-OUTBOX: NIP-65 outbox read model ----------------------------

    def outbox_enabled(self):
        """NIP-65 outbox read mode toggle (GSettings `outbox-mode`, default
        OFF). OFF = flat mode: every read REQ goes to the read-role set —
        byte-for-byte the pre-outbox behavior (house flag-off rule)."""
        try:
            return bool(gnostr.outbox.outbox_get("outbox-mode"))
        except Exception:
            return False

    def resolve_outbox(self, pubkey, callback):
        """Resolve an author's NIP-65 write relays without blocking the caller.

        Fresh TTL cache -> callback on the next idle tick. Open lookup ->
        join its waiter list. A marker-parsed 10002 already observed for
        this peer short-circuits the network entirely. Otherwise fire a
        one-shot kind-10002 REQ at the read relays AND the fallback NIP-65
        indexers (connected on demand, closed again when the last lookup
        settles), armed with the 5 s resolve budget: relays without the
        event answer only with EOSE, so the timeout IS the 'no 10002'
        signal (callback gets None -> caller uses the general read set).
        Same TTL/waiter/timeout pattern as resolve_dm_relays (kind 10050).
        """
        ob = gnostr.outbox
        cached = gnostr.outbox.outbox_cache_get(self._outbox_cache, pubkey)
        if cached is not None:
            GLib.idle_add(callback, cached)
            return
        waiters = self._outbox_waiters.get(pubkey)
        if waiters is not None:
            waiters.append(callback)
            return
        roles = self.get_peer_relay_roles(pubkey)
        if roles:
            urls = ob.write_relays_from_roles(roles)
            if urls:
                ob.outbox_cache_put(self._outbox_cache, pubkey, urls)
                GLib.idle_add(callback, urls)
                return
        self._outbox_waiters[pubkey] = [callback]
        self._outbox_inflight += 1
        filt = {"kinds": [10002], "authors": [pubkey], "limit": 1}
        sub_id = f"outbox_{pubkey[:8]}"
        self.request_once(sub_id, filt)
        for url in ob.FALLBACK_INDEXERS:
            if url not in self.active_relays:
                self.add_relay_connection(url)
                self._outbox_transient.add(url)
            r = self.active_relays.get(url)
            if r is not None:
                r.request_once(sub_id, filt)
        try:
            GLib.timeout_add(ob.OUTBOX_TIMEOUT_MS, self._outbox_timeout, pubkey)
        except Exception:
            # No main loop to arm the timeout on (headless): the lookup can
            # still resolve via _handle_event; tests drive the timeout
            # directly, same as the 10050 lookup.
            pass

    def _outbox_timeout(self, pubkey):
        """Timeout tick: an unresolved lookup means no 10002 inside the
        resolve budget — settle with None (general read set fallback). A
        lookup the ingest already settled is a no-op (idempotent settle)."""
        if pubkey in self._outbox_waiters:
            self._settle_outbox(pubkey, None)
        return False  # one-shot

    def _settle_outbox(self, pubkey, urls):
        """Settle an open kind-10002 lookup (write-relay list, or None).
        Only the first settle of a lookup does anything — the ingest hook
        and the timeout race, and the loser must not double-decrement the
        in-flight count (that would close shared indexers while another
        lookup is still open). Positives cache with TTL; negatives are
        never cached (a peer can add a 10002 at any time). When the last
        in-flight lookup settles, indexers connected only for outbox
        resolution are closed again — transient sockets never linger on
        the Librem 5."""
        waiters = self._outbox_waiters.pop(pubkey, None)
        if waiters is None:
            return
        gnostr.outbox.outbox_cache_put(self._outbox_cache, pubkey, urls)
        self._outbox_inflight = max(0, self._outbox_inflight - 1)
        if self._outbox_inflight == 0 and self._outbox_transient:
            for url in list(self._outbox_transient):
                r = self.active_relays.pop(url, None)
                if r is not None:
                    r.close()
            self._outbox_transient.clear()
        for cb in waiters:
            GLib.idle_add(cb, list(urls) if urls else None)

    def _note_peer_10002_outbox(self, pubkey):
        """Called from _handle_event after a peer 10002 is stored: refresh
        the outbox TTL cache from the marker-parsed list and settle any
        open lookup for that author. A read-markers-only list refreshes
        nothing (no write relays = general read set stands)."""
        roles = self.get_peer_relay_roles(pubkey)
        if not roles:
            return
        urls = gnostr.outbox.write_relays_from_roles(roles)
        if not urls:
            return
        gnostr.outbox.outbox_cache_put(self._outbox_cache, pubkey, urls)
        if pubkey in getattr(self, "_outbox_waiters", {}):
            self._settle_outbox(pubkey, urls)

    def warm_outbox(self, pubkeys, chunk=50):
        """Fire-and-forget batch kind-10002 REQs (<=50 authors per REQ, the
        fetch_dm_relay_status batching) so the next feed refresh or profile
        visit resolves from cache. Arrivals refresh the cache through the
        kind-10002 ingest hook; no waiters, no timeout, no indexers (this
        is a warm-up, not a lookup)."""
        pubkeys = [p for p in dict.fromkeys(pubkeys or []) if p]
        for i in range(0, len(pubkeys), chunk):
            batch = pubkeys[i : i + chunk]
            self.request_once(
                nip01_sub_id(f"outboxw_{i // chunk}"),
                {"kinds": [10002], "authors": batch, "limit": len(batch)},
            )

    def subscribe_following(self, contacts, limit=50):
        """Following-feed REQ (main.switch_feed entry point).

        Outbox OFF (the default): one authors filter to every read relay —
        byte-for-byte the previous flat behavior. Outbox ON: authors are
        bucketed onto their resolved write relays under a hard socket
        budget (top relays by author frequency; the general read set is
        always inside the budget and carries every unresolved author), so
        a 300-author follow list cannot explode to 100 sockets on the
        Librem 5. Unknown authors are warmed in batches for the next
        refresh; the plan never waits on resolution (a cold cache simply
        rides the general read set)."""
        authors = [a for a in (contacts or [])[:300] if a]
        if not authors:
            return
        flat_filter = {"kinds": [1], "authors": authors, "limit": limit}
        if not self.outbox_enabled():
            self.subscribe("sub_following", flat_filter)
            return
        resolved = {}
        for pk in authors:
            hit = gnostr.outbox.outbox_cache_get(self._outbox_cache, pk)
            if hit is not None:
                resolved[pk] = hit
        plan = gnostr.outbox.plan_follow_fanout(
            authors,
            resolved,
            list(self._read_relays().keys()),
            gnostr.outbox.FOLLOW_FANOUT_CAP,
        )
        if not plan:
            self.subscribe("sub_following", flat_filter)
            return
        for url, subset in plan.items():
            if url not in self.active_relays:
                self.add_relay_connection(url)
            r = self.active_relays.get(url)
            if r is not None:
                r.subscribe(
                    "sub_following",
                    {"kinds": [1], "authors": subset, "limit": limit},
                )
        self.warm_outbox([pk for pk in authors if pk not in resolved])

    def set_dm_gateway(self, gateway):
        """Inject a pre-built DM gateway (tests wire their own on an isolated
        DB). The gateway must be bound to our pubkey so save_event can tell
        inbound from outbound rumors when rolling up the conversation row."""
        self.dm_gateway = gateway

    def _ensure_dm_service(self):
        """Lazily build the DM service + gateway on first kind-4 rumor.

        Production callers (main.py) can inject `self.dm_gateway` ahead of time
        to skip re-creation; headless/real-runtime paths create it here. The
        gateway is bound to our pubkey so inbound/outbound rumors are told
        apart when rolling up the conversation row.
        """
        if getattr(self, "dm_service", None) is not None:
            # Re-login with a different key: the cached service holds the OLD
            # privkey, which would encrypt/decrypt every DM wrong. Drop and
            # rebuild when the loaded key changed.
            svc = self.dm_service
            want = bytes.fromhex(self.my_privkey) if self.my_privkey else None
            if want is not None and getattr(svc, "_our_privkey", None) != want:
                self.dm_service = None
            else:
                return
        gw = getattr(self, "dm_gateway", None)
        if gw is None:
            from gnostr.gateway.dm_gateway import SQLiteDMGateway

            gw = SQLiteDMGateway()
            self.dm_gateway = gw
        # Bind the gateway to our pubkey so save_event can tell inbound from
        # outbound rumors when rolling up the conversation row. bind_account
        # also detects ACCOUNT SWITCH (persisted bound pubkey) and wipes the
        # shared DB first — user B must never see user A's decrypted DMs.
        if getattr(gw, "_our_pubkey_override", "") != self.my_pubkey:
            try:
                if hasattr(gw, "bind_account"):
                    gw.bind_account(self.my_pubkey or "")
                else:
                    gw.set_our_pubkey(self.my_pubkey or "")
            except Exception:
                pass
        from gnostr.service.dm_service import DMService

        self.dm_service = DMService(gateway=gw, our_privkey=self.my_privkey)

    def subscribe_dm(self):
        """Subscribe to kind-4 DM rumors + kind-13/1059 gift wraps addressed
        to us (since-tag). The extra kinds ride the SAME #p REQ — no added
        relay traffic; gift-wrapped DMs (NIP-59) surface as normal
        conversations via the DMService unwrap path."""
        if not self.my_pubkey:
            print("⚠️ DM subscription skipped: no pubkey")
            return
        self.subscribe(
            "dm_sub", {"kinds": [4, 13, 1059], "#p": [self.my_pubkey], "limit": 50}
        )

    def ensure_dm(self):
        """Public hook for the app: build DM gateway + service at login (not
        lazily on first rumor) so the UI can connect to dm-decrypted before
        any DM arrives, and open the DM subscription. Idempotent.

        Also maintains our OWN kind-10050 (spec step 4): default content is
        1-2 of the user's write relays; the settings UI is later scope."""
        self._ensure_dm_service()
        if self.my_pubkey:
            self.subscribe_dm()
            self.publish_dm_relay_list()
            self.start_dm_poll()

    def start_dm_poll(self):
        """Periodic kind-4 freshness poll (DM-UX). Opening any other feed
        CLOSEs dm_sub — RelayConnection.subscribe closes the previous sub_id
        when a different one opens — so without this a new DM only surfaces
        on a manual refresh. One snapshot REQ per relay per DM_POLL_INTERVAL
        (~1/min) is two orders of magnitude under relay REQ rate limits.
        Idempotent: re-starting replaces the old timer."""
        self.stop_dm_poll()
        if not self.my_pubkey:
            return
        self._dm_poll_source = GLib.timeout_add(
            DM_POLL_INTERVAL * 1000, self._dm_poll_tick
        )

    def stop_dm_poll(self):
        if getattr(self, "_dm_poll_source", None) is not None:
            try:
                GLib.source_remove(self._dm_poll_source)
            except Exception:
                pass
            self._dm_poll_source = None

    def _dm_poll_tick(self):
        """One poll REQ: kind-4 rumors + kind-13/1059 gift wraps addressed to
        us over a window of interval+slack (relays carry created_at clock
        skew; the overlap is absorbed by seen_events dedup in _handle_event).
        Snapshot REQ: auto-closes on EOSE, never replays on reconnect, never
        disturbs a live dm_sub. Returns True to keep the timer; False
        self-removes on logout (pubkey gone)."""
        if not self.my_pubkey:
            self._dm_poll_source = None
            return False
        try:
            since = int(time.time()) - DM_POLL_INTERVAL - DM_POLL_SINCE_SLACK
            self._dm_poll_seq = getattr(self, "_dm_poll_seq", 0) + 1
            # Unique sub_id per tick: REQ_DEDUP_WINDOW keys on sub_id, and a
            # repeated id would silently swallow the tick.
            self.request_once(
                f"dm_poll_{self._dm_poll_seq}",
                {
                    "kinds": [4, 13, 1059],
                    "#p": [self.my_pubkey],
                    "since": since,
                    "limit": 50,
                },
            )
        except Exception:
            pass  # a missed tick is fine; the next one is a minute away
        return True

    def publish_dm(self, peer_pubkey, plaintext, extra_tags=None):
        """Encrypt + publish a DM to `peer_pubkey`. Returns the signed rumor
        dict (its id keys the UI's optimistic bubble) or None on failure.

        Wire: NIP-44 v2 ciphertext riding the kind-4 rumor skeleton the client
        already subscribes to (NIP-59 gift-wrap envelope is follow-up scope,
        per issue #19). The rumor is persisted through the DM gateway as our
        self-copy BEFORE publishing, so the sender's thread shows it even if
        no relay ever echoes it back. OK-ack tracking uses the rumor id — the
        publish-result signal resolves the optimistic bubble.

        Relay targeting (spec 'Relay targeting' step 3): the rumor is published
        ONLY to the recipient's kind-10050 DM relays, resolved asynchronously —
        Send never blocks the GTK main loop. If the peer has no 10050 the
        publish is aborted and `dm-unreachable` is emitted (MainWindow toasts).
        """
        if not self.my_privkey or not self.my_pubkey:
            print("❌ DM send failed: no keys loaded")
            return None
        if not self._dm_initiation_allowed(peer_pubkey):
            # P5 hard-stop: refuse before the self-copy is saved, so a
            # refused initiation never creates a phantom conversation row.
            return None
        self._ensure_dm_service()
        try:
            ciphertext = self.dm_service.encrypt(plaintext, peer_pubkey)
        except Exception as e:
            print(f"❌ DM encrypt failed: {e}")
            return None
        event = gnostr.nostr_utils.build_event(
            self.my_pubkey,
            4,
            ciphertext,
            [["p", peer_pubkey]] + (extra_tags or []),
        )
        signed = gnostr.nostr_utils.sign_event(event, self.my_privkey)
        if not signed:
            return None
        gw = getattr(self, "dm_gateway", None)
        if gw is not None:
            try:
                # Self-copy stores PLAINTEXT, not the wire ciphertext: the
                # thread/inbox read straight from dm_messages and nothing
                # ever re-decrypts our own rows (no relay echo on targeted
                # publishes). The published event keeps the ciphertext.
                gw.save_event({**signed, "content": plaintext})
                # publish_dm runs on the UI thread (composer action), so the
                # inbox refresh can emit directly — no idle_add hop needed.
                self.emit("dm-conversations-updated", peer_pubkey)
            except Exception as e:
                print(f"❌ DM Gateway save (outbound) failed: {e}")
        self._publish_dm_targeted(peer_pubkey, signed)
        return signed

    def _publish_dm_targeted(self, peer_pubkey, event):
        """Publish a signed DM rumor per spec §A routing:
        dm-role relays first (list order = priority); else the existing
        NIP-17 peer-10050 targeting (async, never blocks the UI thread);
        if the peer has no 10050, fall back to write-role relays. With no
        entry model at all (legacy state) the peer-targeting flow — including
        the dm-unreachable abort — is unchanged (acceptance criterion 3)."""
        entries = getattr(self, "relay_entries", None)
        dm_urls = gnostr.relay_entries.urls_for_role(entries, "dm") if entries else []
        if dm_urls:
            # Explicit user intent: DMs only through dm-role relays.
            sent = self.publish_to_relays(event, dm_urls)
            self._track_publish(event, "DM", sent_urls=sent, candidates=dm_urls)
            return

        def _deliver(relays):
            if relays:
                sent = self.publish_to_relays(event, relays)
                # DM-3: retry candidates are the peer's 10050 relays — a
                # rejection on one retries the untried ones (connecting them
                # on demand), and only a full round of rejections settles the
                # publish as failed.
                self._track_publish(event, "DM", sent_urls=sent, candidates=relays)
                return
            write_urls = (
                gnostr.relay_entries.urls_for_role(entries, "write") if entries else []
            )
            if write_urls:
                # Spec chain last resort: peer has no 10050 -> write relays.
                self._log_relay(
                    f"DM {event['id'][:8]}: {peer_pubkey[:8]} has no "
                    "kind-10050 — falling back to write relays"
                )
                sent = self.publish_to_relays(event, write_urls)
                self._track_publish(event, "DM", sent_urls=sent, candidates=write_urls)
                return
            self._log_relay(
                f"DM {event['id'][:8]} aborted: {peer_pubkey[:8]} has no kind-10050"
            )
            GLib.idle_add(self.emit, "dm-unreachable", peer_pubkey, event["id"])

        self.resolve_dm_relays(peer_pubkey, _deliver)

    def resolve_dm_relays(self, peer_pubkey, callback):
        """Resolve a peer's kind-10050 DM relays without blocking the caller.

        Fresh TTL cache -> callback on the next idle tick. Open lookup -> join
        its waiter list. Otherwise fire a one-shot REQ for the peer's kind-10050
        and arm a timeout: relays without the event answer only with EOSE, so
        the timeout IS the 'no 10050' signal (callback gets None). Same TTL
        pattern as fetch_external_identities (kind 10011).
        """
        cached = self.dm_relay_cache.get(peer_pubkey)
        if cached is not None and (time.time() - cached[0]) < DM_RELAY_TTL:
            GLib.idle_add(callback, cached[1])
            return
        waiters = self._dm_relay_waiters.get(peer_pubkey)
        if waiters is not None:
            waiters.append(callback)
            return
        self._dm_relay_waiters[peer_pubkey] = [callback]
        self.request_once(
            f"dmrelays_{peer_pubkey[:8]}",
            {"kinds": [10050], "authors": [peer_pubkey], "limit": 1},
        )
        try:
            GLib.timeout_add(DM_RELAY_TIMEOUT_MS, self._dm_relay_timeout, peer_pubkey)
        except Exception:
            # No main loop to arm the timeout on (headless): the lookup can
            # still resolve via _handle_event; tests drive the timeout directly.
            pass

    def _dm_relay_timeout(self, peer_pubkey):
        """Timeout tick: an unresolved lookup means the peer has no 10050."""
        self._resolve_dm_relays(peer_pubkey, None)
        return False  # one-shot

    def _resolve_dm_relays(self, peer_pubkey, relays):
        """Settle an open 10050 lookup (relays list, or None for unreachable).
        Positive results are cached with TTL; negative results are not, so a
        peer who later sets a 10050 becomes reachable without waiting."""
        if relays:
            self.dm_relay_cache[peer_pubkey] = (time.time(), relays)
        waiters = self._dm_relay_waiters.pop(peer_pubkey, [])
        for cb in waiters:
            GLib.idle_add(cb, relays if relays else None)

    def probe_dm_reachability(self, peer_pubkey, callback):
        """P1: public tri-state reachability probe (spec Phase P).

        Thin wrapper over resolve_dm_relays — SAME cache, waiter list and 5 s
        timeout; deliberately no second cache. callback(peer_pk, relays):
        relays non-empty -> reachable (has a 10050); relays None -> no 10050
        (timeout-as-negative). While the lookup is in flight the callback has
        not fired yet — that is the third state; callers render 'unknown'.

        Caveats for the UI (spec P1): 10050-present != deliverable (auth
        relays may drop gift wraps), and negatives are never cached, so a
        stale 'unreachable' badge must never block Send — `dm-unreachable`
        remains the authoritative mid-send failure signal.
        """
        self.resolve_dm_relays(
            peer_pubkey, lambda relays: callback(peer_pubkey, relays)
        )

    # --- P4: batch DM-capability probe (spec Phase P) ---

    def fetch_dm_relay_status(self, pubkeys, callback):
        """P4: batch kind-10050 presence probe (spec Phase P).

        Chunked <=50-author REQs ({"kinds":[10050],"authors":chunk,
        "limit":len}) via request_once on every connected relay; settle on
        EOSE-from-all-relays OR timeout (kind 10050 is replaceable — one
        event per author per relay, so absence across all relays after EOSE
        is the negative). callback(status_map) fires once with
        {pubkey: [relays]} for PRESENT peers only; positives are fed into the
        same dm_relay_cache (TTL 3600) so the first DM to a probed follower
        skips the lookup. Absent peers are unknown, never cached — no
        persisted capability cache (goes stale against peers editing 10050).
        """
        pubkeys = [p for p in dict.fromkeys(pubkeys or []) if p]
        if not pubkeys:
            GLib.idle_add(callback, {})
            return
        chunks = [
            pubkeys[i : i + DM_STATUS_BATCH]
            for i in range(0, len(pubkeys), DM_STATUS_BATCH)
        ]
        shared = {"results": {}, "pending": len(chunks)}
        relay_count = len(self.active_relays)
        for chunk in chunks:
            self._dm_status_seq += 1
            token = f"dmstatus_{self._dm_status_seq}_{int(time.time() * 1000)}"
            sub_id = f"dmstatus_{self._dm_status_seq}"
            self._dm_status_batches[token] = {
                "sub_id": sub_id,
                "authors": set(chunk),
                "shared": shared,
                "callback": callback,
                "seen": set(),
                "relay_count": relay_count,
                "settled": False,
            }
            self._dm_status_by_sub[sub_id] = token
            self.request_once(
                sub_id,
                {"kinds": [10050], "authors": chunk, "limit": len(chunk)},
            )
            try:
                GLib.timeout_add(DM_STATUS_TIMEOUT_MS, self._dm_status_timeout, token)
            except Exception:
                # No main loop to arm the timeout on (headless): tests drive
                # the tick / EOSE fan-in directly, same as the 10050 lookup.
                pass
        if relay_count == 0:
            # Nothing connected: settle everything now as unknown rather than
            # waiting out a timeout for relays that will never answer.
            for token in list(self._dm_status_batches):
                self._settle_dm_status_batch(token)

    def _dm_status_timeout(self, token):
        batch = self._dm_status_batches.get(token)
        if batch is not None:
            self._settle_dm_status_batch(token)
        return False  # one-shot

    # --- NIPW P1 longform (spec nipw2026-11-longform-v1) --------------------
    #
    # Opt-in article section + one-shot comment/draft fetches. Nothing here
    # ever touches the main kind-1 feed subs (agentic-flood posture): 30023
    # only ever arrives on a dedicated `longform_articles` sub that the UI
    # opens when the article section is on screen, and comment/draft REQs
    # are snapshot one-shots (request_once auto-CLOSEs at EOSE).
    #
    # Fetch protocol (house fan-in, mirrors request_backfill/dm_status):
    # primary REQ [#E + #A filters, live-verified 4/4 relays 2026-11-23] ->
    # all read-relays EOSE'd AND zero matching comments -> fallback REQ
    # [authors=[article author] + broad recent-1111 window] whose matching
    # runs 100% client-side via longform.comment_matches (the spec's K-tag
    # fallback; #K proven relay-unsupported, see longform.py docstring).
    # Settle = once per fetch (EOSE fan-in OR the timeout OR relay-less),
    # callback on the main context.

    LONGFORM_FETCH_TIMEOUT_MS = 12000

    def open_article_section(self, limit=gnostr_longform.ARTICLE_FEED_LIMIT):
        """Open the opt-in 30023 live section sub on read-role relays.
        exclusive=False: this coexists with the main feed sub on the same
        relay (the relay's single-sub slot exists only for the feed's
        rotating queries — see NostrRelay.subscribe). Idempotent re-open
        re-REQs the same sub_id with the new limit."""
        sub_id = gnostr_longform.article_sub_id()
        filt = gnostr_longform.article_feed_filter(limit)
        for url, r in self._read_relays().items():
            r.subscribe(sub_id, filt, exclusive=False)
            self._longform_section_subs.add(sub_id)

    def close_article_section(self):
        """CLOSE the opt-in 30023 sub on every read relay that opened it
        (house per-relay shape, see close_sub_on_relay)."""
        for sub_id in list(self._longform_section_subs):
            for url, r in self._read_relays().items():
                r.close_sub(sub_id)
        self._longform_section_subs.clear()

    def probe_article_evidence(self, authors, callback):
        """Articles-row reveal probe (fix 2026-12-29): the DB-evidence gate
        can never open on a fresh install because 30023s only arrive through
        the section sub, which requires the row to be visible first. One
        bounded one-shot REQ settles it: the newest 1 article (30023) from
        any followed author within the last 90 days, read-role relays only.
        Fires callback(True) once on the first hit via the per-sub collector
        (watch_sub self-cleans at EOSE); no hit -> no callback (the reveal is
        one-way and the caller arms the probe once per login).
        """
        authors = [a for a in (authors or []) if a][:300]
        if not authors:
            return
        sub_id = nip01_sub_id("artprobe-" + os.urandom(8).hex())
        fired = []

        def _hit(ev):
            if not fired:
                fired.append(ev)
                GLib.idle_add(callback, True)

        # watch_sub lives on NostrRelay, NOT on the client — register the
        # collector on every read relay that will carry the REQ (mirrors the
        # getattr(r, "watch_sub") pattern in the search fan-out). Calling
        # self.watch_sub here raised AttributeError into the caller's guard
        # and the probe silently never fired (live miss 2026-12-30, blade17:
        # fresh DB -> DB gate closed -> probe was the only reveal path).
        for r in self._read_relays().values():
            r.watch_sub(sub_id, _hit)
        since = int(time.time()) - 90 * 86400
        self.request_once(
            sub_id, [{"kinds": [30023], "authors": authors, "limit": 1,
                      "since": since}]
        )

    # Opt-in goals section (NIP-75 kind 9041, nipw2026-11-zap-goals-v1).
    # Same posture as the article section above: its own live REQ, never a
    # broadening of the kind-1 feed subs (agentic-flood posture). The
    # filter is the spec's exact shape {"kinds":[9041],"authors":[followed
    # ...],"limit":N} — the caller (GoalsPage/main) supplies the followed
    # authors so the client stays state-free about the social graph.

    def open_goal_section(self, authors, limit=gnostr_goals.GOAL_FEED_LIMIT):
        """Open the opt-in 9041 live section sub on read-role relays.
        Idempotent re-open re-REQs the same sub_id with the new authors/
        limit (house shape, mirrors open_article_section). No followed
        authors -> no REQ (empty-section posture)."""
        authors = [a for a in (authors or []) if a]
        if not authors:
            return
        sub_id = gnostr_goals.goal_sub_id()
        filt = gnostr_goals.goal_feed_filter(authors, limit)
        for url, r in self._read_relays().items():
            r.subscribe(sub_id, filt, exclusive=False)
            self._goal_section_subs.add(sub_id)

    def close_goal_section(self):
        """CLOSE the opt-in 9041 sub on every read relay that opened it."""
        for sub_id in list(self._goal_section_subs):
            for url, r in self._read_relays().items():
                r.close_sub(sub_id)
        self._goal_section_subs.clear()

    def _note_article_relay(self, article_id, relay_url):
        """Arrival evidence: this relay hosts the 30023 (called from
        _handle_event per relay, before dedup). getattr-guarded: house
        fakes ast-bind this method without the store dict."""
        store = getattr(self, "_longform_article_relays", None)
        if store is not None:
            store.setdefault(article_id, set()).add(relay_url)

    def comment_target_relays(self, article_id=""):
        """Publish targets for a 1111 (card C3: 'the article's known relays
        + defaults'): relays proven to carry the article or its comments
        (_longform_article_relays) ∪ the configured write-role relays —
        the user's own default publish set."""
        known = set(
            (getattr(self, "_longform_article_relays", None) or {}).get(article_id, ())
        )
        wr = getattr(self, "_write_relays", None)
        if wr is not None:
            try:
                defaults = set(wr().keys())
            except (AttributeError, TypeError):
                defaults = set()
        else:
            defaults = set(getattr(self, "relay_urls", None) or set())
        return known | defaults

    def draft_target_relays(self, wrap_id=""):
        """Publish/delete targets for a draft wrap (card C4): relays proven
        to host the wrap (31234/30024 fetch hits, _longform_draft_relays) ∪
        the configured write-role relays. Drafts are private events on the
        user's own relays: the union means a publish supersede / delete
        reaches wherever the wrap actually lives AND the user's default write
        set, without spraying plain read relays that never carried it."""
        known = set(
            (getattr(self, "_longform_draft_relays", None) or {}).get(wrap_id, ())
        )
        wr = getattr(self, "_write_relays", None)
        if wr is not None:
            try:
                defaults = set(wr().keys())
            except (AttributeError, TypeError):
                defaults = set()
        else:
            defaults = set(getattr(self, "relay_urls", None) or set())
        return known | defaults

    def publish_draft_article(self, event, wrap_id=""):
        """Draft-publish flow (NIPW1123-P1-C4), signed-then-gated exactly
        like publish_article_comment: the UI hands an unsigned 30023 rebuilt
        from the draft (longform.build_article_from_draft), this signs it
        ONCE through the active backend (local inline / Bunker on worker),
        fans it to draft_target_relays, and — only after the article was
        accepted — supersedes the draft with a signed kind-5 deletion of the
        wrap (longform.py semantics: the wrap leaves every read path; a
        failed publish keeps the draft intact). Returns False only when
        nothing could be dispatched. The UI never signs."""
        targets = self.draft_target_relays(wrap_id)
        if not targets:
            return False
        backend = getattr(self, "signer", None)
        if backend is not None and not getattr(backend, "is_local", True):

            def _worker():
                try:
                    signed = backend.sign_event(event)
                except Exception as e:
                    print(f"❌ bunker draft signing failed: {e}")
                    return
                if not signed:
                    return
                if self._publish_comment_targets(signed, targets, "Draft article"):
                    self._persist_published_article(signed)
                    self._supersede_draft(wrap_id, signed, backend=backend)

            threading.Thread(target=_worker, daemon=True).start()
            return True
        signed = self._sign(event)
        if not signed:
            return False
        ok = self._publish_comment_targets(signed, targets, "Draft article")
        if ok:
            self._persist_published_article(signed)
            self._supersede_draft(wrap_id, signed)
        return ok

    def _persist_published_article(self, signed):
        """§5.4 precondition (lfcompose-v1): the compose-window collision
        check reads the LOCAL db (db.get_event_by_a), but 30023s only reach
        the db through the opt-in Articles section sub — an article
        published moments ago would be invisible to the check and an
        accidental overwrite would sail through unconfirmed. Persist the
        accepted article immediately (Database.save_event takes the DB
        lock, so the Bunker worker thread is safe). Non-fatal: the article
        is already out even if the local write fails."""
        db = getattr(self, "db", None)
        if db is None:
            return
        try:
            db.save_event(signed)
        except Exception:
            pass

    def save_draft(self, event, old_wrap_id=""):
        """LFCompose v1 S2 (spec lfcompose-v1 §4): persist an unsigned draft
        wrap (longform.build_draft_wrap output, kind 31234). Mirrors
        publish_draft_article exactly: refuse if no signer (_sign returns
        None without a local key and no backend), sign ONCE (local inline /
        Bunker on a worker thread), fan to draft_target_relays(old_wrap_id)
        (∪ write-role when empty), and after acceptance supersede the
        previous wrap — chaining fires ONLY when old_wrap_id is given, so a
        first save never dispatches a kind-5. Returns False iff nothing was
        dispatched (caller keeps the text; §2.5 nothing is ever lost)."""
        targets = self.draft_target_relays(old_wrap_id)
        if not targets:
            return False
        backend = getattr(self, "signer", None)
        if backend is not None and not getattr(backend, "is_local", True):
            # Bunker: sign + publish off the UI thread (see above).
            def _worker():
                try:
                    signed = backend.sign_event(event)
                except Exception as e:
                    print(f"❌ bunker draft-wrap signing failed: {e}")
                    return
                if not signed:
                    return
                if self._publish_comment_targets(signed, targets, "Draft wrap"):
                    if old_wrap_id:
                        self._supersede_draft(old_wrap_id, signed, backend=backend)

            threading.Thread(target=_worker, daemon=True).start()
            return True
        signed = self._sign(event)
        if not signed:
            return False
        ok = self._publish_comment_targets(signed, targets, "Draft wrap")
        if ok and old_wrap_id:
            self._supersede_draft(old_wrap_id, signed)
        return ok

    def _supersede_draft(self, wrap_id, signed_article, backend=None):
        """Post-publish draft removal (card C4 'removes or supersedes'):
        sign a kind-5 deletion targeting the wrap and fan it to the same
        target set. Signing failure or an unusable wrap id is non-fatal —
        the article is already out; the draft row simply survives to be
        retried via the explicit delete action."""
        deletion = gnostr_longform.build_draft_deletion(
            wrap_id, signed_article.get("pubkey") or ""
        )
        if deletion is None:
            return
        if backend is not None:
            try:
                signed_del = backend.sign_event(deletion)
            except Exception:
                return
        else:
            signed_del = self._sign(deletion)
        if signed_del:
            self._publish_comment_targets(
                signed_del, self.draft_target_relays(wrap_id), "Draft deletion"
            )

    def delete_draft(self, wrap_id):
        """Draft delete (card C4): a signed kind-5 deletion event targeting
        the wrap, signed-then-gated (local inline / Bunker on worker), fanned
        to draft_target_relays. Returns True on dispatch accepted (UI then
        removes the row + shows the confirmation toast); False when nothing
        could be dispatched (no targets / signer declined / bad wrap id)."""
        targets = self.draft_target_relays(wrap_id)
        if not targets:
            return False
        template = gnostr_longform.build_draft_deletion(
            wrap_id, getattr(self, "my_pubkey", "") or ""
        )
        if template is None:
            return False
        backend = getattr(self, "signer", None)
        if backend is not None and not getattr(backend, "is_local", True):

            def _worker():
                try:
                    signed = backend.sign_event(template)
                except Exception as e:
                    print(f"❌ bunker draft-deletion signing failed: {e}")
                    return
                if signed:
                    self._publish_comment_targets(signed, targets, "Draft deletion")

            threading.Thread(target=_worker, daemon=True).start()
            return True
        signed = self._sign(template)
        if not signed:
            return False
        return self._publish_comment_targets(signed, targets, "Draft deletion")

    def publish_article_comment(self, event, article_id=""):
        """Comment-post flow (NIPW1123-P1-C3), signed-then-gated like the
        group composer: sign the unsigned 1111 template ONCE through the
        active backend (local backends sign inline; Bunker signs on a
        worker thread — same split as _dispatch_signed), then publish the
        signed event to comment_target_relays, connecting relays on demand
        (publish_to_relay house rule), and register one _track_publish
        entry so the OK-ack + DM-3 retry machinery covers the whole
        candidate set. Returns False only when nothing can be dispatched
        (no targets / local signer declined) — the caller surfaces that."""
        targets = self.comment_target_relays(article_id)
        if not targets:
            return False
        backend = getattr(self, "signer", None)
        if backend is not None and not getattr(backend, "is_local", True):

            def _worker():
                try:
                    signed = backend.sign_event(event)
                except Exception as e:
                    print(f"❌ bunker comment signing failed: {e}")
                    return
                if signed:
                    self._publish_comment_targets(signed, targets)

            threading.Thread(target=_worker, daemon=True).start()
            return True
        signed = self._sign(event)
        if not signed:
            return False
        return self._publish_comment_targets(signed, targets)

    def _publish_comment_targets(self, signed, targets, label="Article comment"):
        sent = set()
        for url in targets:
            if url not in self.active_relays:
                self.add_relay_connection(url)
            r = self.active_relays.get(url)
            if r is not None and r.publish(signed):
                sent.add(url)
        self._track_publish(signed, label, sent_urls=sent, candidates=set(targets))
        self._log_relay(
            f"[lf] EVENT {signed['id'][:8]} {label} sent to "
            f"{len(sent)}/{len(targets)} relay(s)"
        )
        return bool(sent)

    # ----- article funding goals (nipw2026-1210-article-goals-v1) -----

    def fetch_article_goals(self, article, callback):
        """One-shot REQ for goals bound to this article: kind 9041 whose
        a-tag equals the article address ({"kinds":[9041],"#a":[addr]} —
        the spec's tiny per-article filter, one REQ per opened article).
        callback(events, meta) fires exactly once via GLib.idle_add after
        every connected read relay EOSE'd (or after
        LONGFORM_FETCH_TIMEOUT_MS); events are raw dicts newest-first,
        already matched client-side by a-tag. Concurrent calls for the
        same address JOIN the in-flight fetch (relay courtesy).

        No authors-fallback phase (unlike comments): #a indexing was
        live-verified on relay.primal.net 2026-12-10, and a relay that
        accepts-but-ignores the filter is neutralised by the client-side
        a-tag match in _longform_note."""
        address = ""
        if isinstance(article, dict):
            address = gnostr_longform.article_address(article)
        else:
            address = getattr(article, "address", "") or ""
        if not address:
            GLib.idle_add(callback, [], {"fallback_used": False})
            return
        sub_id = gnostr_goals.article_goal_sub_id(address)
        st = self._longform_fetches.get(sub_id)
        if st is not None and not st.get("settled"):
            st["callbacks"].append(callback)
            return
        relays = self._read_relays()
        st = {
            "kind": "goals",
            "address": address,
            "active_sub": sub_id,
            "phase": "primary",
            # longform-fanin-fix: fan-in counts only CONNECTED read relays —
            # a disconnected one never EOSEs and would force the whole fetch
            # to the timeout backstop (live miss 2026-12-31). No attribute
            # (ast fakes) falls back to the old full-set count.
            "relay_count": (
                sum(
                    1
                    for r in relays.values()
                    if getattr(r, "is_connected", False)
                )
                or len(relays)
            ),
            "phase_seen": set(),
            "events": [],
            "event_ids": set(),
            "callbacks": [callback],
            "settled": False,
        }
        self._longform_fetches[sub_id] = st
        if not relays:
            self._settle_longform_fetch(sub_id)
            return
        self._arm_longform_timeout(sub_id)
        self.request_once(sub_id, gnostr_goals.article_goal_filter(address))

    def _goal_write_relays(self):
        """Configured write-role relays (same resolution as
        comment_target_relays' defaults leg)."""
        wr = getattr(self, "_write_relays", None)
        if wr is not None:
            try:
                return set(wr().keys())
            except (AttributeError, TypeError):
                return set()
        return set(getattr(self, "relay_urls", None) or set())

    def publish_article_goal(self, event):
        """Publish an unsigned kind-9041 goal (build with
        goals.build_goal_event). Fan targets: the author's write relays ∪
        the goal's own relays tag (spec), values copied verbatim per house
        rule. Sign-then-gate: nothing unsigned goes on the wire; a bunker
        signs on a worker thread (same split as _dispatch_signed)."""
        goal_relays = []
        for t in event.get("tags") or []:
            if isinstance(t, list) and len(t) >= 2 and t[0] == "relays":
                goal_relays.extend(t[1:])
        targets = self._goal_write_relays()
        for url in goal_relays:
            u = str(url).strip().rstrip("/")
            if u:
                targets.add(u)
        if not targets:
            return False
        label = "Article goal"
        backend = getattr(self, "signer", None)
        if backend is not None and not getattr(backend, "is_local", True):

            def _worker():
                try:
                    signed = backend.sign_event(event)
                except Exception as e:
                    print(f"❌ bunker goal signing failed: {e}")
                    return
                if signed:
                    self._publish_comment_targets(signed, targets, label)

            threading.Thread(target=_worker, daemon=True).start()
            return True
        signed = self._sign(event)
        if not signed:
            return False
        return self._publish_comment_targets(signed, targets, label)

    def delete_article_goal(self, goal_id, goal_relays=()):
        """Delete a goal via kind 5 ["e", goal_id], ["k", "9041"]
        (YakiHonne's exact form), fanned to write relays ∪ goal relays."""
        event = gnostr_goals.build_goal_deletion(goal_id)
        targets = self._goal_write_relays()
        for url in goal_relays or ():
            u = str(url).strip().rstrip("/")
            if u:
                targets.add(u)
        if not targets:
            return False
        label = "Goal deletion"
        backend = getattr(self, "signer", None)
        if backend is not None and not getattr(backend, "is_local", True):

            def _worker():
                try:
                    signed = backend.sign_event(event)
                except Exception as e:
                    print(f"❌ bunker goal-deletion signing failed: {e}")
                    return
                if signed:
                    self._publish_comment_targets(signed, targets, label)

            threading.Thread(target=_worker, daemon=True).start()
            return True
        signed = self._sign(event)
        if not signed:
            return False
        return self._publish_comment_targets(signed, targets, label)

    def fetch_article_comments(self, article, callback):
        """One-shot kind-1111 fetch for one article; callback(events,
        meta) on the main context when all responding relays EOSE'd (or
        after LONGFORM_FETCH_TIMEOUT_MS). `article` is an ArticleCard or a
        raw 30023 event dict. meta = {"fallback_used": bool}.

        Concurrent calls for the same article JOIN the in-flight fetch
        instead of stacking REQs (relay courtesy). Persisted comments the
        caller may already have live in db.get_article_comments(article.id,
        article.address) — the UI merges by event id (house dedup).
        """
        if isinstance(article, dict):
            article_id = article.get("id") or ""
            author_pk = article.get("pubkey") or ""
            address = gnostr_longform.article_address(article)
        else:
            article_id = getattr(article, "id", "") or ""
            author_pk = getattr(article, "pubkey", "") or ""
            address = getattr(article, "address", None)
        if not article_id or not author_pk:
            GLib.idle_add(callback, [], {"fallback_used": False})
            return
        fetches = self._longform_fetches
        for st in fetches.values():
            if (
                st["kind"] == "comments"
                and st["article_id"] == article_id
                and not st.get("settled")
            ):
                st["callbacks"].append(callback)
                return
        relays = self._read_relays()
        sub_id = gnostr_longform.comments_sub_id(article_id)
        st = {
            "kind": "comments",
            "article_id": article_id,
            "address": address,
            "author_pk": author_pk,
            "phase": "primary",
            "active_sub": sub_id,
            # longform-fanin-fix: fan-in counts only CONNECTED read relays —
            # a disconnected one never EOSEs and would force the whole fetch
            # to the timeout backstop (live miss 2026-12-31). No attribute
            # (ast fakes) falls back to the old full-set count.
            "relay_count": (
                sum(
                    1
                    for r in relays.values()
                    if getattr(r, "is_connected", False)
                )
                or len(relays)
            ),
            "phase_seen": set(),
            "events": [],
            "event_ids": set(),
            "callbacks": [callback],
            "settled": False,
        }
        fetches[sub_id] = st
        if not relays:
            self._settle_longform_fetch(sub_id)
            return
        self._arm_longform_timeout(sub_id)
        self.request_once(
            sub_id,
            gnostr_longform.comments_primary_filters(article_id, address),
        )

    def fetch_drafts(self, callback):
        """One-shot NIP-37 read side: {"kinds":[31234],"authors":[self],
        "limit":100} fan-out on read relays; callback(DraftEntry list,
        meta) on the main context at fan-in/timeout. Read-only v1 — no
        composer, no checkpoint replay (kind-1234 stays out of scope).
        Wraps that fail NIP-44 decryption still yield a row
        (wrap_id/target_kind/d known, nevent_id None)."""
        my_pub = getattr(self, "my_pubkey", "") or ""
        if not my_pub:
            GLib.idle_add(callback, [], {"settled_by": "no-key"})
            return
        fetches = self._longform_fetches
        sub_id = gnostr_longform.drafts_sub_id()
        existing = fetches.get(sub_id)
        if existing is not None and not existing.get("settled"):
            existing["callbacks"].append(callback)
            return
        relays = self._read_relays()
        st = {
            "kind": "drafts",
            "author_pk": my_pub,
            "active_sub": sub_id,
            "phase": "primary",
            # longform-fanin-fix: fan-in counts only CONNECTED read relays —
            # a disconnected one never EOSEs and would force the whole fetch
            # to the timeout backstop (live miss 2026-12-31). No attribute
            # (ast fakes) falls back to the old full-set count.
            "relay_count": (
                sum(
                    1
                    for r in relays.values()
                    if getattr(r, "is_connected", False)
                )
                or len(relays)
            ),
            "phase_seen": set(),
            "events": [],
            "event_ids": set(),
            "callbacks": [callback],
            "settled": False,
        }
        fetches[sub_id] = st
        if not relays:
            self._settle_longform_fetch(sub_id)
            return
        self._arm_longform_timeout(sub_id)
        self.request_once(sub_id, gnostr_longform.drafts_filter(my_pub))

    def fetch_articles_by_author(self, pubkey, callback, limit=100):
        """One-shot author read: {"kinds":[30023],"authors":[pubkey],
        "limit":limit} fan-out on read relays; callback(ArticleCard list,
        meta) on the main context at fan-in/timeout — same fan-in shape as
        fetch_drafts. Cards are parsed via longform.parse_article_event and
        collapsed by longform.dedupe_articles (newest edit wins per
        (pubkey, d), newest-first output)."""
        pk = str(pubkey or "").strip().lower()
        if not pk:
            GLib.idle_add(callback, [], {"settled_by": "no-key"})
            return
        fetches = self._longform_fetches
        sub_id = gnostr_longform.author_articles_sub_id(pk)
        existing = fetches.get(sub_id)
        if existing is not None and not existing.get("settled"):
            existing["callbacks"].append(callback)
            return
        relays = self._read_relays()
        st = {
            "kind": "author_articles",
            "author_pk": pk,
            "active_sub": sub_id,
            "phase": "primary",
            # longform-fanin-fix: fan-in counts only CONNECTED read relays —
            # a disconnected one never EOSEs and would force the whole fetch
            # to the timeout backstop (live miss 2026-12-31). No attribute
            # (ast fakes) falls back to the old full-set count.
            "relay_count": (
                sum(
                    1
                    for r in relays.values()
                    if getattr(r, "is_connected", False)
                )
                or len(relays)
            ),
            "phase_seen": set(),
            "events": [],
            "event_ids": set(),
            "callbacks": [callback],
            "settled": False,
        }
        fetches[sub_id] = st
        if not relays:
            self._settle_longform_fetch(sub_id)
            return
        self._arm_longform_timeout(sub_id)
        self.request_once(sub_id, gnostr_longform.author_articles_filter(pk, limit))

    def fetch_articles_tracked(self, pubkeys, callback, limit=100):
        """One-shot merged read for the curated tracked-author list
        (authors = pubkeys); callback(ArticleCard list, meta) on the main
        context at fan-in/timeout. An empty list settles immediately with
        no REQ — an empty authors filter would widen to the whole network."""
        pks = []
        for p in pubkeys or []:
            p = str(p).strip().lower()
            if p and p not in pks:
                pks.append(p)
        if not pks:
            GLib.idle_add(callback, [], {"settled_by": "no-authors"})
            return
        fetches = self._longform_fetches
        sub_id = gnostr_longform.tracked_articles_sub_id()
        existing = fetches.get(sub_id)
        if existing is not None and not existing.get("settled"):
            existing["callbacks"].append(callback)
            return
        relays = self._read_relays()
        st = {
            "kind": "tracked_articles",
            "author_pk": "",
            "authors": set(pks),
            "active_sub": sub_id,
            "phase": "primary",
            # longform-fanin-fix: fan-in counts only CONNECTED read relays —
            # a disconnected one never EOSEs and would force the whole fetch
            # to the timeout backstop (live miss 2026-12-31). No attribute
            # (ast fakes) falls back to the old full-set count.
            "relay_count": (
                sum(
                    1
                    for r in relays.values()
                    if getattr(r, "is_connected", False)
                )
                or len(relays)
            ),
            "phase_seen": set(),
            "events": [],
            "event_ids": set(),
            "callbacks": [callback],
            "settled": False,
        }
        fetches[sub_id] = st
        if not relays:
            self._settle_longform_fetch(sub_id)
            return
        self._arm_longform_timeout(sub_id)
        self.request_once(
            sub_id, gnostr_longform.tracked_articles_filter(pks, limit)
        )

    def _longform_note(self, ev, relay_url=None):
        """Hot path from _handle_event: capture 1111/31234 arrivals into
        any in-flight fetch. Matching is fully client-side so a relay that
        ignores tag filters (or answers the authors-fallback with the
        author's OTHER comments) still lands the right rows — a comment is
        kept only if it actually binds to the fetch's article (uppercase
        root AND lowercase parent refs both count, NIP-26 case discipline),
        a draft only if authored by self.

        C3 relay attribution: a comment FOUND on relay X proves X carries
        this article's comment traffic (seen_relays accumulates across the
        primary and fallback phases; settle merges it into
        _longform_article_relays).
        """
        fetches = getattr(self, "_longform_fetches", None)
        if not fetches:
            return
        kind = ev.get("kind")
        ev_id = ev.get("id")
        for st in list(fetches.values()):
            if st.get("settled") or ev_id in st["event_ids"]:
                continue
            if kind == gnostr_longform.KIND_COMMENT and st["kind"] == "comments":
                if gnostr_longform.comment_matches(
                    ev, st["article_id"], st.get("address")
                ):
                    st["event_ids"].add(ev_id)
                    st["events"].append(dict(ev))
                    # longform-fanin-fix: arrival clock for the drain quiet
                    # window (see _longform_settle_drained).
                    st["last_note_ms"] = time.monotonic()
                    if relay_url:
                        st.setdefault("seen_relays", set()).add(relay_url)
            elif (
                kind
                in (gnostr_longform.KIND_DRAFT_WRAP, gnostr_longform.KIND_DRAFT_LEGACY)
                and st["kind"] == "drafts"
            ):
                if ev.get("pubkey") == st["author_pk"]:
                    st["event_ids"].add(ev_id)
                    st["events"].append(dict(ev))
                    # longform-fanin-fix: arrival clock for the drain quiet
                    # window (see _longform_settle_drained).
                    st["last_note_ms"] = time.monotonic()
                    # C4 attribution: a draft FOUND on relay X proves X hosts
                    # it — publish supersede + delete fan to these relays.
                    if relay_url:
                        drafts_store = getattr(self, "_longform_draft_relays", None)
                        if drafts_store is not None:
                            drafts_store.setdefault(ev_id, set()).add(relay_url)
            elif kind == gnostr_goals.KIND_GOAL and st["kind"] == "goals":
                # nipw2026-1210-article-goals-v1: client-side a-tag match —
                # a relay that accepts-but-ignores the #a REQ filter must
                # not leak other goals into this article's view.
                if gnostr_goals.event_goal_address(ev) == st["address"]:
                    st["event_ids"].add(ev_id)
                    st["events"].append(dict(ev))
                    # longform-fanin-fix: arrival clock for the drain quiet
                    # window (see _longform_settle_drained).
                    st["last_note_ms"] = time.monotonic()
            elif (
                kind == gnostr_longform.KIND_ARTICLE
                and st["kind"] in ("author_articles", "tracked_articles")
            ):
                # Longform authorship fetches (My Posts / profile Articles /
                # Tracked): never trust the relay-side authors filter — a
                # row is kept only if its author is exactly this fetch's
                # pinned pubkey (single-author) or one of the tracked set.
                if st["kind"] == "author_articles":
                    ok = ev.get("pubkey") == st["author_pk"]
                else:
                    ok = ev.get("pubkey") in st.get("authors", ())
                if ok:
                    st["event_ids"].add(ev_id)
                    st["events"].append(dict(ev))
                    # longform-fanin-fix: arrival clock for the drain quiet
                    # window (see _longform_settle_drained).
                    st["last_note_ms"] = time.monotonic()

    def _handle_longform_closed(self, sub_id, relay_url):
        """longform-fanin-fix: a CLOSED naming an in-flight longform snapshot
        sub is that relay's terminal answer (refusal, sweep, or post-EOSE
        cleanup). Count it in the fan-in exactly like its EOSE would; the
        _longform_eose guards (unknown sub / settled / stale phase) make this
        a no-op for everything else."""
        self._longform_eose(sub_id, relay_url)

    def _longform_eose(self, sub_id, relay_url):
        """EOSE fan-in branch (called from _handle_eose). Only the fetch's
        CURRENT phase sub counts — an EOSE for the retired primary sub
        arriving after the fallback fired must not pollute the fan-in."""
        st = (getattr(self, "_longform_fetches", None) or {}).get(sub_id)
        if st is None or st.get("settled"):
            return
        if st["active_sub"] != sub_id:
            return
        st["phase_seen"].add(relay_url)
        st.setdefault("seen_relays", set()).add(relay_url)
        if len(st["phase_seen"]) >= st["relay_count"]:
            # getattr: house fakes AST-bind this host method without
            # _longform_settle_drained (their GLib mock runs no timeouts) —
            # they keep the pre-AGT synchronous settle. Real clients defer
            # until the verify pipeline drains.
            _drain = getattr(self, "_longform_settle_drained", None)
            if _drain is None:
                self._settle_longform_fetch(sub_id)
            else:
                _drain(sub_id)

    def _longform_settle_drained(self, sub_id, _grace=40):
        """GNOSTR-AGT: a snapshot relay answers REQ with EVENT...EVENT,EOSE
        on one socket. The EVENT frames ride the verify worker
        (GNOSTR-VERIFY) while the EOSE lands synchronously in the pump —
        settling on EOSE alone fires the fetch callback EMPTY and the late
        events are dropped as post-settle (the fake-relay drafts test made
        this deterministic; on real relays it is a ms-scale race). Defer
        the settle until the verify pipeline drains: _verify_pending == 0
        means every landed event already reached _longform_note (the
        counter decrements only after _handle_event returns). Bounded to
        ~2 s so a wedged worker cannot hang the fetch; the longform
        timeout stays the hard backstop. Returns False: one-shot timer."""
        st = (getattr(self, "_longform_fetches", None) or {}).get(sub_id)
        if st is None or st.get("settled"):
            return False
        # longform-fanin-fix: quiet window. A cold relay (or one mid-AUTH)
        # can EOSE while its slowest matching events are still in flight —
        # the verify-pending check alone passes at 0 while those frames sit
        # unread on the socket, and they used to arrive post-settle and get
        # dropped (live miss 2026-12-31: first author fetch 10/14 articles).
        # Hold the settle until no new capture for this sub for 400 ms,
        # inside the same bounded grace as the verify drain.
        last = st.get("last_note_ms")
        if (
            last is not None
            and (time.monotonic() - last) * 1000.0 < 400.0
            and _grace > 0
        ):
            GLib.timeout_add(
                50, lambda: self._longform_settle_drained(sub_id, _grace - 1)
            )
            return False
        if getattr(self, "_verify_pending", 0) > 0 and _grace > 0:
            GLib.timeout_add(
                50, lambda: self._longform_settle_drained(sub_id, _grace - 1)
            )
            return False
        self._settle_longform_fetch(sub_id)
        return False

    def _settle_longform_fetch(self, sub_id):
        st = (getattr(self, "_longform_fetches", None) or {}).get(sub_id)
        if st is None or st.get("settled"):
            return
        if st["kind"] == "comments" and st["phase"] == "primary" and not st["events"]:
            # Primary tag filters answered empty — spec's fallback: broad
            # authors=[article author] REQ + recent-1111 window, matched
            # client-side (K/tag filtering not trusted on this relay).
            fb_sub = gnostr_longform.comments_sub_id(st["article_id"], fallback=True)
            st["phase"] = "fallback"
            st["active_sub"] = fb_sub
            st["phase_seen"] = set()
            _fb_relays = self._read_relays()
            st["relay_count"] = (
                sum(
                    1
                    for r in _fb_relays.values()
                    if getattr(r, "is_connected", False)
                )
                or max(1, len(_fb_relays))
            )
            self._longform_fetches[fb_sub] = st
            self._arm_longform_timeout(fb_sub)
            self.request_once(
                fb_sub,
                gnostr_longform.comments_fallback_filters(st["author_pk"]),
            )
            return
        st["settled"] = True
        for key in [k for k, v in self._longform_fetches.items() if v is st]:
            self._longform_fetches.pop(key, None)
        events = sorted(
            st["events"],
            key=lambda e: (int(e.get("created_at") or 0), e.get("id") or ""),
            reverse=True,
        )
        if st["kind"] == "drafts":
            priv = getattr(self, "my_privkey", "") or ""
            rows = []
            for ev in events:
                row = gnostr_longform.parse_draft_event(
                    ev,
                    privkey_hex=priv or None,
                    self_pubkey_hex=st["author_pk"],
                )
                if row is not None:
                    rows.append(row)
            events = rows
        if st["kind"] in ("author_articles", "tracked_articles"):
            # Longform authorship lists: ArticleCards, newest edit wins per
            # (pubkey, d) and newest-first output — the data layer's ONE
            # rule (dedupe_articles), same as the DraftsPage ordering.
            cards = []
            for ev in events:
                card = gnostr_longform.parse_article_event(ev)
                if card is not None:
                    cards.append(card)
            events = gnostr_longform.dedupe_articles(cards)
        if st["kind"] == "comments":
            # C3 attribution: relays that answered this article's comment
            # REQ (EOSE) or delivered a matching comment participate in its
            # comment channel — publish_article_comment fans there.
            # getattr: house fakes ast-bind these methods without the dict.
            seen = st.get("seen_relays") or ()
            store = getattr(self, "_longform_article_relays", None)
            if seen and store is not None:
                store.setdefault(st["article_id"], set()).update(seen)
        meta = {"fallback_used": st["phase"] == "fallback"}
        for cb in st["callbacks"]:
            try:
                GLib.idle_add(cb, events, meta)
            except Exception:
                pass

    def _arm_longform_timeout(self, sub_id):
        # Headless/test contexts (no GLib main loop) settle via the EOSE
        # fake or an explicit cancel; arming failure must not break the
        # fetch — the timeout is the backstop, not the protocol.
        try:
            GLib.timeout_add(
                self.LONGFORM_FETCH_TIMEOUT_MS, self._longform_timeout, sub_id
            )
        except Exception:
            pass

    def _longform_timeout(self, sub_id):
        st = self._longform_fetches.get(sub_id)
        if st is not None and not st.get("settled"):
            self._settle_longform_fetch(sub_id)
        return False

    def _handle_eose(self, sub_id, relay_url):
        """EOSE fan-in for P4 batch probes: a chunk settles once every relay
        that was connected at REQ time has answered. Other sub_ids are not
        tracked here and are ignored."""
        # NIPW-P3-FIX-3 (Bug A): every persistent-relay EOSE also reaches the
        # pages on the main thread ('sub-eose'). Group detail classifies an
        # empty 39000 snapshot from this signal instead of waiting for the
        # dead-sub deadline, which used to trigger the CLOSED/re-REQ sweep
        # loop on revisits.
        # The id arriving here is the same clamped id the relay got in REQ
        # (nip01_sub_id is applied at every client entry point), so pages can
        # match it against their stored sub ids directly.
        GLib.idle_add(self.emit, "sub-eose", sub_id, relay_url)
        # RELAY-ROLES: NIP-50 search fan-in — a query settles once every
        # search-role relay it was sent to has echoed EOSE. getattr guard
        # (house rule): ast-extracted fakes predate _search_eose.
        h = getattr(self, "_search_eose", None)
        if callable(h):
            h(sub_id)
        bf = getattr(self, "_backfill_pending", {}).get(sub_id)
        if bf is not None:
            # Infinite-scroll phase 2: same fan-in shape as the P4 probes —
            # settle once every relay that got the REQ has answered EOSE.
            bf["seen"].add(relay_url)
            if len(bf["seen"]) >= bf["relay_count"]:
                self._settle_backfill(sub_id)
        # NIPW P1 longform: comment/draft fetch fan-in (see
        # fetch_article_comments/_settle_longform_fetch). getattr: house
        # tests ast-bind _handle_eose onto fakes without longform state.
        _lf_eose = getattr(self, "_longform_eose", None)
        if _lf_eose is not None:
            _lf_eose(sub_id, relay_url)
        # GNOSTR-RELAYCFG-R3: the own-10002 collect window closes when every
        # relay that received the REQ has echoed EOSE for it (getattr guard:
        # ast-fake harnesses without the seam are unchanged).
        _rp_eose = getattr(self, "_relay_pull_eose", None)
        if _rp_eose is not None:
            _rp_eose(sub_id, relay_url)
        token = self._dm_status_by_sub.get(sub_id)
        if token is None:
            return
        batch = self._dm_status_batches.get(token)
        if batch is None or batch["settled"]:
            return
        batch["seen"].add(relay_url)
        if len(batch["seen"]) >= batch["relay_count"]:
            self._settle_dm_status_batch(token)

    def _dm_status_event(self, pubkey, relays):
        """Record a kind-10050 arrival into any open batch probe containing
        this author (called from _handle_event)."""
        if not relays:
            return
        for batch in self._dm_status_batches.values():
            if pubkey in batch["authors"]:
                batch["shared"]["results"][pubkey] = relays

    def _settle_dm_status_batch(self, token):
        batch = self._dm_status_batches.pop(token, None)
        if batch is None or batch["settled"]:
            return
        batch["settled"] = True
        self._dm_status_by_sub.pop(batch["sub_id"], None)
        shared = batch["shared"]
        now = time.time()
        # Positives into the shared TTL cache (TTL 3600 via DM_RELAY_TTL
        # expiry check); negatives (absent authors) are simply not present.
        for pk, relays in shared["results"].items():
            self.dm_relay_cache[pk] = (now, relays)
        shared["pending"] -= 1
        if shared["pending"] <= 0:
            GLib.idle_add(batch["callback"], dict(shared["results"]))

    # --- P5: client-side new-conversation initiation throttle ---

    def _dm_initiation_allowed(self, peer_pubkey):
        """P5 abuse control (spec Phase P): relays cannot reputation-filter
        gift wraps (one-time keys), so the client counts first-message-to-
        new-peer sends in a rolling in-memory hour. Replies in existing
        conversations are exempt (a dm_messages row for the peer exists).

        Returns True if the send may proceed. Warn at
        DM_INITIATION_WARN_PER_HOUR (send still allowed, signal emitted once
        per crossing), hard-stop at DM_INITIATION_HARD_STOP_PER_HOUR (send
        refused, signal emitted). The UI subscribes to
        `dm-initiation-throttled` (peer_pk, level) — wiring is UI scope.
        """
        gw = getattr(self, "dm_gateway", None)
        if gw is not None:
            try:
                if gw.get_thread(peer_pubkey, 1, None):
                    return True  # existing conversation: reply, exempt
            except Exception:
                pass
        now = time.time()
        times = self._dm_initiation_times
        while times and now - times[0] > 3600:
            times.popleft()
        if len(times) >= DM_INITIATION_HARD_STOP_PER_HOUR:
            self._log_relay(
                f"DM initiation hard stop: {peer_pubkey[:8]} "
                f"({len(times)} new conversations in the last hour)"
            )
            GLib.idle_add(
                self.emit, "dm-initiation-throttled", peer_pubkey, "hard-stop"
            )
            return False
        times.append(now)
        if len(times) == DM_INITIATION_WARN_PER_HOUR:
            self._log_relay(
                f"DM initiation warning: {len(times)} new conversations "
                "in the last hour"
            )
            GLib.idle_add(self.emit, "dm-initiation-throttled", peer_pubkey, "warn")
        return True

    def publish_to_relays(self, event, urls):
        """Publish an event ONLY to the relays in `urls` (NIP-17 targeting).
        Returns the set of relay URLs the EVENT actually went out on."""
        sent = set()
        for url, r in self.active_relays.items():
            if url in urls and r.publish(event):
                sent.add(url)
        self._log_relay(
            f"[d] EVENT {event['id'][:8]} sent to {len(sent)}/{len(urls)} DM relay(s)"
        )
        return sent

    # --- NIP-29 group routing (spec nipw-communities-v1 §3) -----------------

    def subscribe_on_relay(self, url, sub_id, filters, snapshot=False, cls=2):
        """Open a subscription on ONE specific relay (group relays are the
        group's own hint URL — group REQs must never fan out to read-role
        relays). Connects the relay on demand. Returns True if dispatched
        (the relay object exists; the REQ itself queues until the socket is
        up — see NostrRelay.subscribe/_enqueue)."""
        if url not in self.active_relays:
            self.add_relay_connection(url)
        r = self.active_relays.get(url)
        ok = r is not None
        if ok:
            # exclusive=False (NIPW-P3-FIX-3): group subs coexist with the
            # relay's feed sub and with each other — no CLOSE cascade.
            r.subscribe(
                sub_id,
                filters,
                **_subscribe_kwargs(
                    r, {"snapshot": snapshot, "exclusive": False, "cls": cls}
                ),
            )
        if is_group_sub_id(sub_id):
            print(
                f"[GROUP] step=sub_open relay={url} sub={sub_id} "
                f"result={'ok' if ok else 'fail'}"
            )
        return ok

    def close_sub_on_relay(self, url, sub_id):
        r = self.active_relays.get(url)
        if r is not None:
            r.close_sub(sub_id)

    def publish_to_relay(self, url, event, label="Group event"):
        """Publish to exactly one relay (group 9021/9022/posts stay on the
        group relay — never general relays). Registers the OK-ack like
        publish(); `publish-result` resolves as usual, so the join state
        machine can drive off OK callbacks."""
        if url not in self.active_relays:
            self.add_relay_connection(url)
        sent = self.publish_to_relays(event, {url})
        self._track_publish(event, label, sent_urls=sent, candidates={url})
        return bool(sent)

    def dispatch_signed_to_relay(self, event, url, label="Group event"):
        """Sign an unsigned event through the active backend (local inline,
        bunker on a worker thread — same split as _dispatch_signed) and
        publish it to ONE relay only. Group events must never fan out to
        the write relays."""
        backend = getattr(self, "signer", None)
        if backend is not None and not getattr(backend, "is_local", True):

            def _worker():
                signed = backend.sign_event(event)
                if signed:
                    self.publish_to_relay(url, signed, label)

            threading.Thread(target=_worker, daemon=True).start()
            return True
        signed = self._sign(event)
        if signed:
            return self.publish_to_relay(url, signed, label)
        return False

    def publish_groups_list(self, refs):
        """Replacement kind-10009 write (spec §1.5). Write target: all general
        relays via publish(), mirroring how 10002 is handled — spec open
        question Q3, answered in the PR."""
        pk = self.my_pubkey
        if not pk:
            return False
        ev = gnostr.nostr_utils.build_event(
            pk, groups.KIND_GROUPS_LIST, "", groups.group_tags_from_refs(refs)
        )
        backend = getattr(self, "signer", None)
        if backend is not None and not getattr(backend, "is_local", True):

            def _worker():
                signed = backend.sign_event(ev)
                if signed:
                    self.publish(signed)

            threading.Thread(target=_worker, daemon=True).start()
            return True
        signed = self._sign(ev)
        return bool(signed) and self.publish(signed)

    def get_groups_gateway(self):
        """Lazy SQLiteGroupsGateway (same pattern as the DM gateway). Tests
        that never call this keep _groups_gateway None and the client stays
        filesystem-free."""
        gw = getattr(self, "_groups_gateway", None)
        if gw is None:
            from gnostr.gateway.groups_gateway import SQLiteGroupsGateway

            gw = SQLiteGroupsGateway()
            gw.init_db()
            # Late creation (first groups-page visit after login): bind the
            # currently signed-in account so membership rows land scoped.
            gw.bind_account(getattr(self, "my_pubkey", None) or "")
            self._groups_gateway = gw
        return gw

    def _role_tag(self, url):
        """Compact role tag for a relay's activity-log lines (spec §A.6):
        read→r, write→w, dm→d, e.g. '[rw]'. Empty string when the entry model
        is absent (legacy log lines stay byte-identical)."""
        entries = getattr(self, "relay_entries", None)
        if not entries:
            return ""
        entry = gnostr.relay_entries.entry_for(entries, url)
        if not entry:
            return ""
        abbr = {"read": "r", "write": "w", "dm": "d", "search": "s", "sync": "y"}
        # search/sync get visible abbreviations (they open real connections);
        # an unknown future role falls back to its first letter, so a new
        # role can never KeyError the activity log or silently vanish from it.
        return "[" + "".join(abbr.get(r, r[0]) for r in entry.get("roles") or []) + "]"

    def dm_relay_defaults(self):
        """Own DM relays default: up to 2 of the user's configured relays
        (settings UI is explicitly later scope, spec step 4)."""
        return sorted(self.relay_urls)[:2]

    def publish_dm_relay_list(self):
        """Publish/maintain our own kind-10050 DM-relay list (spec step 4).
        Default content: 1-2 of the user's write relays. Called at login."""
        if not self.my_privkey or not self.my_pubkey:
            return False
        urls = self.dm_relay_defaults()
        if not urls:
            return False
        event = {
            "pubkey": self.my_pubkey,
            # RELAYCFG-R2: same monotonic floor as the 10002 site — the two
            # replaceable relay-list kinds must never share a created_at.
            "created_at": self._relay_list_clock_ts(),
            "kind": 10050,
            "tags": [["r", u] for u in urls],
            "content": "",
        }
        signed = gnostr.nostr_utils.sign_event(event, self.my_privkey)
        if not signed:
            return False
        sent = self.publish(signed)
        self._track_publish(signed, "DM Relays", sent_urls=sent)
        return True

    def _handle_status(self, url, status):
        # Log relay connect/disconnect so the activity pane shows
        # connectivity (with the entry's role tag, spec §A.6).
        tag = self._role_tag(url)
        self._log_relay(f"{tag + ' ' if tag else ''}{url} {status.status}")
        # RELSET-3 §B: per-relay facts feed the Settings details expander.
        # An ERROR/WARNING transition also records the last error for that
        # relay; CONNECTED clears a stale one. Defensive getattr: ast-
        # extracted fakes in the older suites predate these dicts — the
        # emit below must fire for them exactly as before.
        store = getattr(self, "relay_status", None)
        if store is not None:
            store[url] = status
            if status.status == "CONNECTED":
                getattr(self, "relay_last_error", {}).pop(url, None)
            elif status.status in ("ERROR", "WARNING"):
                getattr(self, "relay_last_error", {})[url] = status.details
        self.emit("status-changed", status.status)
        # NIPW-P3-HARDEN: per-relay connected edge (main thread — callers
        # reach _handle_status via GLib.idle_add from the socket thread).
        if status.status == "CONNECTED":
            self.emit("relay-connected", url)
            # multi-account-switching-v1 §D pull (R3 rewrite,
            # relay-config-ordering-truth-v1 §4): the first CONNECTED edge
            # after a login/switch opens the own-10002 COLLECT window —
            # candidates from every read relay, reconcile against the
            # newest-across-relays event through _autosync_reconcile. The
            # old blind replace (first arrival wins, no created_at /
            # tombstone check) is what resurrected deleted relays (D1).
            # One-shot per set_keys; no answer at all is a no-op.
            if getattr(self, "_relay_pull_pending", False) and getattr(
                self, "my_pubkey", None
            ):
                self._relay_pull_pending = False
                self.pull_relay_list("login")
            # GNOSTR-ZAPFETCH: kind-0 lookups deferred while no relay was
            # active go out now (main thread; fetch_profile is non-blocking
            # and re-checks the TTL itself).
            pending = getattr(self, "_profile_fetch_pending", None)
            if pending:
                for pk in list(pending):
                    pending.discard(pk)
                    self.fetch_profile(pk)

    def fetch_contacts(self):
        if self.my_pubkey:
            self.fetch_contacts_for(self.my_pubkey)

    # --- Interest packs (nipw-find-your-people-v1) ---------------------------

    def share_card_relays(self):
        """§5.6: the share card lists the user's NIP-65 READ relays (enabled,
        role 'read'), max 4; when no read role is configured the default
        connection pool backs the line. Order preserved."""
        out = []
        for e in getattr(self, "relay_entries", None) or []:
            url = e.get("url", "")
            if (
                e.get("enabled", True)
                and "read" in e.get("roles", [])
                and url.startswith("wss://")
            ):
                if url not in out:
                    out.append(url)
            if len(out) >= packs.SHARE_RELAY_MAX:
                break
        if not out:
            out = [
                u for u in getattr(self, "relay_urls", []) if u.startswith("wss://")
            ][: packs.SHARE_RELAY_MAX]
        return out

    def fetch_interest_packs(self, limit=50):
        """§5.2 discovery REQ: kind-39089 People lists across active relays,
        one-shot (request_once auto-closes on EOSE). Results arrive on
        pack-event-received after the §7 gate."""
        sub_id = f"packs_{int(time.time() * 1000)}"
        for r in self.active_relays.values():
            r.request_once(sub_id, {"kinds": [packs.PACK_KIND], "limit": limit})

    def fetch_pack_by_id(self, event_id):
        """Resolve a pack coordinate's id component (§6.2 naddr row / paste)."""
        sub_id = f"packid_{event_id[:12]}"
        for r in self.active_relays.values():
            r.request_once(sub_id, {"ids": [event_id], "limit": 1})

    def fetch_pack_by_author_d(self, author, d_tag):
        sub_id = f"packd_{author[:12]}"
        for r in self.active_relays.values():
            r.request_once(
                sub_id,
                {
                    "kinds": [packs.PACK_KIND],
                    "authors": [author],
                    "#d": [d_tag],
                    "limit": 1,
                },
            )

    def get_applied_packs(self):
        """Local applied-packs registry (§5.3 step 4). Keyed by
        '<author>:<d>' coord; members are snapshotted at apply time so the
        §5.4 recompute never needs the pack event again."""
        return packs.registry_load(self._pack_registry_path())

    def _pack_registry_path(self):
        return os.path.join(GLib.get_user_data_dir(), "gnostr-applied-packs.json")

    def _save_applied_packs(self, registry):
        packs.registry_save(self._pack_registry_path(), registry)
        self._mirror_pack_registry(registry)

    def _mirror_pack_registry(self, registry):
        """§5.3 step 4: mirror the registry through the shipped 30078
        self-encrypted app-data channel (NIP-44 self-ECDH). Local-key
        sessions only — a remote signer never hands its key to the mirror,
        so the local registry stays the source of truth there."""
        if not (self.my_pubkey and getattr(self, "my_privkey", None)):
            return
        try:
            store = getattr(self, "_pack_appdata", None)
            if store is None:
                store = appdata.AppDataStore(
                    self, self.my_pubkey, self.my_privkey, db=self.db
                )
                self._pack_appdata = store
            store.put_namespace("applied_packs", {"packs": registry})
        except Exception as e:
            print(f"⚠️ pack registry mirror skipped: {e}")

    def apply_interest_pack(self, pack_event, source_relay=""):
        """§5.3: merge the pack's p+k tags into the USER's own kind-3 via the
        existing contacts publish path (whole-event republish; sharding is
        the publish_contacts/nip51 layer's job), then persist + mirror the
        registry. Idempotent: re-applying publishes nothing new and the
        registry insert is a no-op. Returns the number of NEW follows
        (-1 = cannot sign)."""
        if not self.my_pubkey or not self._can_sign():
            return -1
        members = packs.pack_members(pack_event)
        following = self.db.get_following_list(self.my_pubkey)
        merged = packs.apply_pack(
            [["p", pk] for pk in following], members, relay_hint=source_relay or ""
        )
        new_following = [t[1] for t in merged if len(t) >= 2 and t[0] == "p"]
        added = len(set(new_following) - set(following))
        if added:
            self._publish_contact_list(new_following, label="Interest pack apply")
        coord = packs.pack_coord(pack_event)
        if coord:
            reg = packs.registry_apply(
                self.get_applied_packs(), pack_event, time.time(), source_relay
            )
            self._save_applied_packs(reg)
        return added

    def remove_interest_pack(self, coord):
        """§5.4 one-tap whole-pack removal: follows = manual ∪ ⋃(applied \\
        {P}) — a member followed manually or by a still-applied pack
        SURVIVES (recompute_follows is the normative algorithm)."""
        if not self.my_pubkey or not self._can_sign():
            return False
        reg = self.get_applied_packs()
        if coord not in reg:
            return False
        following = self.db.get_following_list(self.my_pubkey)
        new_following = packs.recompute_follows(following, reg, remove_coord=coord)
        self._publish_contact_list(new_following, label="Interest pack remove")
        self._save_applied_packs(packs.registry_remove(reg, coord))
        return True

    def add_friend(self, target_pubkey):
        """§5.7 friend-add confirm: merge into the user's own kind-3 via the
        contacts publish path (same post-#66 pattern as follow_user; kept
        separate so the pack/friend flows stay traceable). Returns
        'added' | 'already' | 'failed'."""
        if not self.my_pubkey or not self._can_sign():
            return "failed"
        if target_pubkey == self.my_pubkey:
            return "already"
        following = self.db.get_following_list(self.my_pubkey)
        if target_pubkey in following:
            return "already"
        self._publish_contact_list(following + [target_pubkey], label="Friend add")
        return "added"

    def unfriend(self, target_pubkey):
        """§5.7 unfriend: unfollow PLUS registry hygiene — a member removed
        by hand is also stripped from every applied pack's member list so a
        later whole-pack removal stays consistent with the user's intent."""
        self.unfollow_user(target_pubkey)
        reg = self.get_applied_packs()
        changed = False
        new_reg = {}
        for coord, entry in reg.items():
            if target_pubkey in entry.get("members", []):
                entry = dict(entry)
                entry["members"] = [m for m in entry["members"] if m != target_pubkey]
                changed = True
            new_reg[coord] = entry
        if changed:
            self._save_applied_packs(new_reg)

    def fetch_contacts_for(self, pubkey):
        """Fetch any user's newest kind-3 contact list (kind-3 is
        replaceable — one event is the whole list)."""
        if pubkey:
            self.subscribe(
                f"sub_contacts_{pubkey[:8]}",
                {"kinds": [3], "authors": [pubkey], "limit": 1},
            )

    def fetch_profile(self, pubkey, ttl=600):
        # TTL cache: re-request a profile only if not requested recently, so
        # failed/incomplete lookups get retried (the old one-shot set never retried).
        now = time.time()
        if (
            pubkey in self.requested_profiles
            and (now - self.requested_profiles[pubkey]) < ttl
        ):
            return
        if not self.active_relays:
            # GNOSTR-ZAPFETCH source fix: zero relay objects exist (startup
            # race — the feed hydrates from the DB before the first relay is
            # added — or a full disconnect). Issuing nothing here while still
            # marking the TTL poisoned the cache for the whole window: the
            # widgets were already built and never re-triggered the lookup,
            # so the author's kind-0 was never fetched (dead zap + rejected
            # receipts downstream). Defer instead; _handle_status drains on
            # the next CONNECTED edge.
            if len(self._profile_fetch_pending) < 512:
                self._profile_fetch_pending.add(pubkey)
            return
        self.requested_profiles[pubkey] = now
        sub_id = f"meta_{pubkey[:8]}"
        filt = {"kinds": [0], "authors": [pubkey], "limit": 1}
        # GNOSTR-OUTBOX: with outbox mode ON and a fresh resolution, the
        # kind-0 REQ targets the author's own write relays (connected on
        # demand). Unknown author: the general read set answers immediately
        # (never a 5 s stall) and the lookup kicks off in parallel — if the
        # 10002 lands inside the budget, the write relays get asked too;
        # on timeout the lookup settles None and the general read set IS
        # the fallback. Outbox OFF (the default): flat fan-out, unchanged.
        targets = None
        if self.outbox_enabled():
            targets = gnostr.outbox.outbox_cache_get(self._outbox_cache, pubkey)
        if targets:
            for url in targets:
                if url not in self.active_relays:
                    self.add_relay_connection(url)
                r = self.active_relays.get(url)
                if r is not None:
                    r.request_once(sub_id, filt)
            return
        for r in self.active_relays.values():
            r.request_once(sub_id, filt)
        if self.outbox_enabled():

            def _late(urls, pk=pubkey):
                if not urls:
                    return  # timeout: the general read REQ already fired
                for url in urls:
                    if url not in self.active_relays:
                        self.add_relay_connection(url)
                    r = self.active_relays.get(url)
                    if r is not None:
                        r.request_once(f"meta_{pk[:8]}", filt)

            self.resolve_outbox(pubkey, _late)

    def fetch_profile_now(self, pubkey, timeout=5.0):
        """GNOSTR-ZAPFETCH: force a kind-0 REQ for `pubkey` and BLOCK until
        the profile lands in the DB or `timeout` elapses. Unlike
        fetch_profile this ignores the TTL cache — the zap send gate needs a
        definitive answer, not a fire-and-forget. Off-main-thread only (it
        polls). Returns the profile dict or None; never raises."""
        try:
            prof = self.db.get_profile(pubkey)
            if prof:
                return prof
            if not self.active_relays:
                return None
            self.requested_profiles[pubkey] = time.time()
            for r in self.active_relays.values():
                r.request_once(
                    f"meta_{pubkey[:8]}",
                    {"kinds": [0], "authors": [pubkey], "limit": 1},
                )
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                time.sleep(0.05)
                prof = self.db.get_profile(pubkey)
                if prof:
                    return prof
        except Exception:
            return None
        return None

    def fetch_external_identities(self, pubkey, ttl=600):
        """Request a user's NIP-39 external identities (kind 10011)."""
        now = time.time()
        if (
            pubkey in self.requested_external_ids
            and (now - self.requested_external_ids[pubkey]) < ttl
        ):
            return
        self.requested_external_ids[pubkey] = now
        for r in self.active_relays.values():
            r.request_once(
                f"extid_{pubkey[:8]}",
                {"kinds": [10011], "authors": [pubkey], "limit": 1},
            )

    def fetch_badges(self, pubkey, ttl=600):
        """Request a user's NIP-58 profile badges (kind 10008)."""
        now = time.time()
        if (
            pubkey in self.requested_badges
            and (now - self.requested_badges[pubkey]) < ttl
        ):
            return
        self.requested_badges[pubkey] = now
        for r in self.active_relays.values():
            r.request_once(
                f"badges_{pubkey[:8]}",
                {"kinds": [10008], "authors": [pubkey], "limit": 1},
            )

    def fetch_reputation(self, pubkey, ttl=600):
        """Request addressable reputation feedback for a profile subject
        (GNOSTR-REP, Miku proposal P3). Mostro rating snapshots (38384) and
        gnostr-native endorsements (38386) are addressed by the SUBJECT via
        the `d` tag — that is what makes reputation portable with the user,
        so the filter is `#d`, never `authors` (the signer is the service or
        the rater, not the subject). Snapshot REQ like fetch_badges: one
        EOSE'd request per profile open, TTL-deduped; answers arrive through
        _handle_event and fire reputation-updated."""
        now = time.time()
        if (
            pubkey in self.requested_reputation
            and (now - self.requested_reputation[pubkey]) < ttl
        ):
            return
        self.requested_reputation[pubkey] = now
        for r in self.active_relays.values():
            r.request_once(
                f"rep_{pubkey[:8]}",
                {
                    "kinds": [38384, 38386],
                    "#d": [pubkey],
                    "limit": 50,
                },
            )

    def fetch_blossom_servers(self, pubkey):
        """NIP-B7: request an author's kind-10063 Blossom server list
        (NIPW-P1 read-side media recovery). The answer arrives via the
        'blossom-servers-updated' signal; media_resolver TTL-caches it per
        author (1 h) and dedups in-flight requests, so no cache is needed
        here."""
        if not pubkey:
            return
        for r in self.active_relays.values():
            r.request_once(
                f"blossom_{pubkey[:8]}",
                {"kinds": [10063], "authors": [pubkey], "limit": 1},
            )

    def fetch_badge_definitions(self, coords, ttl=3600):
        """Fetch kind-30009 badge definitions for '30009:issuer:d' coords
        (spec badges-ux-v1 P0). The `#a` coord filter is spec-valid but
        empirically unsupported (nos.lol/primal/purplepag.es/nostr.mom all
        return 0 hits — nostr.mom holds the event and still ignores `#a`),
        so each coord is REQ'd as authors+#d. TTL-dict dedupe mirrors
        fetch_badges so repeat profile views issue no duplicate REQs
        (acceptance criterion 6). Never uses `#a`."""
        now = time.time()
        if len(self.requested_badge_defs) > 512:
            for k in [
                k for k, ts in self.requested_badge_defs.items() if now - ts >= ttl
            ]:
                del self.requested_badge_defs[k]
        for coord in coords:
            parsed = gnostr.profile_nips.parse_badge_coord(coord)
            if not parsed:
                continue
            _kind, issuer, d_tag = parsed
            if (
                coord in self.requested_badge_defs
                and (now - self.requested_badge_defs[coord]) < ttl
            ):
                continue
            self.requested_badge_defs[coord] = now
            for r in self.active_relays.values():
                r.request_once(
                    nip01_sub_id(f"badgedef_{issuer[:8]}_{d_tag}"),
                    {"kinds": [30009], "authors": [issuer], "#d": [d_tag], "limit": 1},
                )

    def fetch_badge_awards(self, pubkey, award_ids, ttl=3600):
        """Batch-REQ kind-8 award events by id (spec badges-ux-v1 P1) so the
        badge dialog can show 'awarded <date>'. Relay hints on 10008 `e`
        tags are only 13% covered — active relays suffice (spec fetch
        probe: ids REQ hits nos.lol with no hint). TTL-dict per pubkey."""
        now = time.time()
        if (
            pubkey in self.requested_badge_awards
            and (now - self.requested_badge_awards[pubkey]) < ttl
        ):
            return
        ids = [i for i in award_ids if i]
        if not ids:
            return
        self.requested_badge_awards[pubkey] = now
        for i in range(0, len(ids), 50):
            chunk = ids[i : i + 50]
            for r in self.active_relays.values():
                r.request_once(
                    nip01_sub_id(f"badgeawd_{pubkey[:8]}_{i // 50}"),
                    {"ids": chunk, "limit": 50},
                )

    def fetch_thread(self, root_id):
        # Engagement audit item 5: the old caps (replies 50 / reactions 100 /
        # comments 50) truncated popular threads silently. Raised to the de
        # facto relay ceiling — most relays clamp `limit` to 500 anyway, so a
        # continuation page beyond it would need per-relay EOSE plumbing for
        # no real gain, and NIP-45 COUNT is advertised by none of the relays
        # in use (live NIP-11 probe 2026-12-16: nos.lol, primal, damus,
        # nostr.wine — no count key). Re-delivery is already id-safe via the
        # seen_events dedup in _handle_event.
        f1 = {"ids": [root_id]}
        f2 = {"kinds": [1], "#e": [root_id], "limit": 200}
        f3 = {"kinds": [6, 7], "#e": [root_id], "limit": 500}
        # Engagement audit item 4: NIP-22 comments (kind 1111) on a regular
        # kind-1 post were only ever fetched by the longform-article pipeline,
        # so they stayed invisible on threads. Same limit as f2 — a comment is
        # a reply and renders alongside the kind-1 replies.
        f4 = {"kinds": [1111], "#e": [root_id], "limit": 200}
        # NIP-01: f"thread_{root_id}" is 71 chars — relays REQ it but reject
        # its CLOSE ("bad close: invalid subscription id length"), leaking the
        # sub. The clamp keeps the thread_ prefix and hashes the id body.
        self.subscribe(nip01_sub_id(f"thread_{root_id}"), [f1, f2, f3, f4])

    def close(self):
        # gnostr-startup-2: a batch below the size threshold may still be in
        # the buffer — flush so "persisted" means persisted at shutdown.
        try:
            self._flush_event_buffer()
        except Exception:
            pass
        for r in self.active_relays.values():
            r.close()

    # --- trust-shield-v1 (NIP-85 WoT spam collapse; default OFF) -----------

    def _on_contacts_for_trust(self, _client, pk):
        if pk == self.my_pubkey:
            self._trust_follows = None  # E2 cache is stale

    def on_trust_setting_changed(self, key=None):
        """Trust-shield GSettings change (MainWindow holds the watch ref).
        A provider/relay switch resets all session state and purges other
        providers' cached ranks (spec §5.2/§7)."""
        if key == "trust-shield" and trust_settings.trust_get("trust-shield"):
            self._trust_dead = False
        if key in ("trust-shield-provider", "trust-shield-relay"):
            self._trust_dead = False
            self._trust_zero_rounds = 0
            self._trust_fallback_used = False
            self._rank_ttl.clear()
            self._trust_pending.clear()
            provider = trust_settings.trust_get("trust-shield-provider")
            if provider:
                self.db.purge_other_trust_ranks(provider)

    def trust_shield_decide(self, author_pk, event=None):
        """Feed-pipeline hook (spec §3.1/§3.3): 'normal' | 'collapse'.
        Always 'normal' while the flag is off, unset, or the provider relay
        proved unreachable this session (§1.4). Side effect: a rendered
        author with no fresh rank row joins the pending fetch set (§2 —
        lazy, rendered authors only, never a bulk pull). `event` (the row
        being rendered) arms two rungs: the nipw-bot-guard-v1 reply-timing
        rung (a fast unfollowed reply to a resolvable parent collapses even
        with no rank) and the spam-rungs-v1 duplicate rung (identical
        normalized content from >=3 distinct non-followed authors inside
        the rolling window collapses; DUPLICATE rung, COLLAPSE posture).
        Without an event (and, for bot-guard, with its flag off) the ladder
        is byte-for-byte the pre-rung behavior."""
        if self._trust_dead or not self._trust_active():
            return trust_shield.NORMAL
        if author_pk == self.my_pubkey:
            return trust_shield.NORMAL  # E1
        follows = self._trust_follows_set()
        if author_pk in follows:
            return trust_shield.NORMAL  # E2
        if author_pk in self._trust_revealed:
            return trust_shield.NORMAL  # 'Show post' (session)
        if event is not None:
            # spam-rungs-v1 rung 2 (after E1/E2/reveal, before the rank
            # rungs — a known-good rank does not excuse a blast). Observe
            # BEFORE the check so the third distinct author's own copy also
            # collapses; follows never count (E2 returned above).
            try:
                content = event.get("content") or ""
            except AttributeError:
                content = ""
            if textnorm.normalize_text(content):
                # empty/whitespace-only content (kind-6 reposts carry "")
                # would share one digest across unrelated events — arming
                # the rung on it is a false-positive class, skip entirely.
                digest = textnorm.content_digest(content)
                self._trust_dup_window.observe(digest, author_pk)
                unfollowed = len(
                    self._trust_dup_window.distinct_authors(digest) - follows
                )
                if trust_shield.duplicate_candidate(unfollowed):
                    return trust_shield.COLLAPSE  # DUPLICATE rung
        # nipw-bot-guard-v1 (after E2, before the rank rungs): a fast
        # unfollowed reply to a resolvable parent collapses even with no
        # rank. Flag off => zero parent DB lookups, pre-rung ladder.
        bot_guarded = False
        if event is not None and trust_settings.trust_get("trust-shield-bot-guard"):
            bot_guarded = trust_shield.bot_candidate(
                event,
                self._trust_parent_created_at(event),
                trust_settings.trust_get("trust-shield-bot-window"),
                author_pk in follows,
            )
        provider = trust_settings.trust_get("trust-shield-provider")
        now = time.time()
        hit, cached = self._rank_ttl.get(provider, author_pk, now)
        if hit:
            # §8.4 (curation-packs): a fresh in-memory entry — positive OR
            # negative — short-circuits the DB read and the fetch trigger
            # ('no fresh cache entry' IS the trigger; this is one).
            rank = cached
        else:
            rank = None
            row = self.db.get_trust_rank(provider, author_pk)
            if row is not None:
                rank = row["rank"]  # stale rank keeps deciding (no flicker)
                if trust_shield.is_stale(
                    row["rank_updated"],
                    trust_settings.trust_get("trust-shield-max-age-days"),
                    now,
                ):
                    self._trust_note_pending(author_pk)
                else:
                    # Fresh DB row mirrors into the TTL cache so repeated
                    # renders skip the read (§8.4 trigger contract).
                    self._rank_ttl.put(provider, author_pk, rank, now)
            else:
                self._trust_note_pending(author_pk)  # E3: absent != 0
        return trust_shield.TrustShieldPolicy(
            trust_settings.trust_get("trust-shield-threshold"),
            follows,
            self.my_pubkey,
        ).decide(author_pk, rank, bot_guarded)

    def _trust_parent_created_at(self, event):
        """nipw-bot-guard-v1: resolve a reply's parent timestamp through
        the e-tag chain (last e-tag = direct parent, house NIP-10
        convention) -> database.get_event_by_id. Unresolvable -> None, and
        the reply is NOT gated (cost-safe default, v2 vector case 5).
        Kinds 4/44 and non-replies resolve to None (never gated)."""
        try:
            if event.get("kind") != 1:
                return None
        except AttributeError:
            return None
        parent_id = trust_shield.parent_event_id(event)
        if not parent_id:
            return None
        try:
            parent = self.db.get_event_by_id(parent_id)
        except Exception:
            return None
        if not isinstance(parent, dict):
            return None
        created_at = parent.get("created_at")
        return created_at if isinstance(created_at, int) else None

    def trust_shield_reveal(self, author_pk):
        """'Show post': reveal this author for the session (not persisted —
        a fresh launch re-collapses, spec §3.1)."""
        self._trust_revealed.add(author_pk)

    def trust_shield_active(self):
        """Public read of the scoring gate (flag AND provider AND relay) —
        the Global Feed raw/filtered pill shows only while scoring is on."""
        return self._trust_active()

    def rank_display(self, author_pk):
        """§8.5 (curation-packs P1): why-chip data for an author, or None
        when there is nothing honest to show (scoring inactive, provider
        dead this session, or no rank known). Returns
        {rank, provider, name, npub, relay}: the chip renders
        '⚖︎ <rank> · <name>', the tooltip attributes the score to the
        provider npub + relay (S1: name = provider kind-0 name, fallback
        npub…last6). Reads TTL first, DB second — never fires a fetch
        (rendering must not have network side effects beyond the §8
        trigger already run by trust_shield_decide)."""
        if self._trust_dead or not self._trust_active():
            return None
        provider = trust_settings.trust_get("trust-shield-provider")
        hit, rank = self._rank_ttl.get(provider, author_pk, time.time())
        if not hit:
            row = self.db.get_trust_rank(provider, author_pk)
            rank = row["rank"] if row is not None else None
        if rank is None:
            return None
        name = None
        try:
            prof = self.db.get_profile(provider)
        except Exception:
            prof = None
        if prof:
            name = prof.get("display_name") or prof.get("name")
        npub = gnostr.nostr_utils.hex_to_npub(provider) or (provider[:8] + "...")
        if not name:
            name = "npub…" + npub[-6:]
        return {
            "rank": rank,
            "provider": provider,
            "name": name,
            "npub": npub,
            "relay": trust_settings.trust_get("trust-shield-relay"),
        }

    def _trust_active(self):
        return bool(
            trust_settings.trust_get("trust-shield")
            and trust_settings.trust_get("trust-shield-provider")
            and trust_settings.trust_get("trust-shield-relay")
        )

    def _trust_follows_set(self):
        if self._trust_follows is None and self.my_pubkey:
            self._trust_follows = set(self.db.get_following_list(self.my_pubkey))
        return self._trust_follows or set()

    def _trust_note_pending(self, author_pk):
        hit, _ = self._rank_ttl.get(
            trust_settings.trust_get("trust-shield-provider"),
            author_pk,
            time.time(),
        )
        if hit:
            return  # fresh cache entry (positive or negative): no refetch
        self._trust_pending.add(author_pk)
        if len(self._trust_pending) >= 25:
            self._trust_flush()  # §4: batch size 25
        elif self._trust_flush_source is None:
            self._trust_flush_source = GLib.timeout_add_seconds(
                30, self._trust_flush_tick
            )

    def _trust_flush_tick(self):
        self._trust_flush_source = None
        self._trust_flush()
        return False

    def _trust_flush(self):
        """Fire one batch REQ (max 50 subjects) at the provider relay only
        (§4). Single flight: while a batch is open, pending just grows."""
        if self._trust_batch or self._trust_dead or not self._trust_active():
            return
        subjects = list(self._trust_pending)[:50]
        if not subjects:
            return
        self._trust_seq += 1
        self._trust_batch = {"subjects": set(subjects), "fallback": False}
        self._open_ephemeral(
            trust_settings.trust_get("trust-shield-relay"),
            f"trustshield_{self._trust_seq}",
            trust_shield.rank_req_filters(
                trust_settings.trust_get("trust-shield-provider"), subjects
            ),
            self._trust_batch_done,
        )

    def _trust_batch_done(self, events, ok):
        batch = self._trust_batch
        self._trust_batch = None
        if batch is None:
            return
        provider = trust_settings.trust_get("trust-shield-provider")
        if not ok:
            # §1.4: unreachable / no EOSE within 15 s -> shield inert for
            # this session. Silent by spec; reset on provider/relay change.
            self._trust_dead = True
            self._log_relay(
                "trust-shield: provider relay unreachable; shield off this session"
            )
            return
        saved = 0
        for ev in events:
            r = trust_shield.parse_rank_event(ev, provider)
            if r is None:
                continue  # malformed: drop the EVENT, never the subject (R7)
            self.db.upsert_trust_rank(
                provider, r["subject"], r["rank"], r["created_at"]
            )
            saved += 1
        subjects = batch["subjects"]
        if saved:
            self._trust_zero_rounds = 0
        elif not batch["fallback"] and not self._trust_fallback_used:
            # Q1 escalation: two consecutive #d-empty EOSE answers from an
            # answering relay -> retry ONCE with the limit:500 fallback REQ
            # (client-side d filtering). Partial data is acceptable.
            self._trust_zero_rounds += 1
            if self._trust_zero_rounds >= 2:
                self._trust_fallback_used = True
                self._trust_zero_rounds = 0
                self._trust_pending.update(subjects)
                self._trust_seq += 1
                self._trust_batch = {"subjects": set(subjects), "fallback": True}
                self._open_ephemeral(
                    trust_settings.trust_get("trust-shield-relay"),
                    f"trustshield_{self._trust_seq}",
                    {
                        "authors": [provider],
                        "kinds": [trust_shield.RANK_KIND],
                        "limit": 500,
                    },
                    self._trust_batch_done,
                )
                return
        now = time.time()
        for s in subjects:
            self._trust_pending.discard(s)
            row = self.db.get_trust_rank(provider, s)
            if row is None:
                # Answered 'no rank': negative TTL entry (§8.4 — negatives
                # are load-bearing; without this the author re-triggers a
                # batch REQ on every render).
                self._rank_ttl.put(provider, s, None, now)
            else:
                self._rank_ttl.put(provider, s, row["rank"], now)
        if saved:
            self.emit("trust-ranks-updated", provider)
        if self._trust_pending:
            GLib.idle_add(self._trust_flush)  # >50 subjects: next batch

    def _open_ephemeral(self, url, sub_id, filters, on_done, timeout=15):
        """One-shot query on a dedicated short-lived connection: connect,
        REQ (snapshot), collect, then on_done(events, ok) on EOSE (ok) or
        timeout / connect failure / policy refusal (not ok); socket closed
        either way. Never touches active_relays. Snapshot REQs must wait
        for CONNECTED (subscribe() drops them while down)."""
        state = {"events": [], "done": False, "relay": None}

        def finish(ok):
            if state["done"]:
                return
            state["done"] = True
            r = state["relay"]
            if r is not None:
                try:
                    r.close()
                except Exception:
                    pass
            GLib.idle_add(on_done, state["events"], bool(ok))

        proxy_on = proxy_get("proxy-enabled")
        if not url_allowed(url, proxy_on) or onion_inert(url, proxy_on, self.tor_state):
            finish(False)
            return

        def on_status(_url, status):
            if state["done"]:
                return
            if status == ConnectionState.CONNECTED:
                state["relay"].subscribe(sub_id, filters, snapshot=True)
            elif status == ConnectionState.DISCONNECTED:
                finish(False)  # died before EOSE

        relay = NostrRelay(
            url,
            # GNOSTR-VERIFY (t_74ae6ce2): ephemeral queries talk to ARBITRARY
            # relays (quote hints, trust providers) — their events are gated
            # too. Snapshot fetches are small, so verify per-event here;
            # persisted rows carry a valid verdict and skip re-crypto.
            lambda ev: self._ephemeral_event_gate(ev, url, state),
            on_status,
            on_eose=lambda sid, _url: finish(True) if sid == sub_id else None,
            on_connect_error=lambda _err: finish(False),
        )
        state["relay"] = relay
        relay.start()

        def on_timeout():
            finish(False)
            return False

        GLib.timeout_add_seconds(timeout, on_timeout)

    def trust_shield_discover(self, on_done):
        """§1.2 provider discovery (Settings dialog only — never automatic).
        REQ kind-10040 for self + follows across connected relays plus
        purplepag.es, aggregate the top-5 providers by distinct-subject
        listing count, enrich with kind-0 profiles, then on_done(candidates)
        on the main thread. Works while the flag is off (user is configuring).
        """
        if not self.my_pubkey:
            GLib.idle_add(on_done, [])
            return
        subjects = list(
            dict.fromkeys([self.my_pubkey] + list(self._trust_follows_set()))
        )
        urls = list(self.active_relays.keys())
        if "wss://purplepag.es" not in urls:
            urls.append("wss://purplepag.es")
        chunks = [subjects[i : i + 50] for i in range(0, len(subjects), 50)]
        found = {}
        seq = self._trust_seq
        self._trust_seq += 1
        pending = {"n": len(chunks) * len(urls)}

        def after_queries():
            cands = trust_shield.rank_candidates(found)[:5]
            if not cands:
                GLib.idle_add(on_done, [])
                return
            remaining = {"n": len(cands)}

            def got_profile(events, _ok, cand):
                for ev in events:
                    if ev.get("kind") == 0 and ev.get("pubkey") == cand["provider"]:
                        try:
                            prof = json.loads(ev.get("content") or "{}")
                        except Exception:
                            prof = {}
                        cand["name"] = (
                            prof.get("display_name")
                            or prof.get("name")
                            or cand["provider"][:8]
                        )
                        cand["about"] = prof.get("about") or ""
                        cand["website"] = prof.get("website") or ""
                        break
                else:
                    cand["name"] = cand["provider"][:8]
                remaining["n"] -= 1
                if remaining["n"] == 0:
                    GLib.idle_add(on_done, cands)

            for cand in cands:
                cand["listed_by"] = len(cand["listed_by"])
                url = cand["relay"] or next(
                    (u for u in self.relay_urls if u.startswith("wss://")),
                    "wss://purplepag.es",
                )
                self._open_ephemeral(
                    url,
                    f"tsprof_{seq}_{cand['provider'][:8]}",
                    {"kinds": [0], "authors": [cand["provider"]], "limit": 1},
                    lambda events, ok, c=cand: got_profile(events, ok, c),
                    timeout=10,
                )

        def got_chunk(events, _ok, chunk_set):
            for ev in events:
                if ev.get("kind") != trust_shield.DISCOVERY_KIND:
                    continue
                author = ev.get("pubkey")
                if author not in chunk_set:
                    continue
                entries = trust_shield.parse_discovery_entries(ev)
                if entries:
                    found.setdefault(author, []).extend(entries)
            pending["n"] -= 1
            if pending["n"] <= 0:
                after_queries()

        for i, chunk in enumerate(chunks):
            for url in urls:
                self._open_ephemeral(
                    url,
                    f"tsdisc_{seq}_{i}_{abs(hash(url)) % 10**8}",
                    {
                        "kinds": [trust_shield.DISCOVERY_KIND],
                        "authors": chunk,
                        "limit": 200,
                    },
                    lambda events, ok, ch=frozenset(chunk): got_chunk(events, ok, ch),
                    timeout=15,
                )
