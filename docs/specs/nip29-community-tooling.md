# gnostr-nip29-community-tooling-v1 — in-app NIP-29 community creation, gating & management

**Card:** t_15e0d605 · **Author:** tux (Linux convergence architect / spec) · **Date:** 2026-12-15
**Reviewer:** hal — every protocol claim re-verified against upstream `nostr-protocol/nips/29.md`
and the live gnostr tree on 2026-12-15 before commit.
**Status:** scoping spec for James' review — **no implementation**. Supersedes nothing; consumes
`docs/specs/drafts/lol-community-and-accounts-v1.md` (§1, the LivingOnLinux rollout) and the
existing v1 communities implementation (spec `nipw-communities-v1`, code `src/gnostr/groups.py`).
**Protocol ground truth:** NIP-29 as it stands upstream at `nostr-protocol/nips/29.md`,
re-read 2026-12-15 (the NIP has moved since the v1 groundwork landed — see §0.2).

---

## 0. Ground truth

### 0.1 What gnostr already ships (v1, `nipw-communities-v1`)

| Piece | File | State |
|---|---|---|
| Pure logic: kind-10009 parse/replace, naddr encode/decode, NIP-11 fetch + `self`-pubkey gate, 39000/39001 parse, membership resolution (latest 9000/9001), join state machine (`idle→resolving→preview→join_sent→member\|pending`), 9021/9022/post builders, `previous`-tag builder | `src/gnostr/groups.py` (767 ln) | done |
| Gateway: tables `groups`, `group_events`, `group_membership`; account-scoped PK migration; relay-hint normalization | `src/gnostr/gateway/groups_gateway.py` (468 ln) | done |
| UI: Communities list + GroupDetailPage with preview gate, join/leave, timeout handling; `private` groups hard-abort (no NIP-42 AUTH yet) | `src/gnostr/ui/groups_page.py` (1120 ln) | done |
| Client routing: group kinds routed to `group-event-received`; traffic only on the group's own relay hint | `src/gnostr/client.py` §4529 | done |
| Timeline kinds accepted in groups: `1, 6, 7, 9, 11, 1111, 9734` (field-audited 2026-11-22) | `groups.py` | done |

**Preview gate (hard rule, keep):** a 39000 whose signer ≠ the relay's NIP-11 `self` pubkey is
never shown. This gate survives every feature below unchanged.

### 0.2 NIP-29 drift since the v1 groundwork (verified 2026-12-15)

The upstream NIP now includes material v1 did not see. This spec is written against the
**current** text:

1. **Roles are relay policy, not protocol.** NIP-29 defines no `owner`/`admin`/`member`
   roles. Roles are arbitrary strings, advertised by the relay in **kind:39003**; what each
   role can do is relay-internal. `kind:39001` lists admins *with* their role labels.
   → The task brief's "roles per NIP-29 (owner/admin/member)" must be restated as:
   *gnostr displays whatever 39003/39001 say; the khatru deployment defines the actual
   role names (expect `admin`/`moderator`-style labels there).*
2. **Moderation event table is now explicit** (kinds 9000–9010):
   `9000 put-user` (p + optional roles), `9001 remove-user`, `9002 edit-metadata`,
   `9005 delete-event`, **`9007 create-group`**, **`9008 delete-group`**,
   **`9009 create-invite`** (arbitrary `code`), **`9010 update-pin-list`**.
   Group creation *as a protocol action* now exists — but only a NIP-29-capable relay
   accepts it (khatru family). gnostr cannot "create a group" on a plain relay.
3. **Invite codes:** `naddr1...?invite=<code>`; the code travels in the `["code", ...]`
   tag of kind:9021. `closed` groups ignore join requests **unless** the request carries a
   valid invite code. This is the protocol's only self-service admission path.
4. **Subgroups** (`parent`/`child` tags on 39000, relay-advertised via NIP-11
   `nip29.subgroups`). Out of scope for v1 of this spec; listed in §7 as known-unsupported.
5. **Pinned events** (kind:39005, maintained by 9010) and **LiveKit AV** (kind:39004,
   `livekit` flag). Pins: v1.1 candidate. AV: out of scope.
