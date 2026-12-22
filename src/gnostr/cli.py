"""gnostr agent CLI (card gn-15 GNOSTR-AGT): headless, non-TTY safe, --json.

Contract: docs/agent-contract.md. The rules that must hold are baked into
this file's structure, not just documented:

* NO private-key path in or out. The parser never accepts an nsec/privkey
  flag; nothing here prints, logs, or writes a secret. Signing happens
  exclusively through the app's own custody chain — libsecret keyring
  (key_manager) -> NostrClient._sign / _dispatch_signed. The nsec exists in
  RAM only between keyring read and custody handoff, exactly as in main.py.
* PUBLISH verbs (article draft / publish-draft) require --account and it
  must match the keyring identity. There is no implicit default identity.
* READ verbs (profile / feed / article get / account list) never sign.
* Publishing reuses NostrClient end to end (REQ token bucket, relay retry,
  pending_publishes OK-acks, draft_target_relays, publish_draft_article).
  This module never opens a socket itself — there is no second publisher.
* gi / client / database / keyring imports happen only inside
  _open_session(); argparse, JSON envelopes, and parsing logic are testable
  without a GTK stack, and a missing GNOME runtime fails with one sentence,
  not a traceback. No color, no prompts, no stdin reads: safe under pipes,
  cron, and exec.

Exit codes (contract §4): 0 ok, 2 validation/usage, 3 custody (no keyring
key or --account mismatch), 4 environment/connectivity, 5 timeout.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_CUSTODY = 3
EXIT_ENV = 4
EXIT_TIMEOUT = 5

DEFAULT_TIMEOUT = 20.0
DEFAULT_FEED_SINCE_HOURS = 24
DEFAULT_LIMIT = 50
DEFAULT_DRAFT_EXPIRY_DAYS = 30  # NIP-37: drafts must expire (max 30 days)


class CliError(Exception):
    """One-sentence failure with an exit code (docs/agent-contract.md §4)."""

    def __init__(self, message: str, code: int = EXIT_USAGE):
        super().__init__(message)
        self.message = message
        self.code = code


# ---------------------------------------------------------------------------
# session driver — the only place that touches NostrClient
# ---------------------------------------------------------------------------


class AgentSession:
    """Thin driver over a live NostrClient.

    Observation is a read-only tap on client._handle_event plus the
    client's own sub-eose / publish-result signals — bookkeeping only,
    never a second relay path. pump() is the GLib main-context iteration
    (real host) or the test shim's idle-drain; both are non-TTY safe.
    """

    def __init__(self, client, pump, timeout: float = DEFAULT_TIMEOUT):
        self.client = client
        self.pump = pump
        self.timeout = timeout
        self.verbose = False
        self._events: list[dict] = []
        self._eose: set[tuple[str, str]] = set()
        self._publish_results: dict[str, tuple] = {}
        self._tap_events = False
        # The client's REQ dedup (REQ_DEDUP_WINDOW) keys on sub_id: an
        # identical sub_id inside the window is swallowed to absorb widget
        # remount storms. A CLI issuing the same verb twice (monitoring
        # loops!) must not be swallowed like a remount — each snapshot REQ
        # gets a fresh sequence suffix (the client's own dm_poll_<seq>
        # house pattern).
        self._req_seq = 0
        self._last_draft_fetch = 0.0

        original = client._handle_event

        def _tapped(ev, relay_url=None):
            if self._tap_events:
                self._events.append(ev)
            return original(ev, relay_url)

        client._handle_event = _tapped

        def _on_eose(_src, sub_id, relay_url):
            self._eose.add((sub_id, relay_url))

        def _on_publish_result(_src, event_id, accepted, message, relay_url, label):
            self._publish_results[event_id] = (accepted, message, relay_url, label)

        client.connect("sub-eose", _on_eose)
        client.connect("publish-result", _on_publish_result)

    # -- bookkeeping helpers -------------------------------------------------

    def log(self, message: str):
        if self.verbose:
            print(f"[gnostr-cli] {message}", file=sys.stderr)

    def wait_for(self, predicate, timeout: float | None = None) -> bool:
        limit = self.timeout if timeout is None else timeout
        deadline = time.time() + limit
        while time.time() < deadline:
            self.pump()
            try:
                if predicate():
                    return True
            except Exception:
                pass
            time.sleep(0.01)
        self.pump()
        try:
            return bool(predicate())
        except Exception:
            return False

    # -- relay verbs (all through the existing client path) ------------------

    def ensure_connected(self):
        client = self.client
        if not getattr(client, "relay_urls", None):
            raise CliError("no relays configured (config.json)", EXIT_ENV)
        client.connect_all()

        def connected():
            return any(r.is_connected for r in client.active_relays.values())

        if not self.wait_for(connected):
            raise CliError("no relay could be reached", EXIT_ENV)

    def _verify_drained(self):
        """GNOSTR-VERIFY: relay EVENT frames ride the client's verify
        worker thread — _handle_event lands AFTER EOSE by the batch
        verify time (measured ~15 ms for one event). Settling a snapshot
        on EOSE alone races the worker and drops the newest events.
        Drain = queue empty AND _verify_pending zero (the counter covers
        the in-flight batch that queue.empty() cannot see)."""
        client = self.client
        q = getattr(client, "_verify_queue", None)
        if q is None:
            return True
        return q.empty() and getattr(client, "_verify_pending", 0) == 0

    def snapshot(
        self, sub_id: str, filters: dict, timeout: float | None = None
    ) -> list[dict]:
        """One-shot REQ (client.request_once → read-role relays), collect
        tapped events, settle on EOSE from every read relay (or timeout),
        then drain the verify worker so every tapped event is in."""
        self._events = []
        base = sub_id
        self._req_seq += 1
        # NIP-01 sub_id <= 63 chars (SUB_ID_MAX_LEN); bases are short
        # literals, so the slice only ever trims the seq suffix.
        sub_id = f"{base}_{self._req_seq}"[:63]
        self._eose = set()
        self._tap_events = True
        try:
            self.client.request_once(sub_id, filters)
            expected = max(1, len(self.client._read_relays()))

            def done():
                seen = {
                    url
                    for sid, url in self._eose
                    if sid == base or sid.startswith(base + "_")
                }
                return len(seen) >= expected

            self.wait_for(done, timeout)
            # EOSE settles the relay side; the verify worker settles ours.
            self.wait_for(self._verify_drained, 5.0)
        finally:
            self._tap_events = False
        return list(self._events)

    def publish_signed(
        self, unsigned: dict, label: str, timeout: float | None = None
    ) -> tuple[bool, str]:
        """Sign-then-publish through the client's own funnel
        (_dispatch_signed: signer backend or local keyring key +
        pending_publishes OK tracking). Returns (accepted, detail)."""
        from . import nostr_utils

        event_id = nostr_utils.compute_event_id(unsigned)
        self._publish_results.pop(event_id, None)
        if not self.client._dispatch_signed(unsigned, label):
            return False, "signing or dispatch failed (no key custody?)"
        got = self.wait_for(lambda: event_id in self._publish_results, timeout)
        if not got:
            return False, f"no OK-ack within {timeout}s"
        accepted, message, relay_url, _label = self._publish_results[event_id]
        if not accepted:
            return False, f"relay rejected: {message or relay_url}"
        return True, relay_url or "accepted"

    def list_drafts(self, timeout: float | None = None) -> list:
        """client.fetch_drafts fan-in (existing NIP-37 read path)."""
        out: list = []
        settled: list = []

        def done(entries, meta):
            out.extend(entries)
            settled.append(meta)

        # fetch_drafts uses the client's fixed drafts sub_id; a second call
        # inside REQ_DEDUP_WINDOW would be deduped to nothing and the fresh
        # state machine would only settle on the 12 s longform timeout.
        # Honor the window (the client's own "deliberate later re-fetch")
        # instead of fighting it with a second request path.
        gap = time.monotonic() - self._last_draft_fetch
        if gap < 2.1:
            self.wait_for(lambda: False, 2.1 - gap)
        self._last_draft_fetch = time.monotonic()

        self.client.fetch_drafts(done)
        self.wait_for(lambda: bool(settled), timeout)
        return out

    def publish_from_draft(self, entry, timeout: float | None = None):
        """Rebuild + publish via client.publish_draft_article (signs once,
        fans to draft_target_relays, kind-5 supersedes the wrap on OK)."""
        from . import longform

        article = longform.build_article_from_draft(entry, self.client.my_pubkey or "")
        if article is None:
            raise CliError("draft body is not readable (undecryptable?)")
        event_id = _compute_event_id(article)
        dispatched = self.client.publish_draft_article(article, entry.wrap_id)
        if not dispatched:
            raise CliError(
                "draft publish could not be dispatched (no target relays?)",
                EXIT_ENV,
            )
        settled = self.wait_for(lambda: event_id in self._publish_results, timeout)
        accepted = settled and self._publish_results.get(event_id, (False,))[0]
        return article, event_id, bool(accepted)


# ---------------------------------------------------------------------------
# key custody — libsecret only; the value is never returned to callers that
# print it, and _open_session hands it straight to client.set_keys
# ---------------------------------------------------------------------------


def _load_keyring_identity():
    """Return (privkey_hex, pubkey_hex) from gnostr's key custody, or
    (None, None) when no account is configured. Never raises."""
    try:
        from . import nostr_utils
        from .key_manager import KeyManager
    except ImportError:
        return None, None
    try:
        raw = KeyManager().load_key()  # nosemgrep: gnostr-key-plaintext-sink -- gn-15 key custody: callers verified to use the key only for in-memory signing (nip44 conversation key / client.set_keys), never print/log/write (reviewed t_30d0a84c cluster 2 mechanism)
    except Exception:
        return None, None
    if not raw or not isinstance(raw, str):
        return None, None
    try:
        # The keyring may hold a hex key (login dialog stores hex) or an
        # "nsec…" bech32 string (older path) — mirrors main.py's startup
        # normalization so both custody paths work.
        priv_hex = nostr_utils.nsec_to_hex(raw) if raw.startswith("nsec") else raw  # nosemgrep: gnostr-key-plaintext-sink -- gn-15 key custody: callers verified to use the key only for in-memory signing (nip44 conversation key / client.set_keys), never print/log/write (reviewed t_30d0a84c cluster 2 mechanism)
        return priv_hex, nostr_utils.get_public_key(priv_hex)  # nosemgrep: gnostr-key-plaintext-sink -- gn-15 key custody: callers verified to use the key only for in-memory signing (nip44 conversation key / client.set_keys), never print/log/write (reviewed t_30d0a84c cluster 2 mechanism)
    except Exception:
        return None, None


def _normalize_account(value: str) -> str:
    from . import nostr_utils

    value = (value or "").strip()
    if nostr_utils.is_valid_hex_key(value) and len(value) == 64:
        return value
    try:
        return nostr_utils.npub_to_hex(value)
    except Exception:
        raise CliError(f"account must be an npub or 64-hex pubkey: {value!r}")


def _require_publish_identity(session: AgentSession, args) -> str:
    """Contract §3: publish verbs require an explicit --account that matches
    the keyring-custodied identity. No implicit default, ever."""
    raw = getattr(args, "account", None)
    if not raw:
        raise CliError(
            "publishing requires --account (the configured account to sign "
            "with); the CLI has no default identity",
            EXIT_CUSTODY,
        )
    wanted = _normalize_account(raw)
    have = getattr(session.client, "my_pubkey", None)
    if not have:
        raise CliError(
            "no configured account in gnostr's keyring (run gnostr once to "
            "log in, or import a key via the app's key import)",
            EXIT_CUSTODY,
        )
    if wanted != have:
        raise CliError(
            f"--account does not match the keyring account ({_npub(have)}) "
            "— the CLI signs only with gnostr's own custody",
            EXIT_CUSTODY,
        )
    return wanted


def _npub(hex_key: str) -> str:
    from . import nostr_utils

    try:
        return nostr_utils.hex_to_npub(hex_key)
    except Exception:
        return hex_key


def _compute_event_id(unsigned: dict) -> str:
    from . import nostr_utils

    return nostr_utils.compute_event_id(unsigned)


# ---------------------------------------------------------------------------
# verbs
# ---------------------------------------------------------------------------


def verb_account_list(session: AgentSession, args):
    client = session.client
    signable = getattr(client, "my_pubkey", None)
    known = []
    payload = getattr(client, "_config_payload", None) or {}
    # config.json nests saved accounts under "accounts" ({hex: {...}});
    # accept a flat "accounts:<hex>" spelling too, defensively.
    nested = payload.get("accounts") if isinstance(payload, dict) else None
    if isinstance(nested, dict):
        known.extend(pk for pk in nested if isinstance(pk, str))
    for key in payload:
        if isinstance(key, str) and key.startswith("accounts:"):
            known.append(key.split(":", 1)[1])
    if signable and signable not in known:
        known.insert(0, signable)
    accounts = []
    for pk in known:
        row = {"npub": _npub(pk), "pubkey": pk, "signable": pk == signable}
        try:
            prof = client.db.get_profile(pk) or {}
            name = prof.get("display_name") or prof.get("name")
            if name:
                row["display_name"] = name
        except Exception:
            pass
        accounts.append(row)
    return {"accounts": accounts}


def verb_profile_get(session: AgentSession, args):
    target = _normalize_account(args.identifier)
    events = session.snapshot(
        f"cli_profile_{target[:8]}",
        {"kinds": [0], "authors": [target], "limit": 1},
    )
    prof = None
    for ev in sorted(events, key=lambda e: e.get("created_at") or 0):
        if ev.get("kind") == 0 and ev.get("pubkey") == target:
            prof = _parse_kind0(ev.get("content"))
    if prof is None:
        try:
            prof = session.client.db.get_profile(target)
        except Exception:
            prof = None
    if prof is None:
        raise CliError(
            f"profile not found for {_npub(target)} on the configured relays",
            EXIT_TIMEOUT if events else EXIT_ENV,
        )
    return {"npub": _npub(target), "pubkey": target, "profile": prof}


def _parse_kind0(content):
    if not isinstance(content, str):
        return None
    try:
        data = json.loads(content)
        return data if isinstance(data, dict) else None
    except (json.JSONDecodeError, ValueError):
        return None


def verb_feed_notes(session: AgentSession, args):
    filters = {"kinds": [1], "limit": args.limit}
    if args.since is not None:
        filters["since"] = args.since
    else:
        filters["since"] = int(time.time()) - args.since_hours * 3600
    authors = [_normalize_account(a) for a in (args.author or [])]
    if authors:
        filters["authors"] = authors
    events = session.snapshot("cli_feed_notes", filters)
    out = []
    for ev in sorted(events, key=lambda e: -(e.get("created_at") or 0)):
        if ev.get("kind") != 1:
            continue
        if authors and ev.get("pubkey") not in authors:
            continue
        out.append(
            {
                "id": ev.get("id"),
                "author": ev.get("pubkey"),
                "author_npub": _npub(ev.get("pubkey") or ""),
                "created_at": ev.get("created_at"),
                "content": ev.get("content") or "",
            }
        )
        if len(out) >= args.limit:
            break
    return {"notes": out, "count": len(out)}


def verb_feed_articles(session: AgentSession, args):
    events = session.snapshot(
        "cli_feed_articles", {"kinds": [30023], "limit": args.limit}
    )
    return {"articles": [_article_json(ev) for ev in events if ev]}


def verb_article_get(session: AgentSession, args):
    if args.id:
        event_id = args.id.strip().lower()
        if len(event_id) != 64:
            raise CliError("--id must be a 64-hex event id")
        filters = {"ids": [event_id], "limit": 1}
    else:
        kind, author, d_tag = _parse_a_coord(args.a)
        filters = {
            "kinds": [kind],
            "authors": [author],
            "limit": args.limit,
        }
        if d_tag:
            filters["#d"] = [d_tag]
    events = session.snapshot("cli_article_get", filters)
    articles = [_article_json(ev) for ev in events if ev.get("kind") == 30023]
    if not articles:
        raise CliError(
            "article not found (or not on the configured relays)", EXIT_TIMEOUT
        )
    return {"articles": articles}


def _parse_a_coord(coord: str):
    parts = (coord or "").split(":")
    if len(parts) < 3 or parts[0] != "30023":
        raise CliError("--a must be a NIP-33 coordinate: 30023:<pubkey>:<d>")
    d_tag = ":".join(parts[2:])
    return 30023, _normalize_account(parts[1]), d_tag


def _article_json(ev):
    from . import longform

    card = longform.parse_article_event(ev)
    if card is None:
        raise CliError("event did not parse as a 30023 article")
    data = {
        "id": ev.get("id"),
        "author": ev.get("pubkey"),
        "author_npub": _npub(ev.get("pubkey") or ""),
        "d": getattr(card, "d", None),
        "title": getattr(card, "title", None),
        "content": ev.get("content") or "",
        "created_at": ev.get("created_at"),
        "word_count": getattr(card, "word_count", None),
        "tags": [
            t
            for t in (ev.get("tags") or [])
            if isinstance(t, list) and t and t[0] in ("t", "title", "published_at")
        ],
    }
    return {k: v for k, v in data.items() if v is not None}


def verb_article_draft(session: AgentSession, args):
    """Create a NIP-37 kind-31234 draft wrap (self<->self NIP-44, expiring)
    and publish it through the client — the CLI-side composer the app's
    read-only drafts page never had (longform.py supplies the parse/publish
    half; this is the build half, mirroring parse_draft_event's shape)."""
    import hashlib
    from datetime import datetime, timezone

    from . import nip44, nostr_utils

    _require_publish_identity(session, args)
    if args.body_file:
        try:
            body = pathlib.Path(args.body_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise CliError(f"cannot read --body-file: {exc.strerror or exc}")
    elif args.body is not None:
        body = args.body
    else:
        raise CliError(
            "draft needs --body-file <path> or --body <text> "
            "(the CLI never reads stdin)"
        )
    if not body.strip():
        raise CliError("draft body is empty")
    if (
        args.draft_expiration <= 0
        or args.draft_expiration > DEFAULT_DRAFT_EXPIRY_DAYS * 86400
    ):
        raise CliError("--draft-expiration must be 1..30 days in seconds (NIP-37)")

    client = session.client
    pub = client.my_pubkey
    now = int(time.time())
    slug = (
        args.d
        or hashlib.sha256(f"{args.title}\n{body}".encode("utf-8")).hexdigest()[:12]
    )
    inner_tags = [
        ["d", slug],
        ["title", args.title],
        ["expiration", str(now + args.draft_expiration)],
    ] + [["t", t] for t in (args.tag or [])]
    inner = {
        "pubkey": pub,
        "kind": 30023,
        "created_at": now,
        "tags": inner_tags,
        "content": body,
    }
    privkey, _ = _load_keyring_identity()
    if not privkey:
        raise CliError(
            "draft encryption needs the keyring account (key custody lost?)",
            EXIT_CUSTODY,
        )
    conversation_key = nip44.get_conversation_key(
        bytes.fromhex(privkey), bytes.fromhex(pub)
    )
    wrap_unsigned = nostr_utils.build_event(
        pub,
        31234,
        nip44.encrypt(json.dumps(inner), conversation_key),
        [["k", "30023"], ["expiration", str(now + args.draft_expiration)]],
        created_at=now,
    )
    accepted, detail = session.publish_signed(
        wrap_unsigned, "Draft", timeout=args.timeout
    )
    if not accepted:
        raise CliError(f"draft wrap was not accepted: {detail}", EXIT_ENV)
    wrap_id = _compute_event_id(wrap_unsigned)
    expires_iso = datetime.fromtimestamp(
        now + args.draft_expiration, timezone.utc
    ).isoformat()
    return {
        "draft_wrap_id": wrap_id,
        "d": slug,
        "title": args.title,
        "word_count": len(body.split()),
        "expires": expires_iso,
    }


def verb_article_list_drafts(session: AgentSession, args):
    drafts = session.list_drafts(timeout=args.timeout)
    out = []
    for entry in drafts:
        out.append(
            {
                "wrap_id": entry.wrap_id,
                "d": entry.d,
                "target_kind": entry.target_kind,
                "title": entry.title,
                "word_count": entry.word_count,
                "created_at": entry.created_at,
                "legacy": entry.legacy,
            }
        )
    return {"drafts": out, "count": len(out)}


def verb_article_publish_draft(session: AgentSession, args):
    _require_publish_identity(session, args)
    drafts = session.list_drafts(timeout=args.timeout)
    entry = None
    for candidate in drafts:
        if args.wrap and candidate.wrap_id == args.wrap:
            entry = candidate
            break
        if args.d and candidate.d == args.d:
            entry = candidate
            break
    if entry is None:
        raise CliError(
            "no matching draft on the configured relays "
            "(check --wrap <id> or --d <slug>; drafts expire)",
            EXIT_TIMEOUT,
        )
    article, event_id, accepted = session.publish_from_draft(
        entry, timeout=args.timeout
    )
    verified = False
    if accepted:
        readback = session.snapshot(
            "cli_publish_verify", {"ids": [event_id], "limit": 1}
        )
        verified = any(ev.get("id") == event_id for ev in readback)
    if not verified:
        raise CliError(
            "article was published but could not be read back "
            f"as event {event_id} — check relay acceptance",
            EXIT_ENV,
        )
    return {
        "article_id": event_id,
        "d": article.get("tags") and _tag_d(article),
        "title": _tag_value(article.get("tags"), "title"),
        "readback_verified": True,
    }


def _tag_value(tags, key):
    for tag in tags or []:
        if isinstance(tag, list) and len(tag) >= 2 and tag[0] == key:
            return tag[1]
    return None


def _tag_d(article):
    return _tag_value(article.get("tags"), "d")


# ---------------------------------------------------------------------------
# session bootstrap (the only gi/network/keyring region)
# ---------------------------------------------------------------------------


def _open_session(args) -> AgentSession:
    try:
        from gi.repository import GLib
    except ImportError:
        raise CliError(
            "gnostr CLI needs the GNOME runtime (PyGObject) — run it inside "
            "the gnostr Flatpak or with python3-gi installed",
            EXIT_ENV,
        )
    try:
        from .client import NostrClient
        from .database import Database
        from .relay_entries import make_entry
    except ImportError as exc:
        raise CliError(f"gnostr runtime unavailable: {exc}", EXIT_ENV)

    privkey, pubkey = _load_keyring_identity()
    if not pubkey:
        raise CliError(
            "no configured account in gnostr's keyring — the CLI has no "
            "default identity; log in through the gnostr app first",
            EXIT_CUSTODY,
        )

    try:
        client = NostrClient(Database())
    except Exception as exc:
        raise CliError(f"could not open gnostr's local database: {exc}", EXIT_ENV)

    # Session-only relay override: applied in memory for this run only,
    # never persisted to any settings writer.
    if args.relay:
        entries = list(getattr(client, "relay_entries", None) or [])
        entries.append(make_entry(args.relay))
        client.relay_entries = entries

    client.set_keys(pubkey, privkey)

    def pump():
        return GLib.MainContext.default().iteration(False)

    session = AgentSession(client, pump, timeout=args.timeout)
    session.verbose = bool(args.verbose)
    session.log(f"account {_npub(pubkey)}")
    session.ensure_connected()
    return session


# ---------------------------------------------------------------------------
# argument surface + dispatch
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gnostr-cli",
        description=(
            "Headless gnostr for agents: draft, publish, read. Keys never "
            "enter or leave this process (docs/agent-contract.md)."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="machine-readable single-JSON envelope on stdout",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="progress lines on stderr (secrets are never interpolated)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        metavar="SECONDS",
        help=f"per-verb relay wait budget (default {DEFAULT_TIMEOUT:.0f}s)",
    )
    parser.add_argument(
        "--relay",
        metavar="URL",
        help="extra relay for this session only (never persisted)",
    )
    sub = parser.add_subparsers(dest="verb", required=True)

    acct = sub.add_parser("account", help="identity/custody inspection")
    acct_sub = acct.add_subparsers(dest="action", required=True)
    acct_sub.add_parser("list", help="keyring account + known accounts")

    prof = sub.add_parser("profile", help="profile lookup")
    prof_sub = prof.add_subparsers(dest="action", required=True)
    prof_get = prof_sub.add_parser("get", help="kind-0 profile for one identity")
    prof_get.add_argument("identifier", help="npub or 64-hex pubkey")

    feed = sub.add_parser("feed", help="read feeds (never signs)")
    feed_sub = feed.add_subparsers(dest="action", required=True)
    feed_notes = feed_sub.add_parser("notes", help="recent kind-1 notes")
    feed_notes.add_argument(
        "--author", action="append", help="npub/pubkey filter (repeatable)"
    )
    feed_notes.add_argument(
        "--since", type=int, help="unix seconds (default: --since-hours ago)"
    )
    feed_notes.add_argument("--since-hours", type=int, default=DEFAULT_FEED_SINCE_HOURS)
    feed_notes.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    feed_articles = feed_sub.add_parser("articles", help="recent 30023 articles")
    feed_articles.add_argument("--limit", type=int, default=DEFAULT_LIMIT)

    art = sub.add_parser("article", help="longform 30023 workflow")
    art_sub = art.add_subparsers(dest="action", required=True)

    draft = art_sub.add_parser(
        "draft", help="create + publish a NIP-37 draft wrap (signs)"
    )
    draft.add_argument(
        "--account",
        required=True,
        help="npub/pubkey that must match the keyring account",
    )
    draft.add_argument("--title", required=True)
    draft.add_argument("--body-file", help="markdown/plain text file")
    draft.add_argument("--body", help="inline body text (no stdin)")
    draft.add_argument("--d", help="NIP-33 slug (default: content hash)")
    draft.add_argument("--tag", action="append", help="topic tag (repeatable)")
    draft.add_argument(
        "--draft-expiration",
        type=int,
        default=DEFAULT_DRAFT_EXPIRY_DAYS * 86400,
        help="seconds until the draft expires (max 30 days)",
    )

    art_sub.add_parser("list-drafts", help="own draft wraps (NIP-37 read side)")
    publish = art_sub.add_parser(
        "publish-draft", help="publish a draft as a 30023 article (signs)"
    )
    publish.add_argument(
        "--account",
        required=True,
        help="npub/pubkey that must match the keyring account",
    )
    group = publish.add_mutually_exclusive_group(required=True)
    group.add_argument("--wrap", help="draft wrap event id")
    group.add_argument("--d", help="draft slug")

    art_get = art_sub.add_parser("get", help="read one article back")
    get_group = art_get.add_mutually_exclusive_group(required=True)
    get_group.add_argument("--id", help="event id (64-hex)")
    get_group.add_argument("--a", help="coordinate 30023:<pubkey>:<d>")
    art_get.add_argument("--limit", type=int, default=5)

    return parser


_VERBS = {
    ("account", "list"): verb_account_list,
    ("profile", "get"): verb_profile_get,
    ("feed", "notes"): verb_feed_notes,
    ("feed", "articles"): verb_feed_articles,
    ("article", "draft"): verb_article_draft,
    ("article", "list-drafts"): verb_article_list_drafts,
    ("article", "publish-draft"): verb_article_publish_draft,
    ("article", "get"): verb_article_get,
}


def run(argv=None, session: AgentSession | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    key = (args.verb, args.action)
    verb = _VERBS.get(key)
    if verb is None:
        parser.print_help(sys.stderr)
        return EXIT_USAGE
    try:
        if session is None:
            session = _open_session(args)
        data = verb(session, args)
    except CliError as exc:
        _emit_error(exc, args)
        return exc.code
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return EXIT_TIMEOUT
    _emit_ok(key, data, args)
    return EXIT_OK


def _emit_ok(key, data, args):
    if args.json:
        print(
            json.dumps(
                {"ok": True, "verb": ".".join(key), "data": data}, ensure_ascii=False
            )
        )
        return
    for name, value in data.items():
        if isinstance(value, list):
            for row in value:
                print(_human_row(row))
        else:
            print(f"{name}: {value}")


def _human_row(row):
    if not isinstance(row, dict):
        return str(row)
    bits = []
    for name in (
        "id",
        "wrap_id",
        "article_id",
        "author_npub",
        "npub",
        "title",
        "content",
        "d",
        "created_at",
        "word_count",
        "count",
    ):
        if row.get(name) is not None:
            value = row[name]
            if (
                name in ("title", "content")
                and isinstance(value, str)
                and len(value) > 80
            ):
                value = value[:80] + "…"
            bits.append(f"{name}={value}")
    return " ".join(bits) or json.dumps(row, ensure_ascii=False)


def _emit_error(exc: CliError, args):
    message = str(exc.message).splitlines()[0]
    if args.json:
        print(
            json.dumps(
                {"ok": False, "error": message, "code": exc.code}, ensure_ascii=False
            )
        )
    else:
        print(f"error: {message}", file=sys.stderr)


def main():  # pragma: no cover - entrypoint shim
    sys.exit(run())


if __name__ == "__main__":  # pragma: no cover
    main()
