"""Machine-note classifier for the Global feed (FEED-FILTER).

Protocol chatter (swarm/gateway telemetry, zone_presence heartbeats) is
published as kind-1 notes whose ENTIRE content is a JSON blob. Those are
not human notes and pollute the Global feed; the DB flags them at
ingestion (events.machine_note) and the Global queries exclude them
behind the feed-hide-machine toggle (default ON).

Pure stdlib, no deps, no I/O — safe on the ingestion hot path (json.loads
only runs when the content starts with '{', sub-millisecond on heartbeat
payloads). Conservative by design: anything that carries a long human
text field stays visible (false negatives are cheap, false positives
silently hide real posts).
"""

import json

# Top-level keys that mark a payload as machine telemetry / protocol
# chatter. Two of these together is machine; one alone is too weak
# (a repost JSON carries exactly one: pubkey).
_MARKER_KEYS = frozenset(
    {
        "ttl",
        "ts",
        "metrics",
        "devicePk",
        "pubkey",
        "version",
        "serviceVersion",
        "hostPlatform",
        "releaseChannel",
        "schema",
        "protocol",
        # UX-STABILITY (Dec 2026 samples): presence pings and raw
        # NIP-44/47 envelopes published as plain kind-1 notes.
        "iv",
        "ct",
        "senderId",
        "msgStatus",
        "isTyping",
        # FEED-FILTER2 (Dec 2026 FuriPhone samples): bridge/telemetry
        # protocol JSON (TG_PING / SYNC_REQ heartbeats). Short protocol
        # keys no human note uses: tp=transport type, rm=room, rad=radius.
        "tp",
        "rm",
        "rad",
        # FEED-FILTER4 (Dec 2026 samples): Telegram-bridge SYNC_PACKET
        # envelope (fromId/fromAlias/roomCode/action/payload). Second
        # layer behind the SYNC_PACKET value signature: two of these
        # together never occur in a human note.
        "roomCode",
        "fromAlias",
    }
)

# Exact string values only machine protocols emit (bridge transport
# types / room names). Any top-level string value matching => machine,
# checked BEFORE the prose guard: a bridge message field can be long
# without making the note human.
# FEED-FILTER4: SYNC_PACKET = Telegram-bridge sync envelope
# ({action:"SYNC_PACKET", payload:{type:"msg", msg:{...}}} — the inner
# type is NESTED, so the v1 top-level string-type rule never fires, and
# the inner text is short human Arabic, so the prose guard never helps).
_MARKER_VALUES = frozenset({"TG_PING", "SYNC_REQ", "ZONE-PUBLIC", "SYNC_PACKET"})

# Exact key: value pairs that identify machine chatter (presence
# broadcasts: {"username": "...", "status": "online"}).
_MARKER_PAIRS = (("status", "online"),)

# Any string value longer than this reads as human prose (NIP-01 notes
# cap at 280 chars of text). One such value anywhere => human note, keep.
# UX-STABILITY (Dec 2026): prose means WORDS — a long spaceless string is
# an encoded blob (enc:v2:gcm:..., base64 ciphertext), not a paragraph.
# The old length-only guard let encrypted-app telemetry self-classify as
# human by stuffing ciphertext into a `content` field (396-char value on
# a `type`-keyed presence payload).
_PROSE_LEN = 280

# Encoded-blob rule for non-JSON content: machine payloads are base64/hex
# ciphertext; humans write words. A note this long with (almost) no
# whitespace and a pure base64/hex alphabet is not a human note. No human
# posts 1 KB of spaceless base64 as a kind-1 note.
_ENCODED_MIN_LEN = 1000
_ENCODED_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=-_"
)


def _is_encoded_blob(text):
    body = text.strip()
    if len(body) < _ENCODED_MIN_LEN:
        return False
    if sum(1 for c in body if c.isspace()) > len(body) * 0.01:
        return False
    return sum(1 for c in body if c in _ENCODED_CHARS) >= len(body) * 0.95


# FEED-FILTER2 (Dec 2026 FuriPhone samples): the 1000-char floor let a
# 992-char base64 payload and a 128-char one leak into Global. A note of
# 64+ chars with ZERO whitespace, a (near-)pure base64 alphabet, and a
# mix of letters AND digits is an encoded payload, not a human note.
# The letter+digit requirement is the "bare word" guard: repeated words
# ("a" * 999, "ab" * 40) carry no digits and stay human; URL-only posts
# are excluded by the scheme guard (and URL punctuation fails the
# alphabet test anyway).
_SHORT_BLOB_MIN_LEN = 64
_SCHEME_PREFIXES = (
    "http:",
    "https:",
    "ftp:",
    "ftps:",
    "magnet:",
    "nostr:",
    "mailto:",
)

# Bare hex ids (relay/event ids pasted as notes): pure hex of 32+ chars
# is machine chatter. Same bare-word guard as the blob rule (digits AND
# a-f letters must both appear).
_HEX_ID_MIN_LEN = 32
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
_HEX_LETTERS = frozenset("abcdefABCDEF")


