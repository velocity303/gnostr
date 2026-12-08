# Legible failures v1 — plain-language error cards + device queue

Brainstorm: ~/Briefcase/nostr-watch/brainstorms/2026-12-03-universal-appeal.md
avenue 3.7 (Legible failures), with §0 error doctrine applied. Baseline: gnostr
main @ f74e547 (2026-11-28). Builds on the already-merged DM-3 resilient
publish (retry across candidate relays) and nipw1126-p1 relay sentinel; does
NOT overlap feat/dm3-relay-retry-publish PR #43 (open — relay-failure UI
state; this spec adds the user-facing copy, the persistent device queue, and
the subscribe side).

## §0 Error doctrine (invariants for every failure path)

1. Never quote the relay. The visible copy says what the user can DO, not
   what the server said. The raw protocol line lives behind the card's
   Details expander (and in Settings → Relays) — available, never front and
   center.
2. Only promise what the app actually does. A plain "Failed to post" that is
   silently true beats a reassuring "Trying again…" that isn't.
3. One sentence. A user-visible failure string is a single sentence under
   ~90 characters (tests/test_legible_failures.py enforces via
   failure_copy.is_plain_sentence — it also bans the jargon vocabulary:
   relay/EOSE/CLOSED/OK/CLEANUP/event kind numbers).
4. No jargon in the visible layer. NIP-01 reject codes (rate-limited,
   blocked, payment required, pow, replace, mute_list, duplicate) map to a
   plain bucket; buckets drive copy choice and auto-retry policy only.
5. Power users keep their evidence. Every raw frame that was previously
   visible (relay log tail, reject reason) remains reachable via Details /
   Settings → Relays. Zero information removed; only prominence changes.

## §1 Failure taxonomy (three shapes, one card widget)

- publish failure — an event was composed locally, sent, and no relay
  accepted it (OK accepted=false on all candidates, or no ack within 30 s).
- subscribe failure — a live subscription was CLOSED while the user was
  trying to load content (posts may be missing).
- signer failure — the event could not be signed (no key/signer connected);
  nothing was sent, so no queue row and no Retry semantics.

## §2 Card copy (exact strings; engine: src/gnostr/failure_copy.py)

Publish (generic, message bucket not policy-mapped):
  headline: "Couldn't reach your sync servers"
  body:     "{label} didn't go through."   (Post → "Your post didn't go through.")
  queue:    "Saved to your device" (queued) / "" (nothing queued)
Subscribe:
  headline: "Couldn't reach your sync servers"
  body:     "Some posts may not have loaded."
Signer:
  headline: "Couldn't sign your post"
  body:     "No key or signer is connected on this device."
Duplicate reject (already on a relay):
  headline: "Already posted"

Buttons on every card: `Retry now` (hidden when nothing retriable),
`Later` (dismiss; queued items stay saved), `Details` (expander; raw frames,
capped, newest last — this is where the OK/CLOSED line lives).

Publish state rows (sidebar/card):
  0 sent            → "Saved to your device"
  1 of 1 accepted   → "Posted to your sync server"
  n of m accepted   → "Posted to n of m servers"
  sent, none acked  → "Sent to n of m servers — none accepted it yet"
Device queue count row: 0 → hidden, 1 → "1 post waiting on this device",
N → "N posts waiting on this device".

Card widget: src/gnostr/ui/failure_card.py (FailureCard, Adw.Bin "card"),
docked in _root_box above main_stack so it renders on every page. Copy comes
only from failure_copy.py; the card never parses relay text as markup
(house contract: set_text only for relay-derived strings).

## §3 Device queue (publish failure persistence)

- Table `outbox` (Database): event_id PK, full signed event JSON, label,
  last_error (raw, Details-only), attempts, queued_at.
- On any publish failure settle (_fail_publish all-candidates-rejected, or
  the 30 s sweep timeout) the signed event is saved to `outbox`.
  `duplicate` rejects are NOT queued — the post already exists; any stale
  row is dropped and "Already posted" shows.
- On any OK accepted=true the row is deleted (a retry succeeding clears the
  queue, §0 rule 2 honesty).
- Auto-flush: piggybacks the 15 s publish sweep. Re-fires only rows whose
  last reject bucket was unreachable-ish (timeout/generic/unknown) while
  attempts < AUTO_RETRY_MAX_ATTEMPTS. Policy rejects (rate_limited, blocked,
  payment, pow, replace, mute_list) are NEVER spontaneously re-fired —
  doctrine rule 4 and issue #26 (no reconnect/republish spirals).
- `Retry now` is user-initiated: attempts reset, every queued row (all
  buckets except duplicate) gets one fresh round across the candidate chain.
- Card state row reflects queue: "Saved to your device" /
  "N posts waiting on this device" via device-queue-updated(int).

## §4 Subscribe-failed signal

- NostrRelay.handle_sub_closed (CLOSED path: policy close, NIP-42 auth
  rejection, relay error/close) additionally calls the injected
  `on_sub_closed(url, sub_id, reason, filters)` (default no-op; behavior of
  the existing reconnect replay is untouched).
- NostrClient dedupes per (sub_id, url) per session, remembers the filters,
  and emits `subscribe-failed(str, str, str)` → MainWindow renders the
  subscribe card. The raw CLOSED line stays in the relay log (Settings →
  Relays) and in the card's Details.
- `Retry now` on a subscribe card re-REQs the remembered filters
  (`retry_failed_subscriptions`); a later failure for the same sub notifies
  again after a manual retry.

## §5 Wiring summary (no behavior change for accepted paths)

- `publish-result` signal arity UNCHANGED (every existing consumer —
  main.on_publish_result, dm_thread_view, groups_page, appdata_sync — keeps
  working; AST-bound house fakes don't break).
- New signals: `device-queue-updated(int)`, `subscribe-failed(str,str,str)`.
- Accepted publishes keep the existing "{label} ✓" toast (power-user path
  unchanged). Publish failures replace the raw-text toast with the card;
  the raw text survives in Details + Settings → Relays.
- Composer still toasts "Post Published" on send (unchanged); the sync
  False branch (sign failure) now shows the signer card instead of the
  raw "Failed to Publish Post" toast.
- DM `dm_unreachable` keeps its existing plain toast (recipient problem,
  not a relay failure — already one plain sentence).

## §6 Verification

Tier-1 tests (tests/test_legible_failures.py):
- exact copy pins for §1/§2 strings; doctrine guard (is_plain_sentence) over
  every engine constant + generated line; no relay message ever appears in
  generated copy;
- classify_rejection bucket mapping incl. bare NIP-01 numeric codes;
- outbox DB round-trip (real Database, tmp GLib dir), idempotent re-save,
  attempt bumping, delete-on-accept;
- AST harness (house pattern from test_relay_retry_publish.py): _fail_publish
  queues + emits device-queue-updated; duplicate does not queue; accepted
  deletes; auto-flush skips policy buckets and caps attempts; manual retry
  resets attempts and re-publishes; _handle_sub_closed dedupes and remembers
  filters; retry_failed_subscriptions re-REQs;
- source scans: main.py wires both new signals, replaces the raw failure
  toast, keeps the accepted toast; failure_card.py uses set_text only (no
  set_markup) for relay-derived text.
