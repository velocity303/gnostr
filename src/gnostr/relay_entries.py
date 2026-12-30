"""Relay entry data model (spec docs/specs/relays-and-settings-v1.md section A).

Pure GTK-free helpers for the ``relay_entries`` config list: ordered
per-relay entries ``{"url": str, "roles": [...], "enabled": bool}``. Roles are
``read`` (REQ/feed queries), ``write`` (publishes), ``dm`` (DM targeting),
``search`` (NIP-50 text-search routing — a LOCAL flag; kind-10002 markers
carry only NIP-65 read/write) and ``sync`` (the backup set for the user's own
replaceable/addressable lists — kinds 3/10002/10050/10000/30078; a LOCAL flag
with no wire marker, spec relay-roles-v2 §2.4);
list order is the user's preference order (display + fallback order);
``enabled: false`` parks an entry (kept, never connects).

NostrClient owns the live list; this module owns the shapes and rules so they
are unit-testable without GObject/GTK (same contract as proxy_settings.py).
"""

RELAY_ROLES = ("read", "write", "dm", "search", "sync")
DEFAULT_ROLES = ["read", "write"]

# relay-roles-v2 §2.4: the "sync family" — the user's own replaceable /
# addressable list kinds. When any relay carries the `sync` role these publish
# to the sync set; otherwise they fall back to the `write` set (unchanged v1
# behavior). The fallback is decided on the ROLE CONFIG, not connectivity: a
# configured-but-offline sync relay keeps private list data off the public
# write relays (the whole point of the role); the publish-retry machinery
# reconnects it on demand.
SYNC_FAMILY_KINDS = frozenset({3, 10002, 10050, 10000, 30078})

# NIP-50 search capability lives in the LOCAL role model, not in NIP-65
# markers (kind-10002 knows only read/write). GNOSTR-RELAY-ROLES card:
# these relays are opt-in seeds surfaced in Settings; they are NEVER
# auto-added to a user's list.
DEFAULT_SEARCH_RELAYS = ["wss://relay.ditto.pub", "wss://search.nos.today"]

# NIPW-P3-FIX-3 (Bug B): relays documented to demand NIP-42 AUTH for REQs
# while gnostr v1 never completes AUTH. Read-role routing pre-skips them so
# the communities glist snapshot never bounces (FLX1 round 3 logged
# 'sub_close relay=wss://aggr.nostr.land sub=glist_self result=fail
# reason=auth-required' on every visit). Write role is untouched: joins
# and publishes must still reach these relays.
KNOWN_AUTH_REQUIRED_READ = frozenset({"wss://aggr.nostr.land"})


def clean_relay_order(raw):
    """GNOSTR-RELAYCFG-R4 (spec relay-config-ordering-truth-v1 §2): coerce a
    raw config ``relay_order`` value into a clean url list — strings only,
    stripped, trailing slash dropped, duplicates collapsed (first wins).
    Empty/None/bogus -> [] which means "no explicit order" (today's implicit
    order). Membership is NOT validated: stale urls are harmless sort keys and
    a re-added relay keeps its old rank."""
    if not isinstance(raw, list):
        return []
    out = []
    seen = set()
    for u in raw:
        if not isinstance(u, str):
            continue
        u = u.strip().rstrip("/")
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def normalize_roles(roles):
    """Canonical-order role list (read, write, dm, search, sync); unknown
    entries dropped, empty/None -> []."""
    if not roles:
        return []
    wanted = {str(r) for r in roles}
    return [r for r in RELAY_ROLES if r in wanted]


def make_entry(url, roles=None, enabled=True):
    """Build one entry; empty/invalid roles fall back to the default
    [read, write] (spec: default for new relays)."""
    return {
        "url": str(url).strip().rstrip("/"),
        "roles": normalize_roles(roles) or list(DEFAULT_ROLES),
        "enabled": bool(enabled),
    }


def normalize_entry(raw):
    """Coerce one config dict into an entry, or None when unusable."""
    if not isinstance(raw, dict):
        return None
    url = str(raw.get("url") or "").strip().rstrip("/")
    if not url:
        return None
    roles = normalize_roles(raw.get("roles")) or list(DEFAULT_ROLES)
    entry = {"url": url, "roles": roles, "enabled": bool(raw.get("enabled", True))}
    # multi-account-switching-v1 §C: `global` is a LOCAL flag (device state,
    # same nature as search/sync — never a wire marker). It must survive
    # normalization or a config reload silently un-flags the entry.
    if raw.get("global"):
        entry["global"] = True
    return entry


def normalize_entries(raw_list):
    """Normalize a config ``relay_entries`` list; dedupe by url (first wins)."""
    out = []
    seen = set()
    for raw in raw_list or []:
        entry = normalize_entry(raw)
        if entry and entry["url"] not in seen:
            seen.add(entry["url"])
            out.append(entry)
    return out


def entries_from_legacy(relays):
    """Migration from the flat legacy ``relays`` list: sorted for
    determinism, default roles, all enabled (spec section A)."""
    urls = sorted({str(u).strip().rstrip("/") for u in relays or [] if str(u).strip()})
    return [make_entry(u) for u in urls]


def entry_for(entries, url):
    """The entry for `url`, or None."""
    url = str(url).rstrip("/")
    for e in entries or []:
        if e.get("url") == url:
            return e
    return None


def enabled_urls(entries):
    """Urls of enabled entries, in preference order."""
    return [e["url"] for e in entries or [] if e.get("enabled", True)]