6. **Migration/fork semantics:** a group is bound to its enforcing relay; clients SHOULD
   watch admins'/friends' kind:10009 for relay-hint changes. v1 stores one relay per
   membership row; §5 adds the detection hook cheaply.
7. **Flag set:** the current NIP text describes `private` (read gate), `restricted`
   (write gate), `hidden`, `closed`, `livekit`. gnostr's `GROUP_FLAGS` also carries
   `public`/`open` from the older text — keep displaying all verbatim; treat unknown
   flags as informational only, never as gates.

### 0.3 Scope ruling

| Version | Contents |
|---|---|
| **v1 (this spec)** | Create wizard (9007 path + fallback), admin requests queue (9021), approve/deny, member list + add/remove (9000/9001), metadata edit (9002), criteria-engine **advisory layer**, group-feed notifications for admins |
| v1.1 | Pinned events (39005/9010), invite-code issuance UI (9009), subgroup browsing (read-only) |
| v2+ | LiveKit AV, group fork/migration tooling, NIP-42 AUTH → private-group read support |

---

## 1. Group creation in-app

### 1.1 Protocol mapping

| Action | Event | Tags | Signed by |
|---|---|---|---|
| Ask relay to create group | kind **9007** `create-group` | `["h", <group-id>]` (user event; relay then emits state) | creator key |
| Set name/about/picture/banner/flags | kind **9002** `edit-metadata` | `["h", gid]` + `["name",...] ["about",...] ["picture",...] ["banner",...]` + flag tags | creator key (admin) |
| Grant first admins | kind **9000** `put-user` | `["h", gid]`, `["p", <hex>, <role>...]` | creator key |
| Relay echoes state | kinds **39000/39001/39002/39003** | `d` = gid | **relay master key only** |

Ordering contract: 9007 → wait for relay-issued 39000 echo (timeout 15 s, retry 9007 once) →
9002 metadata → 9000 admins. Every step is verified against the **preview gate** (§0.1):
only relay-signed 39000s render.

### 1.2 Relay capability detection (must come first)

A group can only be created where the relay accepts 9007. Detection order:

1. NIP-11 doc: `supported_nips` contains `29` (already fetched by `fetch_nip11`).
2. NIP-11 `nip29` object (subgroups flag) — informational.
3. **Probe:** publish 9007 on a throwaway id? **No.** Instead: attempt creation only on
   relays the user explicitly picks from their write-relay list or a typed URL, and treat
   relay rejection (`OK false`) with the relay's message verbatim in the failure copy
   (house rule: `failure_copy.py`).

Honest fallback when the relay doesn't do 9007: the wizard ends at "ask this relay's
operator" — gnostr composes a copyable request (group id + desired flags + admin pubkey).
**Never** claim creation succeeded without a relay-signed 39000 echo.

### 1.3 Wizard UI flow (`AdwPreferencesPage`-style steps in one `AdwNavigationSplitView` content pane)

1. **Pick relay** — combo of user's write relays + free URL entry (hygiene via
   `trust_shield.normalize_relay_hint`, same single source as v1).
2. **Group id** — `AdwEntryRow`, validated `^[a-z0-9_-]{1,64}$` (gnostr-side floor;
   the NIP itself allows any string — the regex is a UX guard, stated as such).
3. **Type** — two toggles: read access (`public`/`private`) × admission (`open`/`closed`).
   Mapping to flag tags: public = omit `private`; closed = add `closed`.
   `private` selection is **blocked with explanatory copy** until NIP-42 AUTH lands (§7).
4. **Metadata** — name (required), about, picture URL, banner URL (blossom upload is a
   v1.1 candidate; v1 takes URLs only).
5. **Admins** — multi-select from contacts + paste-npub; each becomes a 9000 with role
   labels from the relay's 39003 if already seen, else bare `p` tag.
6. **Review & publish** — shows the exact event JSON that will be sent (house pattern:
   event-inspectable), then sends per §1.1 and live-watches the echoes.

### 1.4 Local bookkeeping

On first relay-signed 39000 echo: `upsert_group(...)` + publish/replace the user's
kind-**10009** entry `["group", gid, relay, name]` (full-replacement semantics, v1 rule).

