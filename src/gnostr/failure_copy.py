# src/gnostr/failure_copy.py
"""NIPW-UA 3.7 — legible-failure copy engine (spec docs/specs/legible-failures-v1.md).

GTK-free on purpose, house doctrine (ui/feed_view.py, util/list_guard.py):
the wording of a failure is deterministic logic that pytest asserts, while
ui/failure_card.py only paints what this module returns.

THE GNOSTR ERROR DOCTRINE (the one-sentence constraint every failure
card must satisfy):

    A user-visible failure is exactly ONE plain-language sentence that says
    what happened and what the user can do next — no protocol frame, no
    numeric relay code, no invented server name, and no outcome the client
    has not actually observed; the raw OK / CLOSED / EOSE frames stay behind
    the Details drawer.

Four rules that follow from it, all enforced below:

1. OBSERVED-ONLY CLAIMS. A post is "Posted" only when a relay answered OK
   accepted=true. Anything unconfirmed says "saved on this device", because
   the client did put it in the local outbox (database.save_outbox) — the
   copy never promises a delivery it cannot show.
2. ONE SENTENCE, PLAIN. failure_copy() returns a single-sentence body; a
   test asserts the sentence has no protocol vocabulary.
3. SHORTEN-ONLY SERVER NAMES. short_server() may strip a scheme/path and
   clip a host, but never renames a relay ("nos.lol" -> "nos.lol", never
   -> "your server"). Invented names are how a client loses trust.
4. THE USER OWNS THE RETRY. A card always offers Retry now / Later; the
   client never re-fires into a policy-refusing relay on its own (issue #26
   ban spiral — the CLOSED handling in client.py already refuses that, and
   the copy must not imply an automatic retry it will not perform).
"""

from __future__ import annotations

import re

# --- exact card copy (spec §2; tests/test_legible_failures.py pins these) ---

HEADLINE_UNREACHABLE = "Couldn't reach your sync servers"
BODY_SAVED = "Post saved to this device"
ACTION_RETRY = "Retry now"
ACTION_LATER = "Later"
ACTION_DETAILS = "Details"

STATE_SAVED = "Saved to your device"
STATE_POSTED_ALL = "Posted to all your sync servers"

BODY_SUBSCRIBE = "Some posts may not have loaded"
BODY_SIGNER = "No key or signer is connected on this device"
HEADLINE_SIGNER = "Couldn't sign your post"
HEADLINE_ALREADY = "Already posted"
BODY_ALREADY = "Your post is already on your sync servers"
BODY_REPLACED = "Post saved on this device — a sync server already has a newer version."

# Protocol vocabulary that must NEVER reach a user-facing sentence.
# Kept inline (not a data file) so the guard test and the copy live together.
# Matched with word boundaries (see is_plain_sentence) so 'ok' cannot match
# inside 'book' and a real 'OK' frame always does.
FORBIDDEN_TOKENS = (
    "OK",
    "CLOSED",
    "EOSE",
    "NOTICE",
    "AUTH",
    "REQ",
    "EVENT",
    "kind",
    "wss",
    "ws",
    "nip",
    "pubkey",
    "rate",
    "limited",
    "timeout",
    "idle",
    "relay",
    "relays",
    "sub_id",
    "signed",
    "signature",
)

# --- rejection classification (NIP-01 OK message + NIP-22 CLOSED message) ---
# One sentence per policy bucket, and the buckets are the SAME policy classes
# client._handle_ok / NostrRelay.handle_sub_closed already branch on, so the
# copy cannot drift from the behaviour (doctrine: copy is a view of the
# client's own decision, never a second opinion about it).
_BUCKET_BODIES = {
    "rate_limit": "Post saved on this device — a sync server is limiting how often you can post.",
    "payment": "Post saved on this device — a sync server needs payment before it accepts posts.",
    "auth": "Post saved on this device — a sync server asks for a sign-in it cannot offer you yet.",
    "blocked": "Post saved on this device — a sync server will not accept posts from this account.",
    # No 'kind' here: the doctrine's vocabulary guard forbids it even in
    # innocent English — the sentence says the same thing without jargon.
    "not_allowed": "Post saved on this device — a sync server does not accept posts like this.",
    "duplicate": BODY_ALREADY,
    "replaced": BODY_REPLACED,
    "timeout": BODY_SAVED,
    "generic": BODY_SAVED,
}


