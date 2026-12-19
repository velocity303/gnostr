"""NIP-78 (kind 30078) private app-data sync with NIP-44 self-encryption.

Spec: nipw2026-11-appdata-sync-v1 (Briefcase: gnostr-scopes/nipw-2026-11-23-proposals.md §P2).

Syncs device-local app state (column layout, notification read watermarks,
draft pointers) between Librem 5 and desktop WITHOUT any server trust:

* every payload is written as an addressable kind-30078 event with the
  NIP-78-mandated ``d`` tag (``d = "gnostr_<ns>_v1"``);
* ``content`` is ALWAYS ``base64(NIP-44(self_priv -> self_pub, canonical_json))``
  — live probes showed public relays do NOT gate 30078 with NIP-42 AUTH, so
  plaintext there is effectively public: NEVER store plaintext (spec RELAY
  REALITY + orchestrator decision);
* the NIP-44 conversation key is self->self ECDH: x(s^2 * G), which is not
  derivable from the public pubkey;
* startup sync is one snapshot REQ ``{"kinds":[30078],"authors":[self],
  "limit":50}`` — snapshot=True auto-closes on EOSE and never disturbs a
  live feed sub (house pattern from the DM poll);
* merge is last-writer-wins on ``created_at`` per ``d``; the deterministic
  tiebreak for equal ``d``+``created_at`` is the LEXICOGRAPHICALLY SMALLER
  event id (documented, tested);
* ingest REJECTS unsigned events (NIP-01 id recompute + BIP-340 verify via
  the house verifier in zaps.request) and events missing the ``d`` tag
  (NIP-78 requirement);
* publish routing (spec relay-roles-v2 §2.4): the sync-role relay set when
  any relay carries the ``sync`` role — else the current write-relay set via
  ``NostrClient.publish`` (sync if any, else write).

Public mute lists stay kind 10000 (NIP-51) — they are NOT app data and
never go through this module.

GTK-free core: imports only stdlib + gnostr.nip44 / nostr_utils /
relay_entries / zaps.request (pure-protocol). Runs headless under pytest
with gi mocked (tests/test_appdata.py). The debounce timer is injectable:
the app passes a GLib-based factory so the publish lands on the main loop,
tests use a manual one; the default is a daemon threading.Timer.

v1 keeps the merged map in memory and persists the ENCRYPTED event through
an injected Database (``save_event`` lands the ciphertext row in the generic
events table; ``get_event_by_a`` re-hydrates it after restart). Nothing here
writes plaintext to disk.
"""

import json
import re
import threading
import time

from gnostr import nip44, nostr_utils, relay_entries
from gnostr.zaps.request import verify_event_sig

APPDATA_KIND = 30078
SUB_ID = "appdata_sync"
STARTUP_LIMIT = 50
# Spec: "put_namespace(d_id, payload, debounce >=5s)" — window floor.
DEBOUNCE_MIN_S = 5.0

# v1 namespaces (spec): short name -> d-tag "gnostr_<name>_v1".
# "shield" = NIPW1207-P1 (nipw-shield-sync-v1): trust-shield settings sync,
# payload built by gnostr/shield_sync.py.
NAMESPACES_V1 = ("layout", "reads", "draftptr", "shield")

# NIP-01 #d-tag alphabet (relays reject anything else); fail early instead.
_D_TAG_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _hex32(value):
    """Coerce to 64-char lowercase hex or raise. Accepts bytes too."""
    if isinstance(value, bytes):
        value = value.hex()
    if not isinstance(value, str):
        raise ValueError("expected 32-byte hex")
    value = value.strip().lower()
    if not _HEX64_RE.match(value):
        raise ValueError("expected 32-byte hex")
    return value