---

## 2. Membership gating

### 2.1 The protocol flow (no invention possible)

- Requester sends kind **9021** `["h", gid]` (+ optional `["code", invite]`, optional
  content = reason). Already-built: `build_join_event()`.
- The **relay** decides: auto-accept (emits 9000), defer to admins (request sits
  relay-side), or reject (error message; `duplicate:` prefix if already member).
- Admin approves by sending kind **9000** `["h", gid] ["p", <requester-hex>]`.
- **NIP-29 has no deny event.** Denial = the admin simply does not send 9000; the relay
  keeps rejecting later 9021s (or not — relay policy). gnostr's "Deny" button is
  therefore **local-only**: it marks the request dismissed in the local queue and
  optionally sends a relay-specific note if the relay later defines one. UI copy must
  say "Deny hides it from your queue; it does not notify the requester" — do not imply
  a protocol action that doesn't exist.

### 2.2 Automated criteria — what is feasible, and where it runs

**Hard truth:** NIP-29 contains no gating-criteria primitives. Admission authority is the
relay. Anything "automatic" is one of exactly three things:

| Tier | Where it runs | What it can do | Trust level |
|---|---|---|---|
| **A. Relay-side enforcement** | khatru policy (outside gnostr) | Actually enforce "only members may write", invite-code admission, (khatru-specific: payment checks) | authoritative |
| **B. Client-side advisory checks** | gnostr, on data it already has or can fetch best-effort | Enrich the admin queue with trust hints; pre-flight warn the *requester* before they send 9021 | advisory, best-effort, may be stale/missing |
| **C. Manual admin decision** | admin in-app | Approve (9000) or local-deny | authoritative for James' group |

Feasible **tier-B checks** (each is a pure function over existing tables / one REQ):

1. **Requester follows the group admin** — local `following` table hit; else one-shot
   kind-3 REQ for the requester on the user's read relays. Verdict: ✓/✗/unknown.
2. **Valid NIP-05** — requester's kind-0 `nip05` field present + the domain's
   `.well-known/nostr.json` lists the pubkey (one HTTP GET, cached 24 h). Verdict: ✓/✗/unverified.
3. **Zap history with the group** — kind-9735 receipts where `description` hash matches a
   group post, fetched from the group relay (zaps land there per §0.2 audit). Only
   meaningful once the group has zap traffic. Verdict: sat count or unknown.
4. **Account age / profile completeness** — kind-0 `created_at` is unreliable (clients
   set it); use **event span**: earliest event by that pubkey seen on any connected
   relay. Label it "seen since <date>" — never "account age".
5. **Already in your contacts / trust rank** — local `trust_ranks` (provider-scoped, v1 table).

Criteria engine design (advisory layer):

- Local table `group_criteria(relay, group_id, criterion TEXT, weight INTEGER, enabled INTEGER)`
  — criterion ∈ {`follows_admin`, `nip05_valid`, `zapped_group`, `seen_since`, `in_contacts`}.
- The queue renders each pending 9021 with a **hints strip**: one chip per enabled
  criterion, states ✓ / ✗ / `?` (unknown is a first-class state — never render ✗ for
  missing data; that is a truthfulness violation, house rule).
- **No criterion auto-approves.** Auto-approve would require trusting locally-fetched
  data as admission authority; the protocol gives no way for the requester or the relay
  to attest it. If James wants true auto-admission, the only honest path is tier A
  (khatru policy or an invite-code drop). The spec says this plainly.
- Requester-side pre-flight: before sending 9021 to a `closed` group, gnostr checks for a
  pasteable invite code field; without one, copy explains the admin must approve.

### 2.3 Join-state machine deltas

Existing `JOIN_STATES` gains no new states for v1. `pending` already covers
"9021 sent, awaiting relay/admin". The admin side is a **new** view (queue), not a state
change — an admin's own membership is unaffected by others' requests.

---

## 3. Management & moderation

### 3.1 Roles (protocol-honest)

- gnostr reads **39003** (supported roles) and **39001** (admin roster with role labels)
  from the group relay and displays them verbatim. It does not define, validate, or
  hard-code role names.
