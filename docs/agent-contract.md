# Gnostr agent contract (gn-15)

**Audience:** AI agents (Hermes and friends) driving gnostr headlessly for
real workflows — drafting/publishing longform 30023 articles for the NIP-W
pipeline, reading note feeds for monitoring, profile lookups — with no GUI
and **no private key in any agent path**.

**Companion:** the FireFit (fit-8) and FireFinance (ff-18) agent contracts —
same doc shape, same conventions (stable verb surface, JSON envelopes,
one-sentence errors, fixed exit codes).

Implementation: `src/gnostr/cli.py` (verb surface + session driver),
launcher `gnostr-cli` (installed; also `python3 -m gnostr.cli` with the app
on `sys.path`). Tests: `tests/test_cli_agent_contract.py` (Tier-1, in-process
fake relay via `tests/fakes.py` — the real client publish/read paths, token
bucket, OK-acks, NIP-37 wraps).

## §1 Golden rules

1. **Keys never enter or leave the process.** The parser accepts no nsec,
   hex-key, password, or ncryptsec flag — there is nothing to pass. Signing
   happens exclusively through gnostr's own custody chain: libsecret keyring
   (`key_manager.py`) → `NostrClient._sign` / `_dispatch_signed`. The CLI
   reads the keyring once and hands the key straight to `client.set_keys`;
   no verb returns it, prints it, or writes it (§5).
2. **Publishing requires an explicit `--account` that matches the keyring
   identity (§3).** There is no implicit default identity — an agent can
   never publish "as whoever the app happens to have loaded".
3. **Read verbs never sign.** `account list`, `profile get`, `feed notes`,
   `feed articles`, `article list-drafts`, `article get` open no signing
   path at all.
4. **One publisher: the client.** Every REQ and EVENT rides the existing
   `NostrClient` — REQ token bucket, sub budget, relay retry,
   `pending_publishes` OK-acks, `draft_target_relays`,
   `publish_draft_article` (kind-5 supersede only after the 30023 OK-ack).
   `cli.py` opens zero sockets itself; a static test pins this (§5).
5. **Everything is pipe-safe.** No color, no prompts, no stdin reads, no TTY
   assumptions; `--json` emits exactly one JSON envelope on stdout. Errors
   are one short sentence. Exit codes are fixed (§4).

## §2 Command surface (stable-flags contract)

```
gnostr-cli [--json] [--verbose] [--timeout SECONDS] [--relay URL] <verb>

account list
profile get <npub|64-hex>
feed notes [--author <npub|64-hex>]… [--since UNIX] [--since-hours N] [--limit N]
feed articles [--limit N]
article draft --account <npub|64-hex> --title TITLE (--body-file PATH | --body TEXT)
            [--d SLUG] [--tag TOPIC]… [--draft-expiration SECONDS]
article list-drafts
article publish-draft --account <npub|64-hex> (--wrap EVENT_ID | --d SLUG)
article get (--id EVENT_ID | --a 30023:<pubkey>:<d>) [--limit N]
```

Global flags (stable; adding new optional flags is compatible, changing or
removing one is a contract break):

| Flag | Meaning | Default |
|---|---|---|
| `--json` | single machine-readable JSON envelope on stdout (§6) | human lines |
| `--verbose` | progress lines on **stderr**, prefixed `[gnostr-cli]`; never interpolates secrets | off |
| `--timeout SECONDS` | per-verb relay wait budget | 20 |
| `--relay URL` | extra relay for **this session only** — never persisted to config | — |

Defaults: `DEFAULT_LIMIT` 50, `DEFAULT_FEED_SINCE_HOURS` 24, draft expiry
30 days (NIP-37 max). Identifiers accept `npub…` or 64-hex pubkey anywhere
an account is named.

Verb semantics:

- `account list` — the keyring-custodied account (`signable: true`) plus
  accounts known from config. Pure local inspection.