def canonical_json(payload):
    """The deterministic serialization layer (spec cross-device vector):
    sort_keys + tight separators, UTF-8 preserved. NIP-44's nonce is random
    (ciphertext is NOT deterministic by design) — the byte-exact layer here
    is THIS canonicalized plaintext.
    """
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def normalize_d_id(name):
    """Accept a short namespace ('layout') or a full d-tag ('gnostr_layout_v1')
    and return the canonical full d-tag. Rejects anything outside the NIP-01
    #d alphabet.
    """
    if not isinstance(name, str) or not name:
        raise ValueError("d tag must be a non-empty string")
    full = (
        name
        if name.startswith("gnostr_") and name.endswith("_v1")
        else f"gnostr_{name}_v1"
    )
    if not _D_TAG_RE.match(full):
        raise ValueError(f"invalid d tag: {name!r}")
    return full


def d_tag_for(namespace):
    """The spec d-tag of a v1 namespace name."""
    return normalize_d_id(namespace)


def tag_value(tags, key):
    """First non-empty value of a tag list, or None."""
    for tag in tags or []:
        if isinstance(tag, (list, tuple)) and len(tag) >= 2 and tag[0] == key:
            value = tag[1]
            if isinstance(value, str) and value:
                return value
    return None


class AppDataStore:
    """Store + publish + merge for private cross-device app data.

    The keypair is injected (never read from disk here — same contract as
    DMService). Requires the LOCAL private key: NIP-44 self-encryption needs
    ECDH(self_priv, self_pub); a remote NIP-46-only signer cannot v1-sync
    app data (caller skips the feature when my_privkey is None).

    `client` is duck-typed (NostrClient satisfies it):
      * subscribe(sub_id, filters, snapshot)     — snapshot REQ fan-out
      * publish(event)                           — write-role fan-out fallback
      * publish_to_relays(event, urls)           — targeted publish (optional)
      * relay_entries                            — optional role entries model
    """

    def __init__(
        self,
        client,
        our_pubkey,
        our_privkey,
        db=None,
        debounce_s=None,
        clock=None,
        timer_factory=None,
    ):
        self.pubkey = _hex32(our_pubkey)
        priv = _hex32(our_privkey)
        # A mismatched pair encrypts under a conversation key no other device
        # can rebuild: fail here rather than ship a silent sync failure.
        derived = nostr_utils.get_public_key(priv)
        if isinstance(derived, str) and derived.lower() != self.pubkey:
            raise ValueError(
                "pubkey does not match privkey — app data would be unreadable"
            )
        self._priv = priv
        # Self->self conversation key (NIP-44 ECDH, x(s^2*G)).
        self._conv = nip44.get_conversation_key(
            bytes.fromhex(priv), bytes.fromhex(self.pubkey)
        )
        self._client = client
        self._db = db
        self._clock = clock or time.time
        deb = DEBOUNCE_MIN_S if debounce_s is None else float(debounce_s)
        # debounce_s == 0 is the documented offline/test seam (publish at
        # once); any other positive value below the spec floor clamps UP to 5s.
        self._debounce = 0.0 if deb <= 0.0 else max(DEBOUNCE_MIN_S, deb)
        self._timer_factory = timer_factory or self._default_timer
        self._merged = {}  # d-tag -> winning validated event (LWW map)
        self._pending = {}  # d-tag -> scheduled (debounced) publish
        self._timers = {}  # d-tag -> live timer handle
        self.published = []  # observability: every locally published event

    # --- crypto ---------------------------------------------------------------

    def encrypt_payload(self, payload):
        """dict -> canonical JSON -> base64 NIP-44 v2 payload (0x02|nonce|ct|mac)."""
        return nip44.encrypt(canonical_json(payload), self._conv)

    def decrypt_content(self, content):
        """base64 NIP-44 payload -> dict, or None when undecodable/not-object."""
        if not isinstance(content, str):
            return None
        try:
            plaintext = nip44.decrypt(content, self._conv)
        except ValueError:  # NIP44Error subclasses ValueError
            return None
        try:
            obj = json.loads(plaintext)
        except (ValueError, TypeError):
            return None
        return obj if isinstance(obj, dict) else None

    # --- read path --------------------------------------------------------------

    def get_namespace(self, d_id):
        """The current payload dict for a namespace, or None when unset.

        Reads the in-memory LWW winner; on a cold map re-hydrates from the
        encrypted events table (get_event_by_a) when a Database is wired.
        """
        d = normalize_d_id(d_id)
        event = self._merged.get(d) or self._hydrate_one(d)
        if event is None:
            return None
        return self.decrypt_content(event.get("content"))

    def merged_events(self):
        """The current winning event per d-tag (what the next publish must
        not regress)."""
        return [event for _, event in sorted(self._merged.items())]

    def pending_namespaces(self):
        return sorted(self._pending)

    # --- write path ---------------------------------------------------------------

    def put_namespace(self, d_id, payload, debounce_s=None):
        """Store `payload` locally and schedule the debounced 30078 publish.

        Returns the id of the event scheduled for publication (published at
        once when the effective debounce is 0). A later put for the SAME
        namespace inside the window COALESCES: it cancels the pending event
        and returns the newer id, so only the final state reaches relays.

        debounce_s clamps UP to the 5 s spec floor; 0 is the documented
        synchronous seam (tests, retention probe, shutdown flush).
        """
        d = normalize_d_id(d_id)
        if not isinstance(payload, dict):
            raise ValueError("app data payload must be a dict")
        try:
            canonical_json(payload)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"payload is not JSON-serializable: {exc}") from exc
        window = self._debounce if debounce_s is None else float(debounce_s)
        if window > 0.0:
            window = max(DEBOUNCE_MIN_S, window)
        event = self._build_signed(d, payload)
        # The local write is immediate and authoritative for get_namespace:
        # it BYPASSES the relay-merge race (force=True), because two puts in
        # the same created_at second would otherwise let the tiebreak drop
        # the user's newest state on the very device that wrote it.
        self._accept(event, persist=True, force=True)
        self._schedule_publish(d, event, window)
        return event["id"]

    def publish_now(self, d_id):
        """Flush one namespace immediately (shutdown / probe path)."""
        d = normalize_d_id(d_id)
        event = self._pending.pop(d, None) or self._merged.get(d)
        self._cancel_timer(d)
        if event is None:
            return None
        return self._dispatch(event)

    def flush_pending(self):
        """Publish every pending namespace; returns all published events."""
        for d in list(self._pending):
            self.publish_now(d)
        return self.published

    def _build_signed(self, d_id, payload, created_at=None):
        content = self.encrypt_payload(payload)
        event = nostr_utils.build_event(
            self.pubkey, APPDATA_KIND, content, [["d", d_id]], created_at
        )
        signed = nostr_utils.sign_event(event, self._priv)
        if signed is None:
            raise RuntimeError("appdata: event signing failed")
        return signed

    def _schedule_publish(self, d_id, event, window):
        self._cancel_timer(d_id)
        if window <= 0.0:
            # Synchronous seam (tests / probe / shutdown flush): nothing left pending.
            self._dispatch(event)
            return
        self._pending[d_id] = event
        self._timers[d_id] = self._timer_factory(window, lambda: self.publish_now(d_id))

    def _cancel_timer(self, d_id):
        timer = self._timers.pop(d_id, None)
        if timer is None:
            return
        try:
            timer.cancel()
        except AttributeError:
            pass

    def _default_timer(self, delay, callback):
        timer = threading.Timer(delay, callback)
        timer.daemon = True
        timer.start()
        return timer

    def _dispatch(self, event):
        """Publish one signed app-data event to the appdata target relay set."""
        targets = self.publish_targets()
        d_id = tag_value(event.get("tags"), "d")
        if targets and hasattr(self._client, "publish_to_relays"):
            sent = self._client.publish_to_relays(event, set(targets)) or set()
            self.published.append(event)
            self._log(
                f"appdata {event['id'][:8]} d={d_id} sent to "
                f"{len(sent)}/{len(targets)} sync relay(s)"
            )
        else:
            self._client.publish(event)
            self.published.append(event)
            self._log(f"appdata {event['id'][:8]} d={d_id} published to write relays")
        return event

    def publish_targets(self):
        """Sync-role relays (spec relay-roles-v2 §2.4: kind 30078 publishes to
        the sync set when any relay carries the `sync` role) when present; else
        None, meaning "use the client's write fan-out" — whose own routing for
        the sync family is sync-if-any-else-write, so the no-sync case lands on
        the write set (unchanged v1 behavior)."""
        entries = getattr(self._client, "relay_entries", None)
        if entries:
            sync = relay_entries.urls_for_role(entries, "sync")
            if sync:
                return sync
        return None

    # --- ingest + merge -------------------------------------------------------------

    def ingest(self, event):
        """Validate one relay event and merge it. Returns (accepted, reason).

        Rejects: non-events, foreign authors (our sub is authors=[self]), any
        kind != 30078, events missing the d tag (NIP-78), events whose id does
        not recompute or whose BIP-340 sig does not verify ("unsigned"), and
        payloads that do not decrypt to an object.
        """
        if not isinstance(event, dict):
            return False, "not-an-event"
        if not all(
            field in event
            for field in ("id", "pubkey", "created_at", "kind", "tags", "content")
        ):
            return False, "not-an-event"
        if event.get("kind") != APPDATA_KIND:
            return False, "kind"
        if event.get("pubkey") != self.pubkey:
            return False, "author"
        d_id = tag_value(event.get("tags"), "d")
        if not d_id:
            return False, "missing-d"
        if not verify_event_sig(event):
            return False, "unsigned"
        if self.decrypt_content(event.get("content")) is None:
            return False, "undecryptable"
        current = self._merged.get(d_id)
        if current is not None and not self._wins(event, current):
            return False, "older"
        self._accept(event, persist=True)
        return True, "merged"

    def _accept(self, event, persist, force=False):
        d_id = tag_value(event.get("tags"), "d")
        if d_id is None:
            return False
        if not force and not self._wins(event, self._merged.get(d_id)):
            return False
        self._merged[d_id] = event
        if persist and self._db is not None:
            try:
                self._db.save_event(event)
            except Exception as exc:  # persistence must never break sync
                self._log(f"appdata save failed: {exc}")
        return True

    @staticmethod
    def _wins(new, current):
        """LWW on created_at; equal timestamps break by the lexicographically
        SMALLER id (deterministic on every device — no clock tie-break)."""
        if current is None:
            return True
        new_ts, cur_ts = new.get("created_at"), current.get("created_at")
        if new_ts != cur_ts:
            return new_ts > cur_ts
        return new.get("id") < current.get("id")

    # --- startup sync -----------------------------------------------------------

    def startup_filter(self):
        """The single snapshot REQ filter (spec): own 30078 events, last 50."""
        return {
            "kinds": [APPDATA_KIND],
            "authors": [self.pubkey],
            "limit": STARTUP_LIMIT,
        }

    def start(self):
        """Open the startup subscription; returns the sub_id, or None when no
        client is wired."""
        if self._client is None:
            return None
        filters = [self.startup_filter()]
        try:
            self._client.subscribe(SUB_ID, filters, snapshot=True)
        except TypeError:
            self._client.subscribe(SUB_ID, filters)
        return SUB_ID

    def hydrate_from_db(self):
        """Re-hydrate the merged map from persisted ciphertext rows (restart
        path, before relays answer). Returns the number of namespaces loaded."""
        loaded = 0
        for namespace in NAMESPACES_V1:
            d_id = d_tag_for(namespace)
            if d_id in self._merged:
                continue
            if self._hydrate_one(d_id) is not None:
                loaded += 1
        return loaded

    def _hydrate_one(self, d_id):
        if self._db is None:
            return None
        try:
            event = self._db.get_event_by_a(APPDATA_KIND, self.pubkey, d_id)
        except Exception as exc:
            self._log(f"appdata hydrate failed: {exc}")
            return None
        if not isinstance(event, dict) or not verify_event_sig(event):
            return None
        if self.decrypt_content(event.get("content")) is None:
            return None
        self._merged[d_id] = event
        return event

    # --- misc ---------------------------------------------------------------

    def _log(self, line):
        logger = getattr(self._client, "relay_log_append", None)
        if callable(logger):
            try:
                logger(line)
                return
            except Exception:
                pass
        print(f"[appdata] {line}")

    def close(self):
        for d_id in list(self._timers):
            self._cancel_timer(d_id)
        self._pending.clear()