def urls_for_role(entries, role):
    """Enabled urls carrying `role`, in preference order (order = priority
    for fallback and display)."""
    return [
        e["url"]
        for e in entries or []
        if e.get("enabled", True) and role in (e.get("roles") or [])
    ]


def relay10002_tags(entries):
    """NIP-65 kind-10002 r-tags from entry roles: plain ["r", url] when a
    relay serves both read and write, ["r", url, "read"] / ["r", url,
    "write"] otherwise. A `dm` role counts as write (DMs are published
    there). Parked (enabled=false) entries are not advertised.

    RELAY-GLOBAL-FIX: global entries ARE advertised — callers pass the
    merged effective set (account ∪ global) so the app's effective relay
    set and the published 10002 converge. The `global` flag itself stays
    local metadata: it is never emitted as a wire marker, so other clients
    see the relay, not the device-level flag."""
    tags = []
    for e in entries or []:
        if not e.get("enabled", True):
            continue
        roles = set(e.get("roles") or [])
        has_read = "read" in roles
        has_write = ("write" in roles) or ("dm" in roles)
        if not has_read and not has_write:
            # search-only (or roleless): nothing NIP-65 to announce. Falling
            # into the write branch here would advertise a search relay as a
            # write outbox, misrouting other clients' posts (GNOSTR-RELAY-ROLES).
            continue
        if has_read and has_write:
            tags.append(["r", e["url"]])
        elif has_read:
            tags.append(["r", e["url"], "read"])
        else:
            tags.append(["r", e["url"], "write"])
    return tags


def coerce_items(items):
    """Normalize import sources into entries: a plain url string gets default
    roles; a dict (e.g. parsed from NIP-65 markers) keeps its parsed roles."""
    out = []
    for it in items or []:
        if isinstance(it, dict):
            out.append(it)
        else:
            out.append({"url": it})
    return normalize_entries(out)


def parse_10002_tags(tags):
    """Parse NIP-65 markers back out of kind-10002 `r` tags (GNOSTR-RELAY-ROLES).

    [\"r\", url]          -> read + write (NIP-65: no marker = both)
    [\"r\", url, \"read\"]  -> read only
    [\"r\", url, \"write\"] -> write only
    A url repeated with several markers accumulates the union. Unknown
    markers are ignored (treated like no marker: read+write). Anything that
    is not a usable ws:// url is skipped. Returns normalized entries in
    first-seen order — usable directly as import_relays_from_profile input.
    """
    by_url = {}
    order = []
    for t in tags or []:
        if not isinstance(t, (list, tuple)) or len(t) < 2 or t[0] != "r":
            continue
        url = str(t[1] or "").strip().rstrip("/")
        if not url.startswith("ws"):
            continue
        marker = str(t[2]) if len(t) > 2 else ""
        if marker == "read":
            roles = ["read"]
        elif marker == "write":
            roles = ["write"]
        else:
            roles = list(DEFAULT_ROLES)
        if url not in by_url:
            by_url[url] = set()
            order.append(url)
        by_url[url].update(roles)
    return [
        {
            "url": url,
            "roles": [r for r in RELAY_ROLES if r in by_url[url]],
            "enabled": True,
        }
        for url in order
        if by_url[url]
    ]


def merge_imported(entries, urls):
    """Import-from-profile merge: new ws:// relays append (roles from the
    parsed NIP-65 marker when the source carries one, else default roles);
    existing entries keep their roles and order (spec section A). Items may
    be plain urls or parse_10002_tags entries. Returns the urls that were
    added."""
    existing = {e["url"] for e in entries or []}
    added = []
    for e in coerce_items(urls):
        u = e["url"]
        if u.startswith("ws") and u not in existing:
            entry = make_entry(u)
            if e.get("roles"):
                entry["roles"] = e["roles"]
            entries.append(entry)
            existing.add(u)
            added.append(u)
    return added


def replace_from_profile(entries, urls):
    """Import-from-profile REPLACE: local entries become exactly the profile
    list (marker-parsed roles where the source carries them, else default
    roles, profile order). An empty/invalid profile list is a no-op — never
    wipe a working config on a failed fetch. Returns (added, removed) url
    lists.

    multi-account-switching-v1 §C/§D: entries flagged `global` or carrying
    the `sync` role are NEVER removed by a replace — they are local policy
    (device state / explicit sync routing), not part of the account's
    profile set. A profile url colliding with a preserved url is skipped
    (the local entry keeps its roles)."""
    wanted = []
    seen = set()
    for e in coerce_items(urls):
        u = e["url"]
        if u.startswith("ws") and u not in seen:
            seen.add(u)
            wanted.append(e)
    if not wanted:
        return ([], [])
    preserved = [
        e for e in entries or [] if e.get("global") or "sync" in (e.get("roles") or [])
    ]
    preserved_urls = {e["url"] for e in preserved}
    existing = {e["url"] for e in entries or []}
    added = [
        e["url"]
        for e in wanted
        if e["url"] not in existing and e["url"] not in preserved_urls
    ]
    removed = [u for u in existing if u not in seen and u not in preserved_urls]
    rebuilt = list(preserved)
    rebuilt.extend(
        make_entry(e["url"], roles=e.get("roles") or None)
        for e in wanted
        if e["url"] not in preserved_urls
    )
    entries[:] = rebuilt
    return (added, removed)