def _is_short_encoded_blob(body):
    if len(body) < _SHORT_BLOB_MIN_LEN:
        return False
    if any(c.isspace() for c in body):
        return False
    if "://" in body or body.lower().startswith(_SCHEME_PREFIXES):
        return False
    # FEED-FILTER3 (Dec 2026): schemeless URLs (livingonlinux.tech/posts/
    # 2026/12/...) pass the scheme guard and the alphabet test — the dot is
    # their only non-base64 char and slashes/hyphens ARE base64 chars. A
    # body containing '.' is a domain/path, never an encoded blob: base64
    # and hex alphabets have no dot (all known machine samples are
    # dot-free; JSON payloads fail this rule anyway).
    if "." in body:
        return False
    if sum(1 for c in body if c in _ENCODED_CHARS) < len(body) * 0.95:
        return False
    return any(c.isdigit() for c in body) and any(c.isalpha() for c in body)


def _is_hex_id(body):
    if len(body) < _HEX_ID_MIN_LEN:
        return False
    if not all(c in _HEX_CHARS for c in body):
        return False
    return any(c.isdigit() for c in body) and any(c in _HEX_LETTERS for c in body)


def _has_marker_value(data):
    """True when a top-level value matches a machine-only signature."""
    if any(isinstance(v, str) and v in _MARKER_VALUES for v in data.values()):
        return True
    return any(data.get(key) == value for key, value in _MARKER_PAIRS)


# FEED-FILTER4 (Dec 2026 samples): WhatsApp-style JWK handshake published
# as a kind-1 note: {"k":"h","from":"+201...","pub":{JWK},"name":...}.
# Two protocol VALUE signatures, each machine-only:
#  - JWK fingerprint: crv + kty + key_ops together in one dict (at any
#    depth) — nobody posts a JSON Web Key as a note;
#  - handshake short-code k:"h", trusted ONLY beside a from/pub key (a
#    bare {"k":"h"} is too generic to flag on its own).
# A phone-number signature was deliberately NOT added: the raw capture
# carries a FULL E.164 number in "from" (the **** masking seen in
# captures is a display-redaction artifact), and humans write full
# phone numbers in notes — no safe regex there. The two signatures
# above already fire on every handshake sample.
_JWK_KEYS = frozenset({"crv", "kty", "key_ops"})


def _has_jwk(obj):
    """True when obj or any nested dict is a JWK (crv+kty+key_ops together)."""
    if isinstance(obj, dict):
        if _JWK_KEYS <= obj.keys():
            return True
        return any(_has_jwk(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_jwk(v) for v in obj)
    return False


def _is_jwk_handshake(data):
    if _has_jwk(data):
        return True
    return data.get("k") == "h" and ("from" in data or "pub" in data)


# FEED-FILTER5 (Dec 2026 samples): the Druns chat bridge publishes its
# encrypted DMs as PUBLIC kind-1 notes: {"t":"druns_v3/<net>/chat/dm/
# <uid_a>/<uid_b>", "b":"<stringified JWE>"} where the inner JSON carries
# {e, f, t, iv, c, pk:{kty,crv,x,y}}. The inner JSON is a STRING value, so
# every existing structural rule (marker keys, JWK handshake — the inner
# pk lacks key_ops) is blind to it, and the spaceless ciphertext keeps the
# prose guard off. Signature: a top-level string value that parses to a
# dict holding BOTH 'iv' and 'c' (init vector + ciphertext = JWE
# envelope). No human note embeds a stringified JWE.
def _has_nested_jwe(data):
    for v in data.values():
        if isinstance(v, str) and v.strip().startswith("{"):
            try:
                inner = json.loads(v)
            except (ValueError, TypeError):
                continue
            if isinstance(inner, dict) and "iv" in inner and "c" in inner:
                return True
    return False


def _has_long_text(value):
    """True when any string inside a JSON value exceeds _PROSE_LEN."""
    if isinstance(value, str):
        return len(value) > _PROSE_LEN and " " in value
    if isinstance(value, dict):
        return any(_has_long_text(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_long_text(v) for v in value)
    return False


def is_machine_note(content):
    """True when a kind-1 note's content is machine-generated JSON.

    ALL must hold: the stripped content parses via json.loads to a dict;
    it has a string 'type' key OR >= 2 machine-marker keys; and no string
    value (at any depth) is longer than 280 chars — a long prose field
    means a human wrote it for humans (longform JSON, repost with
    commentary), so the note stays.
    """
    if not isinstance(content, str):
        return False
    text = content.strip()
    if _is_encoded_blob(text):
        return True
    if _is_short_encoded_blob(text) or _is_hex_id(text):
        return True
    if not text.startswith("{"):
        return False
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return False
    if not isinstance(data, dict):
        return False
    # FEED-FILTER2 strong signatures (bridge TG_PING/SYNC_REQ payloads,
    # presence pings {"ty":"p","t":""}, status broadcasts) run BEFORE
    # the prose guard: a protocol message field can be long without
    # making the note human. FEED-FILTER4 adds the SYNC_PACKET value
    # signature (via _MARKER_VALUES) and the JWK handshake signatures.
    if _has_marker_value(data):
        return True
    if _is_jwk_handshake(data):
        return True
    if _has_nested_jwe(data):
        return True
    if data.get("ty") == "p" and not data.get("t"):
        return True
    if any(_has_long_text(v) for v in data.values()):
        return False
    if isinstance(data.get("type"), str):
        return True
    return len(_MARKER_KEYS.intersection(data)) >= 2