- `profile get` — newest kind-0 for one identity from the configured relays
  (falls back to the local DB cache).
- `feed notes` — recent kind-1 notes (author-filtered), for monitoring.
- `feed articles` — recent 30023 articles across configured relays.
- `article draft` — builds a NIP-37 kind-31234 draft wrap (self↔self NIP-44;
  the inner UNSIGNED 30023 template lives only inside the wrap), publishes
  it through the client, returns the wrap id + slug. Body arrives via
  `--body-file` or `--body`; the CLI never reads stdin. `--d` defaults to a
  sha256 of title+body (stable slug for re-drafting).
- `article list-drafts` — the NIP-37 read side (`client.fetch_drafts` fan-in,
  including legacy 30024 rows flagged `legacy: true`).
- `article publish-draft` — resolves the wrap by `--wrap` id or `--d` slug,
  rebuilds the 30023 via `longform.build_article_from_draft`, publishes via
  `client.publish_draft_article`, then **re-reads the article id from a
  relay** before reporting success (`readback_verified: true`).
- `article get` — one article by event id, or by NIP-33 coordinate.

## §3 Account selection (no implicit identity)

Publish verbs (`article draft`, `article publish-draft`) require `--account`:

- Missing `--account` → argparse exit 2 (the flag is `required=True`).
- `--account` not matching the keyring account → exit 3, error
  `--account does not match the keyring account (npub…) — the CLI signs
  only with gnostr's own custody`, and **nothing is published** (the check
  runs before any relay dispatch).
- No keyring account at all → exit 3 (`no configured account in gnostr's
  keyring …`): the agent cannot act as a random test identity, and cannot
  log one in — login is the user's act through the app (or the app's key
  import).

## §4 Exit codes

| Code | Meaning | Examples |
|---|---|---|
| 0 | success | verb completed, envelope emitted |
| 2 | usage / validation | unknown verb, bad `--a` coordinate, empty body, `--draft-expiration` out of 1..30 days, unreadable `--body-file` |
| 3 | custody | missing/mismatched `--account`, no keyring account |
| 4 | environment / connectivity | no relay reachable, relay rejected the event, no GNOME runtime (PyGObject), article published but not readable back |
| 5 | timeout | profile/article/draft wait budget expired, interrupt |

## §5 Key custody & no-secret-leak contract

This is gnostr's existing contract #5 ("no nsec export/printing in any
path") extended to the CLI surface, pinned by tests:

- **Parser:** no flag accepts a secret; a source test asserts the parser
  has no key flag and the module opens no socket and writes no file (the
  only file touched is reading `--body-file`).
- **stdout/stderr:** `--verbose` progress lines name relays, accounts
  (npub), and verb progress — never the privkey. A test runs the full
  demo sequence with `--verbose` and asserts the nsec never appears in
  stdout or stderr.
- **files:** a test asserts no file under the run's data directory (and
  no file the CLI itself could create) contains the nsec or the hex key.
- **memory handoff:** `_load_keyring_identity()` returns the key exactly
  once and `_open_session` passes it straight to `client.set_keys` —
  identical to `main.py`'s startup path. Nothing in the agent-facing
  layer returns or echoes it.

## §6 JSON envelope

`--json` success (exactly one line on stdout):

```json
{"ok": true, "verb": "article.draft", "data": { … }}
```

`--json` failure (one line on stdout; nothing on stderr):

```json
{"ok": false, "error": "one-sentence message", "code": 3}
```

`data` shapes per verb (fields are stable; new fields may be added):

| Verb | `data` |
|---|---|
| `account list` | `{"accounts": [{"npub", "pubkey", "signable", "display_name"?}]}` |
| `profile get` | `{"npub", "pubkey", "profile": {kind-0 fields}}` |
| `feed notes` | `{"notes": [{"id", "author", "author_npub", "created_at", "content"}], "count"}` |
| `feed articles` | `{"articles": [article]}` |
| `article draft` | `{"draft_wrap_id", "d", "title", "word_count", "expires" (ISO)}` |
| `article list-drafts` | `{"drafts": [{"wrap_id", "d", "target_kind", "title", "word_count", "created_at", "legacy"}], "count"}` |
| `article publish-draft` | `{"article_id", "d", "title", "readback_verified": true}` |
| `article get` | `{"articles": [article]}` |

