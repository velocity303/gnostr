"""NIPW1126-P1 relay capability sentinel (spec nipw1126-p1-final-v1).

Pure module: no GTK, no side effects on the event flow. It reads a relay's
NIP-11 doc through gnostr.groups.fetch_nip11 — THE one TTL cache (groups.py;
successes AND, since t_627822be, failures cache — peek_nip11 hides the
negatives), this module keeps no second cache — normalizes it into a
RelayCapability record, tracks session observations (OK acks and CLOSED
reasons) in a small overlay, and answers the client's gate/chunk questions
BEFORE anything is sent.

Network policy (contract code_contract.api_or_abi):
- capability() is the only fetch entry point (opener injection; production
  passes proxy_opener so NIP-11 obeys the SOCKS5 setting).
- cached_capability() is network-free (groups cache + overlay only) and is
  what every hot client seam calls.
- The adapter shims sentinel_max_event_tags()/can_write() return the raw
  advertised value or None. The DEFAULT_MAX_EVENT_TAGS fallback belongs to
  the nip51 planner, never to the shim.

Gate order for write_allowed (frozen, final-v1):
  1 payment_required  2 restricted_writes  3 observed auth_required_for
  4 max_event_tags backstop  5 max_message_length  6 created_at bounds
"""

import copy
import hashlib
import json
import time

# --- frozen constants (code_contract.constants — no re-deciding) ----------
CAP_MARGIN = 8
DEFAULT_MAX_EVENT_TAGS = 2000  # nip51 planner fallback; never a shim value
SAFE_FLOOR = 16384  # max_message_length planning floor; never fabricated
SAFETY_MARGIN = 512  # planning headroom only
SUB_ID_MAX_LEN = 63  # NIP-01 "<64" bound
CHUNK_RESERVE = 3  # '_NN' chunk suffix reservation
MAX_SUBSCRIPTIONS_DEFAULT = 100  # undeclared max_subscriptions planning value
WATCHED_CLAIM_KINDS = (42, 45, 51, 65)  # V1 exact claims keys (audit OQ1)
LIMIT_FIELDS = (
    "max_message_length",
    "max_subscriptions",
    "max_limit",
    "max_event_tags",
    "max_subid_length",
    "idle_timeout",
    "auth_required",
    "payment_required",
    "restricted_writes",
    "created_at_lower_limit",
    "created_at_upper_limit",
    "min_pow_difficulty",
)
# Seed of relays proven NIP-42-auth-required for reads (client era
# 1402-1421 @1dace37). Membership seed only — live observations extend, and
# a fetched doc may disprove it (limits.auth_required is False).
KNOWN_AUTH_REQUIRED_READ_SEED = frozenset({"wss://aggr.nostr.land"})

_PER_AUTHOR_BYTES = 67  # authors-only REQ template math (37 B template)