def classify_rejection(message: str) -> str:
    """Bucket a raw OK/CLOSED message into a policy class.

    Returns one of: rate_limit | payment | auth | blocked | not_allowed |
    duplicate | replaced | timeout | generic. Numeric NIP-01 prefixes
    ('2: payment required', '4: blocked:') are matched on their code too,
    because many relays send only the bare code.
    """
    m = (message or "").lower()
    if not m:
        # Silence IS timeout-shaped: a settle with no reason attached is the
        # sweep's "no relay answered" shape, the bucket the auto round retries.
        return "timeout"
    if m.startswith("2:") or "payment" in m or "paid relay" in m:
        return "payment"
    if m.startswith("4:") or "blocked" in m:
        return "blocked"
    if m.startswith("1:") or "rate" in m or "too many" in m:
        return "rate_limit"
    if m.startswith("3:") or "auth" in m:
        return "auth"
    # relay-config-ordering-truth-v1 §4: the relay holds a strictly newer
    # event for this (author, kind) — these bytes are dead. Confirmed wire
    # strings: strfry 'replaced: have newer event' (RelayWriter.cpp),
    # khatru policy 'event too old'. nostr-rs-relay answers a replaced
    # publish with OK *true* 'duplicate: ' instead (db.rs), so it lands in
    # the duplicate bucket and never needs this one.
    if "replaced" in m or "have newer event" in m or "too old" in m:
        return "replaced"
    if "duplicate" in m:
        return "duplicate"
    if "not allowed" in m or "not permitted" in m or "restricted" in m:
        return "not_allowed"
    if "timeout" in m or "idle" in m or "no relay" in m or "not connected" in m:
        return "timeout"
    return "generic"


def is_connection_shaped(message: str) -> bool:
    """True when a publish failure is CONNECTION noise, not a verdict on the
    user's own event (GNOSTR-RELAYSTATUS-FIX).

    The status-bar indicator owns recurring connection/sync errors; the
    failure card keeps genuine one-shot rejections (the user posted and a
    server said no). A failure is connection-shaped when no sync server
    answered at all (the sweep's 'no relay acknowledged' / an empty settle)
    or its own words say the link was down — deliberately the SAME bucket
    classify_rejection() already uses for the auto-retry round, so the
    routing decision can never drift from the retry behaviour.
    """
    return classify_rejection(message) == "timeout"


def subscribe_note(reason: str) -> str:
    """Plain-language status-bar note for a refused live subscription.

    A refused subscription is not the user's own action, so there is no
    Retry story here — the note says what the user might notice (missing
    content) or which server policy caused it. Buckets come from
    classify_rejection() so the wording tracks the client's own decision.
    """
    bucket = classify_rejection(reason)
    if bucket == "auth":
        return "Sign-in needed to read from this server"
    if bucket == "blocked":
        return "This server blocked the request"
    if bucket == "rate_limit":
        return "This server is busy — some content may be missing"
    if bucket == "not_allowed":
        return "This server does not accept that request"
    return BODY_SUBSCRIBE


def connect_error_text(exc) -> str:
    """Plain-language reason for a websocket connection failure.

    websocket-client hands back raw exceptions ('[Errno 111] Connection
    refused', 'ping/pong timed out', SSL errors). The status-bar popover is a
    summary surface, so it shows one plain phrase; the raw text stays in the
    Settings relay log.
    """
    s = str(exc or "").lower()
    if not s:
        return "Connection problem"
    if "ping/pong" in s:
        return "Stopped responding"
    if "refused" in s:
        return "Connection refused"
    if "getaddrinfo" in s or "name or service" in s or "nodename" in s:
        return "Server name could not be resolved"
    if "ssl" in s or "certificate" in s or "handshake" in s:
        return "Secure connection failed"
    if "timed out" in s or "timeout" in s:
        return "Connection timed out"
    if "lost" in s:
        return "Connection lost"
    return "Connection problem"


def short_server(url: str) -> str:
    """Shorten-only server name (doctrine rule 3).

    'wss://nos.lol' -> 'nos.lol', 'wss://relay.nostr.net/v2/' ->
    'relay.nostr.net'. A host is clipped to 24 chars with an ellipsis when it
    would blow the card width on a 360px phone; nothing is renamed, and an
    empty/blank url returns ''.
    """
    if not url:
        return ""
    host = url.strip()
    for scheme in ("wss://", "ws://", "https://", "http://"):
        if host.startswith(scheme):
            host = host[len(scheme):]
            break
    host = host.split("/", 1)[0].strip()
    if len(host) > 24:
        host = host[:23] + "…"
    return host