article object (30023, via the longform parser): `id`, `author`,
`author_npub`, `d`, `title`, `content`, `created_at`, `word_count`?, `tags`
(`t`/`title`/`published_at` only). Nulls are omitted.

Human mode (no `--json`): one `key=value` line per row/list item, no ANSI,
long text fields truncated at 80 chars with `…`.

## §7 Demo (agent round-trip)

Scripted transcript from `pytest tests/test_cli_agent_contract.py
::test_agent_sequence_draft_publish_readback -s` — the real CLI session
driving the real client paths against the in-process fake relay. The agent
command sequence it mirrors:

```
gnostr-cli --json --verbose --timeout 3 article draft \
    --account <npub> --title "Agent longform demo" --body-file article.md \
    --d gn15-demo --tag linux
gnostr-cli --json article list-drafts
gnostr-cli --json --timeout 3 article publish-draft \
    --account <npub> --d gn15-demo
gnostr-cli --json article get --id <article_id>
```

Captured envelopes — draft wrap created, found on the NIP-37 read side,
published as a 30023, read back byte-identical (and the draft superseded:
`list-drafts` afterwards returns `[]`):

```json
{"ok": true, "verb": "article.draft", "data": {"draft_wrap_id": "db1b2d46…c9eea", "d": "gn15-demo", "title": "Agent longform demo", "word_count": 49, "expires": "2027-01-21T10:30:27+00:00"}}
{"ok": true, "verb": "article.list-drafts", "data": {"drafts": [{"wrap_id": "db1b2d46…c9eea", "d": "gn15-demo", "target_kind": 30023, "title": "Agent longform demo", "word_count": 49, "created_at": 1797935427, "legacy": false}], "count": 1}}
{"ok": true, "verb": "article.publish-draft", "data": {"article_id": "8854e43e…b775", "d": "gn15-demo", "title": "Agent longform demo", "readback_verified": true}}
{"ok": true, "verb": "article.get", "data": {"articles": [{"id": "8854e43e…b775", "author": "d8e85a6b…c83b", "author_npub": "npub1mr59…q6hjf", "d": "gn15-demo", "title": "Agent longform demo", "content": "# Agent longform demo\n…", "created_at": 1797935430, "tags": [["title", "Agent longform demo"], ["published_at", "1797935430"], ["t", "linux"]]}]}}
```

(Ids shown abbreviated; the PR body carries the byte-exact transcript.)

## What agents must NOT do

- Never ask the user for an nsec, or export one "for the CLI" — the CLI has
  no key flag by design, and asking is itself the leak vector.
- Never pass `--account` values that don't match the user's configured
  account to "find one that works" — a mismatch is a stop signal (exit 3),
  not something to retry around.
- Never fork a second publisher or open relay sockets to "go faster" — all
  traffic rides the client's rate-limited funnel (issue #26 doctrine).
- Never wrap `--body` text with secrets, tokens, or unredacted personal
  data: article bodies publish publicly to whatever relays the account has
  configured.
- Never treat `--relay` as config: it is session-only and never persisted.

## Non-TTY & environment notes

- The CLI is safe under cron/pipes/exec: no color, no prompts, no stdin.
- The GNOME runtime (PyGObject/GLib) is required — inside the Flatpak
  (`flatpak run --command=gnostr-cli tech.livingonlinux.gnostr …`) or on a
  host with python3-gi. Missing runtime exits 4 with one sentence, never a
  traceback.
- gi/network/keyring imports happen only inside `_open_session()`: argparse,
  JSON parsing, and envelope logic import and test with no GTK stack.
