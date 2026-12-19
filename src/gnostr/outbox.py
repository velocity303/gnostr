"""GNOSTR-OUTBOX: NIP-65 outbox read model (pure logic, gi-free).

Instead of blasting every subscription to every relay, resolve WHERE to
read per author: fetch the author's kind-10002, extract the NIP-65
WRITE-marked relays (relay_entries.parse_10002_tags is the single marker
parser), TTL-cache per author, and target reads there. The general read
set stays the fallback on timeout, and the whole feature is gated behind
the `outbox-mode` GSettings toggle (default OFF: flat mode is untouched
until this is proven on real hardware).

This module holds only the GTK-free parts — the TTL cache contract, the
marker->write-relay extraction, the following-feed fan-out budget, and
the settings access. The network choreography (REQ, waiters, timeout)
lives in NostrClient next to the kind-10050 resolver it mirrors.
"""

import time

APP_ID = "tech.livingonlinux.gnostr"

# Same TTL as the kind-10050 DM-relay cache (client.DM_RELAY_TTL): an hour
# of "we know where this author writes" per author, positive results only.
OUTBOX_TTL_S = 3600.0

# Resolve budget in ms — mirrors the NIP-11 5 s budget pattern (groups.
# NIP11_BUDGET_S): relays without the author's 10002 answer only with EOSE,
# so the timeout IS the "no 10002" signal, never a hang.
OUTBOX_TIMEOUT_MS = 5000

# Well-known NIP-65 indexers queried in addition to the user's own read
# relays — they aggregate kind-10002 for the whole network, so an author
# who publishes nowhere we're connected to is still locatable.
FALLBACK_INDEXERS = ("wss://purplepag.es", "wss://indexer.coracle.social")

# Hard socket budget for the following feed in outbox mode: the fan-out
# plan never targets more than this many distinct relays (the general read
# set counts toward it), so a 300-author follow list cannot explode to
# 100 sockets on the Librem 5.
FOLLOW_FANOUT_CAP = 8

# key -> GVariant type code (must match data/tech.livingonlinux.gnostr.gschema.xml)
_OUTBOX_KEYS = {"outbox-mode": "b"}

DEFAULT_OUTBOX_MODE = False

_DEFAULTS = {"outbox-mode": DEFAULT_OUTBOX_MODE}


# --- marker -> write relays -------------------------------------------------


def write_relays_from_roles(roles_map):
    """Write-role urls from a get_peer_relay_roles() map (url -> roles),
    order preserved. A 10002 with only read markers yields [] — the author
    explicitly publishes nowhere we should read from, so the caller keeps
    using the general read set."""
    if not isinstance(roles_map, dict):
        return []
    return [u for u, roles in roles_map.items() if "write" in (roles or [])]


# --- TTL cache contract (client holds the dict: pk -> (ts, [urls])) --------


def outbox_cache_get(cache, pubkey, now=None):
    """Fresh write-relay list for `pubkey`, or None. Negatives are never
    cached (a peer can add a 10002 at any time), so a miss always means
    'ask again'."""
    hit = cache.get(pubkey)
    if hit is None:
        return None
    ts, urls = hit
    if (time.time() if now is None else now) - ts >= OUTBOX_TTL_S:
        return None
    return list(urls)


def outbox_cache_put(cache, pubkey, urls, now=None):
    """Cache a positive resolution (TTL OUTBOX_TTL_S). Empty lists are not
    cached — same negative rule as the 10050 cache."""
    if not urls:
        return
    cache[pubkey] = (time.time() if now is None else now, list(urls))


# --- following-feed fan-out budget -----------------------------------------


def plan_follow_fanout(authors, resolved, general_read_urls, cap=FOLLOW_FANOUT_CAP):
    """Bucket followed authors onto relays for the following feed.

    authors: ordered followed pubkeys. resolved: {pubkey: [write urls]}
    (fresh cache hits only — unresolved authors are NOT guessed).
    general_read_urls: the client's read-role set; always included (those
    sockets already exist) and it carries every unresolved author.

    Non-general write relays are ranked by how many followed authors list
    them; the top ones join the plan until `cap` distinct relays are
    selected. Each resolved author is assigned to the single highest-ranked
    selected relay that lists them (one REQ copy per author); anyone left
    over rides the general read set. Returns {relay_url: [authors]} —
    distinct urls <= max(cap, len(general_read_urls))."""
    general = list(dict.fromkeys(u for u in (general_read_urls or []) if u))
    authors = [a for a in dict.fromkeys(authors or []) if a]
    if not authors:
        return {}
    # Rank non-general write relays by author frequency (first-seen order
    # breaks ties, so the plan is deterministic for a given input order).
    counts = {}
    order = []
    for pk in authors:
        seen = set()
        for u in resolved.get(pk) or []:
            if not u or u in general or u in seen:
                continue
            seen.add(u)
            if u not in counts:
                counts[u] = 0
                order.append(u)
            counts[u] += 1
    ranked = sorted(order, key=lambda u: (-counts[u], order.index(u)))
    selected = list(general)
    for u in ranked:
        if len(selected) >= cap:
            break
        selected.append(u)
    sel = set(selected)
    plan = {}
    for pk in authors:
        urls = resolved.get(pk) or []
        target = next((u for u in urls if u in sel), None)
        for u in ([target] if target else general):
            plan.setdefault(u, []).append(pk)
    return plan


# --- settings (hard-fallback GSettings, shield_settings pattern) -----------


def _settings():
    """Gio.Settings for the app schema, or None when unavailable."""
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio

        # Missing-schema probe before Settings.new (fatal GLib abort);
        # see trust_settings._settings.
        source = Gio.SettingsSchemaSource.get_default()
        if source is None or source.lookup(APP_ID, True) is None:
            return None
        return Gio.Settings.new(APP_ID)
    except Exception:
        return None


def outbox_get(key, fallback=None):
    """GSettings read with a hard fallback. Unknown keys raise KeyError.
    Non-bool reads (mocked-gi test environments return Mocks) fall back —
    outbox mode must never default ON by accident."""
    if fallback is None:
        fallback = _DEFAULTS[key]
    else:
        _OUTBOX_KEYS[key]  # KeyError guard for unknown keys
    s = _settings()
    if s is None:
        return fallback
    try:
        kind = _OUTBOX_KEYS[key]
        if kind == "b":
            val = s.get_boolean(key)
            return val if isinstance(val, bool) else fallback
        if kind == "i":
            val = s.get_int(key)
            return val if isinstance(val, int) else fallback
        val = s.get_string(key)
        return val if isinstance(val, str) and val else fallback
    except Exception:
        return fallback


def outbox_set(key, value):
    """GSettings write. False when the schema is unavailable so the UI can
    report 'could not persist'."""
    s = _settings()
    if s is None:
        return False
    try:
        kind = _OUTBOX_KEYS[key]
        if kind == "b":
            s.set_boolean(key, bool(value))
        elif kind == "i":
            s.set_int(key, int(value))
        else:
            s.set_string(key, str(value))
        return True
    except Exception:
        return False
