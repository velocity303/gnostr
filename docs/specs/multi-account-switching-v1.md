# Spec: Multi-Account Switching v1 (multi-account-switching-v1)

Status: APPROVED — James 2026-12-28. Builds on nipw-accounts-v1 §2 (account-scoped
stores, LANDED) and the phasing in `docs/specs/drafts/lol-community-and-accounts-v1.md` §3
(Phases B + C). One active account at a time (no concurrent sessions).

## Requirements (James, verbatim intent)

- **R1** Full separation of user settings vs global settings.
- **R2** Relay sync: save + publish the user's relay set to the sync relays on
  logout / account switch (cheap operation — kind-10002 publish, already debounced).
- **R3** On login / switch TO a user: pull that user's relays (kind-10002) and
  REPLACE the account's relay set — except relays tagged **global**.
- **R4** Global relays: a per-relay toggle; global relays are device state, shared
  by every account, and are NEVER disabled on logout or switch.
- **R5** All other relay settings follow the user profile (already true:
  `accounts:<pk>` bucket — do not regress).
- **R6** Feed and follows fully cleared and loaded from the new user on switch —
  the account must feel fully theirs; zero cross-account leakage in the UI.

## A. Keyring multi-slot (`key_manager.py`)

- New schema `tech.livingonlinux.gnostr.AccountKey`, attributes
  `{"application": "gnostr-account", "pubkey": <hex>}`. One item per account.
- `KeyManager.save_key_for(pubkey, nsec)`, `load_key_for(pubkey)`,
  `delete_key_for(pubkey)` — sync variants + `load_key_for_async(pubkey, cb)`
  (house worker-thread pattern; NEVER a sync Secret call on the main thread).
- Legacy migration: on startup, if the old single entry (`Schema`,
  `application=gnostr`) exists and the registry is empty → derive its pubkey,
  store under the new schema, add registry row, delete the old entry.
- The old `save_key/load_key/delete_key` statics stay for the migration window
  and are removed once migration is verified on device (follow-up card).
- Bunker session + NWC schemas are untouched (separate credentials).

## B. Account registry (device state in `config.json`)

- Top-level `accounts_registry`: `{<pubkey>: {"added_at": ts, "last_used": ts}}`.
  NO secrets, NO profile data — display name/picture are read from the profiles
  table (already persisted per pubkey).
- Top-level `current_account`: last signed-in pubkey (startup target).
- `NostrClient.list_accounts()` → registry rows joined with DB profile metadata,
  sorted by `last_used` desc.
- `save_config()` must persist registry + current_account regardless of which
  account is bound (they are device state, unlike `accounts:<pk>` buckets).

## C. Global relays (`relay_entries.py` + `client.py`)

- New LOCAL entry flag `"global": true` (like `search`/`sync`: never a wire
  marker). `relay10002_tags()` MUST skip global entries; `replace_from_profile`
  MUST never remove them.
- Storage: top-level `global_relay_entries` in config.json (device state,
  shared across accounts). `client.global_relay_entries` live list; entry API
  gains `set_relay_global(url, flag)` which MOVES the entry between the account
  bucket and the global list (roles/enabled preserved).
- Effective connection set = enabled account entries ∪ enabled global entries
  (dedupe by url; global wins). `relay_urls` property merges both lists.
- Settings relay card: per-relay "Global — every account, never off" switch.
- Logout/switch never disables global entries (they are not in the account
  bucket at all — structural guarantee, not a code path).

## D. Relay sync on switch (`client.py`)

- **Push (R2):** `flush_relay_list_publish()` — force the debounced kind-10002
  publish immediately when dirty. Called by the switch/logout flow BEFORE
  `set_keys(None, None)` (after unbind there is no key to sign with). The sync
  family already fans out to `sync`-role relays (relay-roles-v2 §2.4); no new
  wire format.
- **Pull (R3):** on login/switch to pubkey X, after the first relay CONNECTED,
  REQ own kind-10002 (reuse `fetch_user_relays(replace=True)`). The replace
  path in `_merge_relays` sets the account bucket to the fetched list,
  PRESERVING: (a) global entries (separate list — automatic), (b) local entries
  carrying the `sync` role (sync targets are local intent with no wire marker;
  dropping them would orphan the backup set).
- A failed/empty fetch is a no-op (never wipe a working config — same rule as
  `replace_from_profile`).

## E. Switch orchestration (`main.py` + `ui/sidebar.py`)

- `MainWindow.rebind_account(pubkey, nsec)`:
  1. teardown current UI: `nav.pop_to_root`, clear `event_widgets`/`posts_box`,
     reset feed model, clear DM badge + sidebar identity, stop DM poll
     (happens via `set_keys(None, None)`),
  2. `client.set_keys(pub, priv)` → existing bind chain (`db.bind_account`,
     groups gateway, `_apply_account_config`),
  3. `switch_feed("following")` (fresh DB read for the new owner),
  4. `client.ensure_dm()`, appdata sync, `connect_all` — same tail as
     `perform_login` (factor the shared tail out; `perform_login` becomes a
     thin wrapper so the startup path is unchanged).
- Sidebar account row (footer): avatar + display name + npub-prefix; click →
  popover: saved accounts (avatar, name), "Add account", "Log out".
- Add account (logged-in): existing `LoginDialog` / `CreateAccountWindow` flow;
  on success save key via `save_key_for`, add registry row, `rebind_account`.
- Startup: `current_account` → `load_key_for_async` → `perform_login`;
  legacy single-key migration runs first when the registry is empty.
- Logout semantics change: "Log out" KEEPS the keyring key + registry row
  (quick re-entry, no nsec retype). New destructive "Remove account" response =
  old purge path (`purge_account` + `delete_key_for` + registry row removal).

## F. No-leak contract (R6)

- Account-owned stores are already pubkey-scoped (nipw-accounts-v1 §2):
  following, DMs, groups, outbox, client_state kv, config bucket. The switch
  teardown (E.1) is the UI half of the same contract.
- Shared public caches (events/profiles/zaps) intentionally persist — public
  data, not account state.
- Login screen (unbound) must show zero account data: `bind_account("")`
  already enforces the read side; teardown enforces the render side.

## Tests (tier-1, conftest-mocked gi; ast-bound fakes where client.py methods
aren't importable — same pattern as `tests/test_follow_sync.py`)

- `test_multi_account_keyring.py`: per-pubkey save/load/delete (mocked Secret),
  legacy migration moves + clears the old entry.
- `test_account_registry.py`: registry persistence across save_config with no
  bound account; `list_accounts` ordering/join; `current_account`.
- `test_global_relays.py`: `global` flag excluded from 10002 tags;
  `replace_from_profile` preserves global + sync entries; `relay_urls` merge +
  dedupe; `set_relay_global` moves the entry.
- `test_account_switch.py`: rebind teardown clears feed state; flush publish
  fires before unbind; pull-replace preserves globals/sync; logout keeps key.
- Extend `test_account_scoping.py`: A→B→A round-trip keeps both buckets intact.

## Out of scope (v1)

- Concurrent sessions; per-account GSettings (draft §3 Phase D); NIP-46 bunker
  multi-session; per-device relay privacy modes.