def publish_state(sent: int, total: int, accepted: bool) -> str:
    """Plain-language publish state (spec §2 'Saved to your device' /
    'Posted to 2 of 3 servers').

    The visible count is the FAN-OUT SEND count — how many sync servers the
    EVENT frame actually went to (client.publish() already logs exactly
    this). Details carries which of them acknowledged, so the sentence never
    claims an ack the client has not seen: accepted=True with sent=2/3 still
    reads 'Posted to 2 of 3 servers' (the third never answered).
    """
    if total <= 0:
        return STATE_SAVED
    if not accepted:
        return STATE_SAVED if sent <= 0 else f"Sent to {sent} of {total} servers — none accepted it yet"
    if sent >= total:
        if total == 1:
            return "Posted to your sync server"
        return f"Posted to {sent} of {total} servers"
    return f"Posted to {sent} of {total} servers"


def queue_state_line(count: int) -> str:
    """Device-queue state line appended to a failure card (spec §2).

    Honest only when the client really queued it: the caller reads
    client.device_queue_count(), which is the outbox table row count.
    """
    if count <= 0:
        return ""
    if count == 1:
        return "1 post waiting on this device"
    return f"{count} posts waiting on this device"


def failure_copy(label: str, message: str, *, queued: int = 0, kind: str = "publish") -> tuple:
    """Build (headline, body, queue_line) for one failure card.

    `label` is the client's own action label (Post / Follow / Like / Group
    post …) and is used ONLY to pick the noun — never as a prefix of a raw
    protocol message. `message` is the raw OK/CLOSED text: it is classified,
    never echoed. `queued` is the device-queue count at failure time.
    """
    if kind == "subscribe":
        headline = HEADLINE_UNREACHABLE
        body = BODY_SUBSCRIBE
    elif kind == "signer":
        headline = HEADLINE_SIGNER
        body = BODY_SIGNER
    else:
        bucket = classify_rejection(message)
        body = _bucket_body(bucket)
        # 'replaced' is a sibling of 'duplicate' for the user: the server
        # already holds this information (a newer version of it).
        already = bucket in ("duplicate", "replaced")
        headline = HEADLINE_ALREADY if already else HEADLINE_UNREACHABLE
    noun = (label or "Post").strip()
    if body == BODY_SAVED and noun and noun.lower() != "post":
        # 'Post saved to this device' is the spec sentence; other actions get
        # the same shape with their own noun, one sentence, no jargon.
        body = f"{noun} saved to this device"
    return headline, body, queue_state_line(queued)


def _bucket_body(bucket: str) -> str:
    return _BUCKET_BODIES.get(bucket, BODY_SAVED)


def details_lines(frames, limit: int = 12) -> list:
    """Raw frames for the Details drawer — the ONLY place a protocol frame is
    ever painted (doctrine). Lines are passed through untouched (power users
    keep the full text); the list is capped so a flapping relay cannot make
    the drawer unscrollable on a phone."""
    out = []
    for frame in frames or []:
        if frame is None:  # str(None) would paint a fake "None" frame
            continue
        line = str(frame).strip()
        if line:
            out.append(line)
    return out[-limit:]


def compose_lines(label, message, *, kind="publish", sent=0, total=0, queued=0):
    """Return (headline, body, state) — the exact strings the failure card
    paints (ui/failure_card.py renders them verbatim).

    Pure and testable without GTK. relay_url/reason deliberately never enter
    here: a server identifier is a DETAIL and belongs in details_lines()
    only (doctrine rule: the card says 'sync servers', never a hostname).
    Every returned non-empty line passes is_plain_sentence().
    """
    headline, body, queue_line = failure_copy(
        label, message, queued=queued, kind=kind
    )
    if kind == "publish":
        if queued > 0:
            # The honest, verifiable state first: the outbox row count.
            state = queue_line
        elif sent > 0 or total > 0:
            state = publish_state(sent, total, False)
        else:
            state = STATE_SAVED
    else:
        state = ""
    return headline, body, state


def is_plain_sentence(text: str) -> bool:
    """Doctrine guard used by tests: one sentence, no protocol vocabulary."""
    if not text:
        return False
    if text.count(".") > 1 or text.rstrip().endswith(".."):
        return False
    lowered = text.lower()
    for token in FORBIDDEN_TOKENS:
        if re.search(rf"\b{re.escape(token.lower())}\b", lowered):
            return False
    return True
