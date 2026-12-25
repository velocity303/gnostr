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
    }
)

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
    if not text.startswith("{"):
        return False
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return False
    if not isinstance(data, dict):
        return False
    if any(_has_long_text(v) for v in data.values()):
        return False
    if isinstance(data.get("type"), str):
        return True
    return len(_MARKER_KEYS.intersection(data)) >= 2