- "Is the local user an admin?" for UI gating = local user's pubkey appears in the latest
  relay-signed 39001. Everything admin-gated in the UI keys off this, never off local
  assumptions.
- Role changes = kind **9000** with updated role labels (put-user is upsert; re-issuing
  updates roles per NIP-29). Demotion/revocation of admin = relay policy — 9001 removes
  the user entirely; there is no protocol "remove role only" event. Copy must not imply
  fine-grained role editing beyond what 9000/9001 + relay 39003 express.

### 3.2 Member list

- Source of truth: relay-signed **39002** — but NIP-29 warns it may be withheld,
  partial, or member-restricted. UI contract: header shows `member_count` from 39002 when
  present, else "membership private/partial"; never render an empty list as "no members".
- **Add member:** 9000 `["h", gid] ["p", hex]` (admin-signed).
- **Remove member:** 9001 `["h", gid] ["p", hex]`.
- **Leave (self):** 9022 (relay auto-issues the removal) — already built.
- Moderation of the feed: **delete event** = 9005 `["e", <id>]` (admin-signed; relay
  decides execution). gnostr shows the 9005 in the audit log and trusts the relay echo.

### 3.3 Metadata edit

Kind **9002** with the full desired field set (NIP-29: relay updates 39000 from it).
gnostr form = same fields as the wizard §1.3 step 4; on relay-echoed new 39000, refresh
`groups` row + any open detail pages.

### 3.4 Audit log

Every moderation event gnostr sends or sees for a group lands in `group_events` (existing
table, kind column already discriminates). Admin view: "Group activity" tab = filtered
`group_events` where kind ∈ 9000–9010 ∪ {39000, 39001, 39002}, newest first. This gives
the "can the group state be reconstructed from the canonical sequence" property a UI.

---

## 4. Feed integration

### 4.1 Group feed view

Already shipped (GroupDetailPage timeline sub on the group relay only, kinds per §0.1).
Deltas for this spec:

- **Pinned strip** (v1.1): 39005 events pinned at top when the relay serves them.
- **Requester context on posts:** none in v1 — NIP-29 carries no author-role tag on
  kind-1; showing "admin" badges next to posts would require joining author ↔ 39001
  locally. Cheap and honest: do it (39001 is already cached in `groups.admins`), render
  a small role chip only when the pubkey is in the cached roster.

### 4.2 Admin notifications for new requests

