"""NIP-42 AUTH client helper (kind 22242) — spec nipw2026-1210-nip42-auth-v1.

Pure module (gi-free, same house split as goals.py): challenge parse/verify
+ AUTH event build. The connection-layer state machine lives in client.py's
NostrRelay; everything that must be unit-testable without GTK or a socket
lives here.

Normative contract (NIP-42 "Authenticating clients"):
 1. Relay sends ["NOTICE", "Challenge: <raw kind-22242 event JSON>"], or
    prefixes OK / CLOSE reasons with "auth-required: ".
 2. Client MUST verify the challenge: kind 22242, valid BIP-340 signature
    (only the relay holds the secret key of its own pubkey), tags contain
    ["relay", <wss url>] matching the connection and ["challenge", <token>].
 3. Client signs its own kind 22242 (content "", tags [["relay", same
    url], ["challenge", same token]]) and sends ["AUTH", <event JSON>] on
    the SAME connection.
 4. Challenge tokens are single-use; auth state is per relay PER
    CONNECTION (re-auth after reconnect).
 5. Phishing guards (spec §5): never AUTH to a relay whose known key
    (NIP-11 `pubkey`, when cached) differs from the challenge pubkey, and
    never reuse a challenge across relays (the challenge's relay tag must
    match THIS connection url).

Signing itself is NOT here: the unsigned event goes through the client's
_sign funnel (house rule — secp256k1 backend stays swappable).
"""

import json
import re
import time

AUTH_KIND = 22242  # NIP-42: AUTH challenges and responses share this kind
CHALLENGE_PREFIX = "Challenge: "  # NOTICE payload prefix (NIP-42)
AUTH_REQUIRED_PREFIX = "auth-required: "  # OK/CLOSE reason prefix (NIP-01/NIP-42)
RELAY_TAG = "relay"  # NIP-42 relay tag key (wire order: relay tag first)

_HEX64 = re.compile(r"\A[0-9a-f]{64}\Z")


def auth_required_reason(message):
    """Return the reason string when an OK/CLOSE message signals NIP-42
    auth is required (NIP-42: "auth-required: <reason>"), else None.

    Loose on containment (relays word this several ways) but the
    authoritative gate is the prefix — keep it recognizable for the
    relay_sentinel observation layer.
    """
    if not isinstance(message, str) or not message:
        return None
    low = message.lower()
    if low.startswith(AUTH_REQUIRED_PREFIX) or low == "auth-required":
        return message
    if "auth-required" in low or "auth required" in low:
        return message
    return None


def normalize_relay_url(url):
    """Comparison form of a relay url for relay-tag matching: scheme+host
    lowercased (schemes are case-insensitive per RFC 3986; hosts too),
    path kept but trailing slash stripped. wss://X/ == wss://x == wss://X."""
    if not url or not isinstance(url, str):
        return ""
    u = url.strip()
    if "://" in u:
        scheme, rest = u.split("://", 1)
        authority, sep, path = rest.partition("/")
        u = scheme.lower() + "://" + authority.lower() + sep + path
    return u.rstrip("/")


def challenge_text(challenge_event):
    """NOTICE payload text for a challenge event (the wire form a relay
    sends: 'Challenge: ' + raw event JSON). Symmetric helper to
    parse_challenge — used by fake relays in tests."""
    return CHALLENGE_PREFIX + json.dumps(challenge_event)


def _tag_values(event, key):
    """All values of tags[key] in a NIP-01 event, defensively."""
    out = []
    for t in event.get("tags") or []:
        if isinstance(t, list) and len(t) >= 2 and t[0] == key:
            out.append(t[1])
    return out


def parse_challenge(notice_text, relay_url, expected_pk=None):
    """Parse and verify a NIP-42 challenge carried in a NOTICE payload
    ('Challenge: <raw kind-22242 event JSON>'). Returns the verified
    challenge event or None — the MUSTs live in parse_challenge_event."""
    if not isinstance(notice_text, str) or not notice_text.startswith(CHALLENGE_PREFIX):
        return None
    try:
        event = json.loads(notice_text[len(CHALLENGE_PREFIX) :])
    except (ValueError, TypeError):
        return None
    return parse_challenge_event(event, relay_url, expected_pk=expected_pk)


def parse_challenge_event(event, relay_url, expected_pk=None):
    """Verify an already-parsed NIP-42 challenge event: the object a NOTICE
    carries after 'Challenge: ', and what an AUTH frame may carry (NIP-42:
    the relay may send the challenge event in an AUTH message).

    Returns the challenge event dict, or None when any MUST fails:
      - JSON object of kind 22242 with a hex64 pubkey
      - valid event signature: id recomputed + BIP-340 schnorr verify
        (NIP-42: "the client MUST... ensure that the signature is valid...
        only the relay (or somebody impersonating it) has the secret key")
      - a 'relay' tag matching the CONNECTION url (never a challenge
        minted for another relay — spec §5 cross-relay guard)
      - a non-empty 'challenge' tag
      - when expected_pk is given (the relay's own key from cached NIP-11),
        the challenge pubkey must equal it (spec §5 impersonation guard).
    """
    if not isinstance(event, dict):
        return None
    if event.get("kind") != AUTH_KIND:
        return None
    pk = event.get("pubkey")
    if not isinstance(pk, str) or not _HEX64.match(pk):
        return None
    if expected_pk and pk != expected_pk:
        return None
    wanted = normalize_relay_url(relay_url)
    if not wanted or not any(
        normalize_relay_url(v) == wanted for v in _tag_values(event, RELAY_TAG)
    ):
        return None
    if not any(v for v in _tag_values(event, "challenge")):
        return None
    # lazy import: keeps this module gi-free AND out of the package
    # partial-initialization window (zaps.request is gi-free too, but the
    # house init order only guarantees it after client.py has run).
    from .zaps.request import verify_event_sig

    if not verify_event_sig(event):
        return None
    return event


def challenge_token(challenge_event):
    """The challenge token from a verified challenge event (single-use per
    NIP-42), or None."""
    if not isinstance(challenge_event, dict):
        return None
    for v in _tag_values(challenge_event, "challenge"):
        if v:
            return v
    return None


def build_auth_event(challenge_event, relay_url, pubkey=None, created_at=None):
    """Unsigned kind-22242 AUTH response to a verified challenge.

    Returns None when the challenge's own relay tag does not match
    relay_url: a challenge is single-use AND single-relay, so its token is
    never replayed onto a different connection (spec §5). pubkey may be
    omitted — the client's _sign funnel fills it from my_pubkey; pass it
    explicitly for deterministic builders (test vectors).
    """
    token = challenge_token(challenge_event)
    if token is None:
        return None
    wanted = normalize_relay_url(relay_url)
    if not wanted or not any(
        normalize_relay_url(v) == wanted
        for v in _tag_values(challenge_event, RELAY_TAG)
    ):
        return None
    event = {}
    if pubkey:
        event["pubkey"] = pubkey
    event.update(
        {
            "created_at": created_at if created_at is not None else int(time.time()),
            "kind": AUTH_KIND,
            # NIP-42 wire order: relay tag first, then challenge tag.
            "tags": [[RELAY_TAG, relay_url], ["challenge", token]],
            "content": "",
        }
    )
    return event
