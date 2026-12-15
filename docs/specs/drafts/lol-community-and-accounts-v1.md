# Spec draft: LoL Community + account data hygiene (nipw-accounts-v1)

Status: DRAFT for review — 2026-12-14
Author: velocibot
Scope: (1) Living on Linux NIP-29 community creation & NIP identifier rollout,
(2) P1 logout data-leak fix, (3) multi-account support assessment + phasing.

---

## 1. Living on Linux community (NIP-29)

### Identity anchors
- Brand key (owner): npub of `9b7ae72f317720e734ab402c14433ba53792e016467861a73521fde467575316`
  (the LivingOnLinux brand key already used by `tools/publish_nostr.py`).
  The community is owned by the brand, not a personal key.
- First member: James' personal npub
  `npub1cyccxrjtg78d4pplv855phralwy0nwvhh3ptcm6tu8ueut2erevqqe8wdu` (role: admin).
- Group `d` ID: `livingonlinux` (opaque id; display name lives in the 39000
  content JSON, never in `d` — field-verified, see gnostr-nip29-groups skill).
- `h` identifier: `livingonlinux` → advertised as `#livingonlinux`.
- Group type: **public + closed** — anyone can read the timeline; joining is a
  kind-9021 request that an admin approves (kind-9000). Matches gnostr's
  existing member/pending state machine (`group_membership.state`).

### Relay
- Run **khatru** (NIP-29-capable Go relay) on StartOS (.176), exposed as
  `wss://groups.livingonlinux.tech` via the existing Cloudflare tunnel.
  Self-hosting gives: admin control (group creation, role grants), NIP-11
  metadata we own, and the community relay we can advertise in member
  kind-10002 outboxes (NIP-65).
- Fallback if we don't want to operate it yet: request a group on
  `groups.hzrd149.com` (no admin control; not recommended for a brand).
- khatru serves group metadata (39000/39001) and enforces membership for
  writes — same model gnostr's posting gate already assumes.

### NIP identifiers deployed through the community
1. **NIP-29**: group definition (39000) + roles (39001) + `h` tag; group
   publishes its own timeline (kind 1 with `a`/`e` tags per gnostr posting
   spec §3).
2. **NIP-11**: relay metadata document at groups.livingonlinux.tech
   (name, description, icon, contact, software khatru).
3. **NIP-05**: livingonlinux.tech already runs a NIP-05 endpoint — extend it
   with a membership-gated route: a pubkey present in the group's 39002 gets
   `<handle>@livingonlinux.tech`. This makes the community the authority that
   issues identifiers (the "deploy NIP identifiers" ask).
4. **NIP-65**: once members exist, publish the group relay as a write-relay in
   member relay sets (gnostr already does kind-10002 via Settings).
5. **NIP-75 goals**: existing Fund Article Goal work (kind 9041) can be bound
   to community posts later — out of scope for v1.

### Rollout steps
1. Deploy khatru quadlet on .176 + tunnel route + NIP-11 doc.
2. Create group: brand key signs 39000 (`d=livingonlinux`, public+closed
   tags, name/about/picture/website) and 39001 roles.
3. Grant James' npub admin (brand key signs updated 39001).
4. Verify in gnostr Communities page: discover by relay+`h`, join-request
   round-trip (9021 → 9000), post, timeline echo.
5. Optional follow-up: gnostr ships a "Living on Linux" suggested-community
   card in onboarding/FYP for new accounts (ties the community to growth).

---

## 2. P1 — logout data leak (confirmed vectors)

`gnostr.db` and `config.json` are device-global; logout
(`main.on_logout_clicked`) only deletes the keyring key + resets the wizard
sentinel. Confirmed cross-account leaks:

| Data | Store | Why it leaks |
|---|---|---|
| Relays + settings page | `config.json` top-level `relay_entries`/`settings_page` | single global file |
| Find Your People shard state | `client_state.list_shard_d_tags` (global kv) | kv has no account scope |
| Communities | `group_membership(relay, group_id)` | PK has no pubkey column |
| Device outbox | `outbox` table | queued posts from account A could publish under account B |
| DMs | `dm_conversations`/`dm_messages` | `bind_account`/`dm_meta` scopes reads, but rows persist for the next account |

Already scoped (no fix needed): `following.owner_pubkey`, `paid_invoices`,
`zap_ledger` (keyed by event/recipient), `trust_ranks` (provider-scoped).

### Fix design — scope, don't wipe
Scoping is the correct fix because it doubles as the multi-account foundation
(§3); "delete account data" then becomes an explicit, separate action.

1. **config.json** → nest under `{"accounts": {<pubkey>: {...}}, "device": {...}}`.
   Migration: existing top-level keys move to `"legacy"` bucket applied to the
   first account that logs in on this install.
2. **client_state** → prefix account-scoped keys with `acct:<pubkey>:`.
   Audit every `_kv_get/_kv_set` call site once and classify device vs account.
3. **group_membership** → add `pubkey` column (ALTER TABLE + backfill to the
   currently-signed-in account on first login after migration); PK becomes
   `(pubkey, relay, group_id)`.
4. **outbox** → add `pubkey` column; flush only the active account's rows.
5. **DMs** → keep `bind_account`; on logout call `bind_account("")` so an
   unauthenticated UI can never read the previous account's conversations.
6. **Logout flow** → clear in-memory client state (relay_entries, following
   cache, live subscriptions) before showing the login screen.
7. **New**: logout confirm dialog gains a destructive "Delete this account's
   data" option (wipes the account's config section, kv prefix, group rows,
   outbox rows, DM rows, keyring entry). Plain logout keeps data scoped.

Tests (tier-1, conftest-mocked gi):
- A sets relays/joins group/FYP → logout → create B → all four surfaces empty.
- A → logout → B → logout → back to A → A's data intact (switch semantics).
- Outbox flush publishes only active-account rows.

---

## 3. Multi-account support — assessment

**Verdict: worth doing, moderate complexity, and §2 is 70% of the work.**
The DB already has the right precedent (`bind_account`, `following.owner_pubkey`);
what's missing is keyring slots + switch plumbing + UI.

Phase A (this spec §2): per-account stores + logout hygiene. ~1 PR.
Phase B: keyring multi-slot — `KeyManager` attributes become
`{"application": "gnostr", "pubkey": <hex>}`; device config keeps the account
list (pubkeys + display names, no secrets). Login screen lists saved accounts.
Phase C: account switcher — sidebar footer menu: account list + Add account.
Switch = keyring fetch → `client.set_keys` → rebind gateways (generalize the
`bind_account` pattern into one `rebind_account(pubkey)` that re-scopes DM,
groups, relays, subscriptions). No re-typing nsec, no re-sync from scratch.
Phase D (optional): per-account zap budget / shield settings in GSettings
(schemas keyed by pubkey suffix).

Risks: keyring prompts on every switch (mitigate: one prompt per switch,
already the Bunker pattern); concurrent sessions NOT supported (one active
account — matches every other Nostr client).

## Sequencing
1. §2 as PR-1 (P1, security-relevant).
2. Community rollout (§1) independent — ops work on .176, no client changes
   except the optional discovery card.
3. §3 Phases B/C as PR-2/PR-3 after §2 lands.
