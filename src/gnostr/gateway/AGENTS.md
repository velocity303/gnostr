# DOX — src/gnostr/gateway/

## Purpose
Nostr relay connection gateway — manages WebSocket connections to relays, handles reconnection, and provides a clean interface for the client layer.

## Ownership
- `gateway.py` — Gateway class: relay WebSocket connection, message parsing, reconnection logic
- `dm_gateway.py` — AbstractDMGateway + SQLiteDMGateway: kind-4 DM rumor persistence (dm_conversations rollup keyed by PEER — outbound self-copies land under the recipient's p-tag conversation, inbound under sender; unread_count only for inbound), `get_conversations` (with last-message `preview`), `get_thread`, `mark_read`, `update_content` (plaintext write-back after off-thread decryption), `total_unread` (sidebar badge SUM query), `clear_all` (full wipe) and `bind_account` (persists bound_pubkey in dm_meta; wipes messages+conversations when a DIFFERENT account binds — user B must never see user A's decrypted DMs; same-account restart keeps history). Thread-safe via a lock; UI reads it directly, writes ride client signals.

## Local Contracts
- Gateway is instantiated by NostrClient, not by UI code
- **Account scoping (spec nipw-accounts-v1 §2):** `SQLiteGroupsGateway.bind_account(pubkey)` scopes `group_membership` rows (PK `pubkey, relay, group_id`) — two accounts on one install join the same group independently; `set_membership`/`get_membership` only see the bound account's row. Legacy `""` rows backfill to the first bind; `purge_account(pk)` deletes one account's rows. NostrClient binds the gateway at creation and on every `set_keys`.
- All relay communication flows through Gateway — no direct WebSocket access from other modules
- Reconnection is automatic on disconnect with timeout backoff
- Gateway parses incoming Nostr events and dispatches to registered callbacks

## Work Guidance
- Relay connections live in client.py NostrRelay (websocket-client, NOT the websockets library) — this package is the persistence/gateway layer and holds no sockets itself
- Event parsing follows NIP-01 protocol: JSON array with [type, ...] structure
- On connection loss, Gateway waits 3 seconds before reconnecting
- Gateway tracks connection state and exposes it via status callbacks
- Do not add UI-relevant logic here — this is a transport layer only

## Verification
- `pytest tests/test_gateway.py` — gateway connection and event parsing tests pass
- Mock WebSocket connections in tests — never connect to real relays
