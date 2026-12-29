"""RELAY-AUTOSYNC: pure diff/merge rule for periodic two-way drift sync
between the local relay entry model and the account's published kind-10002.

The client arms a timer (login + every N minutes, config key
``relay_sync_interval_min`` in config.json, default 15); each tick REQs the
account's newest kind-10002 and feeds the parsed list through
:func:`reconcile` together with the local effective entries, the per-url
local change stamps and the local deletion tombstones. The returned plan is
applied by ``NostrClient._autosync_reconcile``.

MERGE RULE (last-write-wins per relay; the single documented contract):

* Clocks. The remote clock is the kind-10002 event's ``created_at``. The
  local clock is a per-url stamp recorded by the client whenever the user
  mutates that relay (add / roles / park / remove→tombstone). Entries with
  no stamp (created before this feature) count as ``0`` — ancient, so a
  newer remote event wins their conflicts.
* Wire projection. Only the NIP-65 surface is compared: url -> subset of
  {read, write} (dm counts as write), for ENABLED entries that
  ``relay10002_tags`` would actually advertise. Local-only metadata
  (search/sync roles, parking, the global flag) never participates in the
  comparison, so it can never cause a publish loop between two clients.
* Preserved entries. Global entries and sync-role entries are device /
  local policy state (same preservation rule as ``replace_from_profile``):
  reconcile never adds, updates, removes or tombstones them, and their
  divergence from the remote list never triggers a re-publish (two clients
  with different global sets must not ping-pong events).
* Per url in (remote ∪ local):
    - both, same wire roles            -> no-op
    - both, roles differ, remote newer -> remote wins ONLY if its roles are
      a superset (pure capability grant). Stripping a read/write the local
      client has is destructive: keep local, record a CONFLICT (requirement
      4: log/notify, never guess).
    - both, roles differ, local newer  -> keep local, publish
    - remote only, newer than tombstone-> add (drift from another client)
    - remote only, tombstone newer     -> stay deleted, publish (the local
      delete had not reached the wire yet)
    - local only, local stamp newer    -> local addition, publish
    - local only, remote newer (remote deleted it): default [read, write]
      flags -> remove; custom flags -> CONFLICT, keep local (requirement 4).
* Publish. The plan sets ``publish`` when the applied result differs from
  the remote wire projection (any add/update/remove applied, or a
  local-wins divergence). Conflicts held back never publish on their own —
  reasserting local would silently outvote the other device, which is
  exactly the guess requirement 4 forbids. The manual Import (replace)
  button stays the user's override.
"""

DEFAULT_SYNC_INTERVAL_MIN = 15
FIRST_TICK_DELAY_S = 60

_WIRE_ROLES = ("read", "write")


def wire_roles(roles):
    """The NIP-65 surface of an entry's roles: frozenset ⊆ {read, write},
    with dm folded into write (a DM relay is a write outbox)."""
    roles = set(roles or [])
    out = {r for r in _WIRE_ROLES if r in roles}
    if "dm" in roles:
        out.add("write")
    return frozenset(out)


def is_preserved(entry):
    """Global / sync-role entries are never reconciled (device + local
    policy state, same preservation rule as replace_from_profile)."""
    return bool(entry.get("global")) or "sync" in (entry.get("roles") or [])


def wire_projection(entries):
    """url -> wire roles for entries relay10002_tags would advertise
    (enabled, carrying at least one read/write/dm role)."""
    proj = {}
    for e in entries or []:
        if not e.get("enabled", True):
            continue
        wr = wire_roles(e.get("roles"))
        if wr:
            proj[e["url"]] = wr
    return proj


def reconcile(local_entries, remote_entries, remote_ts, local_ts, tombstones):
    """Compute the drift-sync plan. Pure: no clock reads, no I/O.

    local_entries  effective entries (account ∪ global), dicts with
                   url/roles/enabled/global.
    remote_entries parse_10002_tags output for the newest own kind-10002.
    remote_ts      that event's created_at (int).
    local_ts       {url: int} per-url local change stamps.
    tombstones     {url: int} local deletion stamps.

    Returns {"add": [entry...], "update": [{"url", "roles", "enabled"}],
             "remove": [url...], "prune_tombstones": [url...],
             "conflicts": [{"url", "reason"}], "publish": bool}.
    """
    remote_ts = int(remote_ts or 0)
    local_ts = local_ts or {}
    tombstones = tombstones or {}

    remote = {}
    for e in remote_entries or []:
        wr = wire_roles(e.get("roles"))
        if wr:
            remote[e["url"]] = wr

    local_all = {}  # every non-preserved local entry (incl. parked/search-only)
    preserved = set()
    for e in local_entries or []:
        if is_preserved(e):
            preserved.add(e["url"])
            continue
        local_all[e["url"]] = e

    add, update, remove, prune, conflicts = [], [], [], [], []
    publish = False
    default_wire = frozenset({"read", "write"})

    for url in list(remote) + [u for u in local_all if u not in remote]:
        if url in preserved:
            continue
        rwr = remote.get(url)
        entry = local_all.get(url)
        lts = int(local_ts.get(url, 0) or 0)
        if rwr is not None and entry is not None:
            lwr = wire_projection([entry]).get(url, frozenset())
            if lwr == rwr and entry.get("enabled", True):
                continue
            if not entry.get("enabled", True):
                # Parked locally: the park is a local change with a stamp.
                if lts >= remote_ts:
                    publish = True  # unpublished local park: wire must drop it
                else:
                    keep = set(entry["roles"]) - {"read", "write", "dm"}
                    update.append(
                        {"url": url, "roles": sorted(rwr | keep), "enabled": True}
                    )
                continue
            if remote_ts > lts:
                if rwr >= lwr:
                    update.append(
                        {
                            "url": url,
                            "roles": sorted(rwr | (set(entry["roles"]) & {"dm"})),
                            "enabled": True,
                        }
                    )
                else:
                    conflicts.append(
                        {"url": url, "reason": "flags differ from another device"}
                    )
            else:
                publish = True
        elif rwr is not None:
            tomb_ts = int(tombstones.get(url, 0) or 0)
            if remote_ts > tomb_ts:
                add.append({"url": url, "roles": sorted(rwr), "enabled": True})
                if url in tombstones:
                    prune.append(url)
            else:
                publish = True  # local delete not yet on the wire
        else:
            if not entry.get("enabled", True) or not wire_projection([entry]):
                continue  # parked / search-only: nothing on the wire to sync
            if lts > remote_ts:
                publish = True  # local addition not yet (or not fully) published
            elif wire_projection([entry])[url] == default_wire:
                remove.append(url)  # remote deleted it after our last change
            else:
                conflicts.append(
                    {
                        "url": url,
                        "reason": "removed on another device but has custom flags",
                    }
                )

    if add or update or remove:
        publish = True
    return {
        "add": add,
        "update": update,
        "remove": remove,
        "prune_tombstones": prune,
        "conflicts": conflicts,
        "publish": publish,
    }


def conflict_summary(conflicts):
    """One-toast summary (requirement 4: at most one toast, never a guess)."""
    n = len(conflicts or [])
    if n <= 0:
        return ""
    if n == 1:
        url = conflicts[0]["url"]
        return f"Relay {url} differs from another device — kept local. Use Import to override."
    return (
        f"{n} relays differ from another device — kept local. "
        "Use Import to override."
    )