- While a GroupDetailPage (or the Communities list, when the local user is in any
  group's 39001) is open on the group relay, gnostr keeps the existing sub and **extends
  the kind filter to include 9021** (v1 subs request metadata + membership kinds; adding
  9021 to the group-relay sub is a one-line filter change — relay-side delivery of 9021
  to admins is the relay's job; khatru delivers to subscribed admins).
- New 9021 arrival → badge on the Communities sidebar row + `AdwToast` "New join request
  in <group>" (actionable → queue). No push infrastructure exists; this is in-app only,
  and the spec says so.
- Requests that arrive while the app is closed are picked up on next connect by the
  group-relay RESUB with `since` = last-seen 9021 timestamp (stored per group in
  `client_state`).

### 4.3 Requests queue UI (admin)

`AdwNavigationSplitView` content pane, one row per pending 9021:
avatar + npub short + relative time + reason (content) + hints strip (§2.2) +
[Approve] [Deny(local)] buttons. Approve = 9000 send → watch for relay echo (39001/39002
refresh or 9000 OK) → row leaves queue. Deny = local status flip only (§2.1 copy rule).
Empty state: "No pending requests." Pending count is local-queue-derived, never claimed
as the relay's total (the relay may hold requests gnostr hasn't seen).

---

## 5. Data-model deltas

All in `SQLiteGroupsGateway` (same account-scoping discipline as the existing migrations —
new tables get the pubkey-scoped PK pattern from `_migrate_membership_pk`):

```sql
CREATE TABLE IF NOT EXISTS group_join_requests (
    owner_pubkey TEXT NOT NULL,        -- the ADMIN whose queue this is
    relay TEXT NOT NULL,
    group_id TEXT NOT NULL,
    requester_pubkey TEXT NOT NULL,
    event_id TEXT,                     -- 9021 event id, dedupe key
    reason TEXT,
    created_at INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',  -- pending|approved|denied_local|stale
    updated_at INTEGER,
    PRIMARY KEY (owner_pubkey, relay, group_id, requester_pubkey)
);

CREATE TABLE IF NOT EXISTS group_criteria (
    relay TEXT NOT NULL,
    group_id TEXT NOT NULL,
    criterion TEXT NOT NULL,           -- follows_admin|nip05_valid|zapped_group|seen_since|in_contacts
    param TEXT,                        -- criterion-specific (e.g. pubkey for seen_since date)
    enabled INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (relay, group_id, criterion)
);
```

`groups` table: add columns `roles TEXT` (39003 JSON), `pinned TEXT` (39005 JSON, v1.1),
`local_admin INTEGER` (latest-39001-derived, for UI gating), `last_9021_ts INTEGER`
(resume point, §4.2). Migration pattern: `PRAGMA table_info` guard + ALTER, idempotent,
same style as `_migrate_relay_keys`.

`group_membership`: unchanged (state machine already fits; admin-queue membership is
orthogonal).

---

## 6. Security & trust notes

1. **Preview gate is absolute** (§0.1). No 9002/9000/39000 from a non-relay key is ever
   rendered, cached, or acted on. The creation wizard's success condition *is* a
   relay-signed 39000 echo.
2. **Advisory ≠ authority.** Criteria chips (§2.2) run on locally-cached or
   best-effort-fetched data. A ✓ chip must cite its source (local table / REQ date);
   a stale ✓ is worse than `?`. Render `?` generously.
3. **Admin gating is remote-verified.** UI admin actions unlock only on latest relay-signed
   39001 containing the local pubkey; a removed admin's UI must re-lock on the next echo
   (and the 9000/9001 audit view makes the removal visible).
4. **Deny is local** (§2.1) — never send a fabricated "denial" event; NIP-29 has none.
5. **Private groups stay aborted** until NIP-42 AUTH support lands (v1 rule, unchanged);
   the wizard blocks the `private` toggle with copy pointing at the roadmap.
6. **Relay-hint hygiene** everywhere via `normalize_relay_hint` (single source, v1 rule).
7. **No criteria data leaves the device.** The engine is read-only over local tables +
   standard public REQs; nothing about a requester is published anywhere by gnostr.

---

## 7. What NIP-29 CANNOT do (do not promise these)

1. **No automated admission criteria in the protocol.** No "must follow X", "zap ≥ N",
   "invite required beyond codes" primitives. 9021 rejection messages *may* mention
   payment, but criteria enforcement is relay policy, full stop.
2. **No deny/reject event.** Admins decline by inaction (or relay policy). Any "denied"
   state gnostr shows is local.
3. **No protocol-defined roles.** `owner`/`admin`/`moderator` names are relay inventions
   surfaced via 39003; gnostr cannot guarantee any role exists or means anything
   cross-relay.
4. **No client-only group creation.** 9007 exists, but only NIP-29 relays accept it; on a
   plain relay there is nothing to create against.
5. **No cross-relay groups.** A group is bound to one enforcing relay; "the group" on
   two relays is a fork/migration, manually handled. Membership does not federate.
6. **No guaranteed member roster.** 39002 may be withheld/partial/hidden (`hidden` flag).
   Member counts are best-effort.
7. **No notification/push primitive.** 9021 delivery to admins depends on the relay and
   on gnostr being subscribed; offline admins see requests only on next sync.
8. **No invite expiry/revocation semantics.** 9009 codes are arbitrary strings; lifetime
   is relay policy.
9. **No private-group reading without relay AUTH** (NIP-42), which gnostr lacks in v1.
10. **No subgroups, pins, or AV in v1** of this spec (they exist in the NIP; §0 ruling).
11. **No edit-history/undo.** 9002/9000 are fire-and-forget; a bad metadata edit is
    corrected by another 9002 — the audit log shows the sequence, not a diff tool.

---

## 8. Milestones & effort

| # | Milestone | Contents | Effort |
|---|---|---|---|
| M1 | Requests queue + admin gating | 9021 in group sub, `group_join_requests` table, queue UI, Approve(9000)/Deny(local), 39001-derived admin gating, sidebar badge + toast | 3–4 d |
| M2 | Member management | member list (39002 w/ partial-handling), add/remove (9000/9001), audit tab (9000–9010 filter) | 2–3 d |
| M3 | Creation wizard | relay pick → 9007 → 9002 → 9000 sequence, echo-watching, fallback copy, 10009 replace | 3–4 d |
| M4 | Criteria engine (advisory) | `group_criteria` table, 5 check functions, hints strip w/ source citations, requester pre-flight | 2–3 d |
| M5 | Metadata edit + polish | 9002 form, live 39000 refresh, role chips on posts, failure-copy pass | 1–2 d |
| — | **Total v1** | | **11–16 d** |

v1.1 candidates (not estimated here): invite-code issuance (9009) + paste-admission UX;
pinned strip (39005/9010); blossom upload for picture/banner.

Dependency note: M1 unblocks the LivingOnLinux rollout (§1 of the lol-community draft)
end-to-end on khatru; M3 is independent of the relay being live (wizard degrades to
fallback copy).

---

## 9. Handoff contract (researcher ↔ code-cat)

```json
{
  "spec_id": "nip29-community-tooling-v1",
  "domain": "linux-desktop / nostr",
  "claim": "In-app NIP-29 community creation, gating and management is fully specifiable on current NIP-29 + khatru, except automated admission criteria, which are relay-policy-only and may ship as an advisory UI layer that never auto-approves.",
  "citations": ["nostr-protocol/nips 29.md (read 2026-12-15)", "gnostr src/gnostr/groups.py", "gnostr src/gnostr/gateway/groups_gateway.py", "docs/specs/drafts/lol-community-and-accounts-v1.md"],
  "code_contract": {
    "api_or_abi": "SQLiteGroupsGateway gains group_join_requests + group_criteria (PKs owner/account-scoped per _migrate_membership_pk pattern); groups.py gains parse_39003/parse_39005 + criteria check fns; client group-relay sub filter gains kind 9021; GroupDetailPage gains admin queue pane gated on latest-39001 membership.",
    "test_vectors": [
      "TV1: 39001 signed by relay self-pk containing local pubkey -> admin UI unlocked; same event signed by any other key -> stays locked (preview gate).",
      "TV2: kind-9021 {tags:[['h','livingonlinux']]} arriving on group-relay sub -> row in group_join_requests(status=pending), sidebar badge increments; duplicate 9021 same requester -> no second row (PK dedupe).",
      "TV3: Approve button -> emitted event kind=9000, tags [['h','livingonlinux'],['p',<requester-hex>]], signed by admin key; Deny -> zero events emitted, row status=denied_local.",
      "TV4: criteria follows_admin with requester absent from local following AND kind-3 REQ timeout -> chip renders '?' not ✗.",
      "TV5: wizard sends 9007 on relay lacking NIP-29 support -> relay OK false -> wizard shows fallback copy, no 10009 write, no success state."
    ],
    "standardness_vs_consensus": "9007/9009/9010/39003/39005 are current upstream NIP-29 (verified 2026-12-15) but relay-dependent in practice; khatru is the reference implementation for James' group. public/open flags are legacy-text; display verbatim, never gate on them.",
    "open_questions": [
      "OQ1: Does the deployed khatru version accept 9007 create-group, or must group creation stay operator-side (lol-draft step 2)? Verify against the pinned khatru build before M3 implementation.",
      "OQ2: Does khatru deliver 9021 events to admins who are subscribed (assumed yes per NIP-29 relay behavior), or only emit them on the group's public feed? Affects M1 sub design.",
      "OQ3: Does khatru enforce 'previous'-tag timeline refs for group kind-1 posts? gnostr already builds them; confirm relay tolerance."
    ]
  }
}
```

code-cat may reject any slice only by citing an `open_question` or a concrete
counter-example; the researcher revises the contract, not the prose.

---

*End of spec. No implementation code was changed for this document.*