def _canon_json(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def _norm(url):
    """Canonical relay key: strip one trailing '/' (NIP-11 canonical_url
    comparison uses the bare wss://host form)."""
    return (url or "").rstrip("/")


def _canonical_relay(relay_url, doc=None):
    canonical_url = (doc or {}).get("canonical_url")
    relay = canonical_url or (
        "wss://" + relay_url if "://" not in (relay_url or "") else relay_url
    )
    return _norm(relay)


class RelayCapability:
    """Canonical capability record (12-field limits + claims + observation).

    Field names/shape are pinned by the sentinel contract; tests build these
    from the shipped capability_record_fixtures via from_record()."""

    __slots__ = (
        "relay",
        "doc",
        "limits",
        "fees_admission_msats",
        "claims",
        "observed",
        "health",
        "fetched_at",
        "provenance",
    )

    def __init__(
        self,
        relay,
        doc,
        limits,
        fees_admission_msats,
        claims,
        observed,
        health,
        fetched_at,
        provenance,
    ):
        self.relay = relay
        self.doc = doc
        self.limits = limits
        self.fees_admission_msats = fees_admission_msats
        self.claims = claims
        self.observed = observed
        self.health = health
        self.fetched_at = fetched_at
        self.provenance = provenance

    # -- constructors -------------------------------------------------------
    @classmethod
    def from_doc(
        cls,
        relay_url,
        doc,
        *,
        fetched_at=None,
        health="unknown",
        fees=None,
        claims_partial=None,
        limits_partial=None,
        observed=None,
        provenance=None,
    ):
        """Normalize a fetched NIP-11 doc (doc=None -> default provenance:
        every limit None, claims {}, fetched_at None — the 'we know nothing
        yet' record, never a fabricated capability)."""
        limits = {f: None for f in LIMIT_FIELDS}
        for k, v in ((doc or {}).get("limitation") or {}).items():
            limits[k] = v  # exact NIP-11 field names; unknown keys ride along
        if limits_partial:
            for k, v in limits_partial.items():
                limits[k] = v
        supported = (doc or {}).get("supported_nips")
        if doc is not None or claims_partial is not None:
            claims = {
                k: bool(k in supported) if supported else False
                for k in WATCHED_CLAIM_KINDS
            }
        else:
            claims = {}
        if claims_partial:
            claims.update(claims_partial)
        if fees is None and doc and doc.get("fees", {}).get("admission"):
            adm = doc["fees"]["admission"][0]
            if adm.get("unit") == "msats":
                fees = adm["amount"]
        obs = {
            "auth_required_for": {},
            "unsupported": {},
            "rate_limited_ts": None,
            "payment_rejected_ts": None,
            "count_ok_ts": None,
        }
        if observed:
            obs.update(observed)
        return cls(
            _canonical_relay(relay_url, doc),
            copy.deepcopy(doc) if doc else None,
            limits,
            fees,
            claims,
            obs,
            health,
            fetched_at,
            provenance or ("nip11" if doc else "default"),
        )

    @classmethod
    def from_record(cls, record):
        """Rebuild from a canonical record dict (embedded fixture form).
        claims keys arrive as JSON strings and are normalized back to the int
        NIP numbers the ABI uses (from_doc builds them as ints)."""
        claims = {
            int(k): v
            for k, v in (record.get("claims") or {}).items()
            if str(k).lstrip("-").isdigit()
        }
        return cls(
            record["relay"],
            record.get("doc"),
            dict(record.get("limits") or {}),
            record.get("fees_admission_msats"),
            claims,
            dict(record.get("observed") or {}),
            record.get("health", "unknown"),
            record.get("fetched_at"),
            record.get("provenance", "default"),
        )

    def to_record(self):
        return {
            "relay": self.relay,
            "doc": self.doc,
            "limits": self.limits,
            "fees_admission_msats": self.fees_admission_msats,
            "claims": self.claims,
            "observed": self.observed,
            "health": self.health,
            "fetched_at": self.fetched_at,
            "provenance": self.provenance,
        }

    def with_overlay(self, overlay):
        """Return a copy with the session observation overlay merged in."""
        obs = dict(self.observed)
        obs.update(overlay)
        health = overlay.get("health", self.health)
        return RelayCapability(
            self.relay,
            self.doc,
            self.limits,
            self.fees_admission_msats,
            self.claims,
            obs,
            health,
            self.fetched_at,
            self.provenance,
        )


# --- session observation overlay (never persisted; resets with the session) -
_OVERLAY = {}  # canonical relay -> partial observed dict + health override


def _overlay_for(relay_url):
    return _OVERLAY.setdefault(_canonical_relay(relay_url), {})


def _stamp():
    return time.time()


def observe_ok(relay_url, accepted, message, kind=None):
    """Feed from the OK handler (client.py era-anchor 1571). Rejection reason
    prefixes classify into the overlay: 'payment-required' (any payment
    phrasing), 'auth-required', 'not supported'/'unsupported'."""
    msg = (message or "").lower()
    ov = _overlay_for(relay_url)
    if accepted:
        return
    auth_keys = ov.setdefault("auth_required_for", {})
    if "payment" in msg:
        ov["payment_rejected_ts"] = _stamp()
    elif "auth-required" in msg or "auth required" in msg or msg.startswith("auth"):
        if kind is not None:
            auth_keys[f"write:kind{kind}"] = _stamp()
        auth_keys["write:*"] = _stamp()
    elif "not supported" in msg or "unsupported" in msg:
        uns = ov.setdefault("unsupported", {})
        if kind is not None:
            uns[f"write:kind{kind}"] = _stamp()
        uns["write:*"] = _stamp()


def observe_closed(relay_url, reason, action_prefix="read"):
    """Feed from the CLOSED handler (client.py era-anchors 225-245): the
    CLOSED reasons this wave observes are 'auth-required:' and
    'unsupported:'/'not supported:' (plus rate-limited bookkeeping)."""
    msg = (reason or "").lower()
    ov = _overlay_for(relay_url)
    if "auth" in msg:
        ov.setdefault("auth_required_for", {})[f"{action_prefix}:*"] = _stamp()
    elif "unsupported" in msg or "not supported" in msg:
        ov.setdefault("unsupported", {})[f"{action_prefix}:*"] = _stamp()
    elif "rate-limited" in msg or "rate limited" in msg:
        ov["rate_limited_ts"] = _stamp()


def observe_count_ok(relay_url):
    """OQ3 pinned signal: a COUNT request that produced an OK-shaped response
    promotes count_supported() from 'claimed' to 'observed' for the session."""
    _overlay_for(relay_url)["count_ok_ts"] = _stamp()


def observe_unreachable(relay_url):
    """Connection failure: reads via this relay are denied until a later
    fetch reconnects it (read_allowed gate)."""
    _overlay_for(relay_url)["health"] = "unreachable"


def reset_session_state():
    """Test hook: drop all observation overlays."""
    _OVERLAY.clear()


# --- capability fetch / cache access ----------------------------------------


def capability(
    relay_url,
    *,
    opener=None,
    opener_factory=None,
    force=False,
    timeout=4,
    attempts=3,
    fetched_at=None,
):
    """Fetch + normalize the relay's NIP-11 capability (groups' TTL cache
    applies: a warm cache means no network even here). opener/opener_factory
    is the injected-network seam; production default is proxy_opener (SOCKS5).
    Fetch failure yields the default record (S6 provenance), never a guess."""
    from . import groups

    url = _norm(relay_url)
    if opener is None:
        factory = opener_factory or _default_opener_factory()
        opener = factory()
    doc = groups.fetch_nip11(
        url, opener=opener, timeout=timeout, attempts=attempts, force=force
    )
    if doc is None:
        return _merged(RelayCapability.from_doc(url, None))
    at = fetched_at if fetched_at is not None else time.time()
    return _merged(RelayCapability.from_doc(url, doc, fetched_at=at))


def _default_opener_factory():
    def factory():
        from .proxy_opener import proxy_opener

        return proxy_opener()

    return factory


def cached_capability(relay_url):
    """Network-free capability read: groups' success-only NIP-11 cache (the
    one cache) plus the session overlay; a miss is the default record."""
    from . import groups

    url = _norm(relay_url)
    hit = groups.peek_nip11(url)
    if hit is None:
        return _merged(RelayCapability.from_doc(url, None))
    doc, ts = hit
    return _merged(RelayCapability.from_doc(url, doc, fetched_at=ts))


def _merged(cap):
    overlay = _OVERLAY.get(cap.relay)
    return cap.with_overlay(overlay) if overlay else cap


# --- gates -------------------------------------------------------------------


def write_allowed(cap, event, now_ts=None):
    """(allowed, reason) in the frozen gate order 1-6. Gate 4 (max_event_tags)
    is a BACKSTOP: the nip51 planner shards first, so a planner-produced
    event passing gate 4 is the normal path, not the workaround."""
    lim = cap.limits
    if cap.observed.get("payment_rejected_ts") is not None or lim.get(
        "payment_required"
    ):
        return (False, "payment_required")
    if lim.get("restricted_writes"):
        return (False, "restricted_writes")
    ak = f"write:kind{event['kind']}"
    auth_keys = cap.observed.get("auth_required_for") or {}
    if ak in auth_keys or "write:*" in auth_keys:
        return (False, "auth_required")
    max_tags = lim.get("max_event_tags")
    if isinstance(max_tags, int) and len(event.get("tags") or []) > max_tags:
        return (False, "max_event_tags")
    max_len = lim.get("max_message_length")
    if isinstance(max_len, int) and event_json_len(event) > max_len:
        return (False, "max_message_length")
    now = now_ts if now_ts is not None else int(time.time())
    lo, up = lim.get("created_at_lower_limit"), lim.get("created_at_upper_limit")
    created = event.get("created_at")
    if isinstance(lo, int) and isinstance(created, int) and created < lo:
        return (False, "created_at_out_of_range")
    if isinstance(up, int) and isinstance(created, int) and created > now + up:
        return (False, "created_at_out_of_range")
    return (True, None)


def read_allowed(cap, action):
    """(allowed, reason) for a read action ('read:*' generic, 'read:kindN'
    specific). Seed membership (KNOWN_AUTH_REQUIRED_READ_SEED) denies unless
    a fetched doc disproves it (limits.auth_required is False); a live CLOSED
    'auth-required' observation denies; health 'unreachable' denies."""
    auth_keys = cap.observed.get("auth_required_for") or {}
    if action in auth_keys or "read:*" in auth_keys:
        return (False, "auth_required")
    if cap.relay in KNOWN_AUTH_REQUIRED_READ_SEED or cap.relay in _seed_membership():
        disproves = cap.doc is not None and cap.limits.get("auth_required") is False
        if not disproves:
            return (False, "auth_required")
    if cap.health == "unreachable":
        return (False, "unreachable")
    return (True, None)


def _seed_membership():
    """relay_entries' live seed set (single source of truth @1dace37:22).
    Import-guarded so the sentinel stays importable in isolation."""
    try:
        from .relay_entries import KNOWN_AUTH_REQUIRED_READ

        return KNOWN_AUTH_REQUIRED_READ
    except Exception:
        return frozenset()


def count_supported(cap, action_key, live_count_seen=False):
    """Tri-state for COUNT support: claims gate first (NIP-11 supported_nips
    45), then live 'unsupported' observations, then OQ3's observed signal
    (observe_count_ok / live_count_seen), else 'claimed'."""
    if not cap.claims.get(45):
        return "none"
    uns = cap.observed.get("unsupported") or {}
    if "count:*" in uns or action_key in uns:
        return "none"
    if live_count_seen or cap.observed.get("count_ok_ts") is not None:
        return "observed"
    return "claimed"


# --- adapter shims (pinned: raw advertised value or None) -------------------


def sentinel_max_event_tags(relay_url):
    """Raw advertised max_event_tags (NIP-11 limitation) or None. No DEFAULT
    substitution here — the fallback belongs to the nip51 planner's cap_used."""
    return cached_capability(relay_url).limits.get("max_event_tags")


def can_write(relay_url):
    """Relay-level writability from gates 1-3 only (payment / restricted /
    observed write auth). Event-level gates 4-6 belong to write_allowed."""
    cap = cached_capability(relay_url)
    lim = cap.limits
    if cap.observed.get("payment_rejected_ts") is not None or lim.get(
        "payment_required"
    ):
        return False
    if lim.get("restricted_writes"):
        return False
    if "write:*" in (cap.observed.get("auth_required_for") or {}):
        return False
    return True


# --- subscribe guard: chunk planning (frozen semantics) ---------------------


def budget(cap):
    """Planning budget: declared max_message_length or the SAFE_FLOOR, minus
    SAFETY_MARGIN headroom. The floor is planning-only, never a capability."""
    declared = cap.limits.get("max_message_length")
    return (declared if isinstance(declared, int) else SAFE_FLOOR) - SAFETY_MARGIN


def req_wire(sub_id, filters):
    """Compact REQ line (contract req_line serialization pin)."""
    flist = filters if isinstance(filters, list) else [filters]
    return _canon_json(["REQ", sub_id] + flist)


def clamp_sub_id(base, max_len=SUB_ID_MAX_LEN):
    """nip01_sub_id semantics + additive max_len (client.py @1dace37:81-99).
    An id that fits is returned unchanged (idempotent); an over-long id keeps
    its leading 'prefix_' label and replaces the body with a sha256 slice."""
    if len(base) <= max_len:
        return base
    cut = base.find("_")
    prefix = base[: cut + 1] if cut >= 0 else ""
    budget_len = max(0, max_len - len(prefix))
    return prefix + hashlib.sha256(base.encode("utf-8")).hexdigest()[:budget_len]


def chunk_base_id(base):
    """Chunk group base id: clamp at SUB_ID_MAX_LEN - CHUNK_RESERVE so every
    '_NN' chunk suffix stays NIP-01-legal."""
    return clamp_sub_id(base, SUB_ID_MAX_LEN - CHUNK_RESERVE)


def plan_chunks(sub_id, filters, cap):
    """contract §subscribe_guard: an authors-heavy REQ is split with the
    authors list in ORIGINAL ORDER, every other filter field replicated
    verbatim. Returns [(chunk_sub_id, req_wire)] — the caller sends each wire
    as-is. A single-filter REQ that fits the budget passes through
    byte-identical (R1); multi-filter REQs never chunk (P1 template is
    single-filter authors-only)."""
    chunks, _meta = chunk_plan(sub_id, filters, cap)
    return chunks


def chunk_plan(sub_id, filters, cap):
    """plan_chunks plus the decision metadata the vectors pin
    (budget / template_bytes / per_chunk / per-chunk author counts)."""
    flist = filters if isinstance(filters, list) else [filters]
    full_wire = req_wire(clamp_sub_id(sub_id, SUB_ID_MAX_LEN), flist)
    b = budget(cap)
    meta = {"budget": b, "template_bytes": None, "per_chunk": None, "chunks": []}
    if len(flist) != 1 or not isinstance(flist[0], dict) or "authors" not in flist[0]:
        # Not the authors-only template: pass the REQ through unchanged.
        meta["chunks"].append(
            {
                "sub_id": clamp_sub_id(sub_id, SUB_ID_MAX_LEN),
                "req_bytes": len(full_wire.encode("utf-8")),
            }
        )
        return [(clamp_sub_id(sub_id, SUB_ID_MAX_LEN), full_wire)], meta

    authors = flist[0]["authors"]
    others = {k: v for k, v in flist[0].items() if k != "authors"}
    template = len(req_wire(sub_id, [{**others, "authors": []}]).encode("utf-8"))
    meta["template_bytes"] = template
    per_chunk = max(1, (b - template) // _PER_AUTHOR_BYTES)
    meta["per_chunk"] = per_chunk
    if len(authors) <= per_chunk:
        # R1: fits in one REQ -> unchanged id, unchanged bytes.
        meta["chunks"].append(
            {
                "sub_id": clamp_sub_id(sub_id, SUB_ID_MAX_LEN),
                "authors": len(authors),
                "req_bytes": len(full_wire.encode("utf-8")),
                "req_sha256": hashlib.sha256(full_wire.encode("utf-8")).hexdigest(),
            }
        )
        return [(clamp_sub_id(sub_id, SUB_ID_MAX_LEN), full_wire)], meta

    # Subscription-count guard: chunks must also fit max_subscriptions
    # (undeclared relays plan at MAX_SUBSCRIPTIONS_DEFAULT).
    max_subs = cap.limits.get("max_subscriptions")
    max_subs = (
        max_subs
        if isinstance(max_subs, int) and max_subs > 0
        else MAX_SUBSCRIPTIONS_DEFAULT
    )
    if -(-len(authors) // per_chunk) > max_subs:
        per_chunk = -(-len(authors) // max_subs)

    base = chunk_base_id(sub_id)
    max_id = min(SUB_ID_MAX_LEN, cap.limits.get("max_subid_length") or SUB_ID_MAX_LEN)
    out = []
    for i in range(0, len(authors), per_chunk):
        idx = i // per_chunk
        cid = base if idx == 0 else f"{base}_{idx:02d}"
        chunk_filter = {"authors": authors[i : i + per_chunk], **others}
        wire = req_wire(cid, [chunk_filter])
        assert (
            len(wire.encode("utf-8")) <= b or len(authors) > per_chunk * max_subs
        ), f"chunk {idx} over budget"
        assert len(cid) <= max_id, f"chunk id {cid} > {max_id}"
        out.append((cid, wire))
        meta["chunks"].append(
            {
                "sub_id": cid,
                "authors": len(chunk_filter["authors"]),
                "req_bytes": len(wire.encode("utf-8")),
                "req_sha256": hashlib.sha256(wire.encode("utf-8")).hexdigest(),
            }
        )
    return out, meta


def event_json_len(ev):
    """Serialized EVENT message length (gate 5 input), pinned wire order;
    id/sig count when present."""
    ordered = {
        k: ev[k]
        for k in ("pubkey", "kind", "created_at", "tags", "content", "id", "sig")
        if k in ev
    }
    return len(_canon_json(["EVENT", ordered]).encode("utf-8"))
