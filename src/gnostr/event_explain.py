"""Local verification for the "Explain this event" inspector (GNOSTR-EVI).

Pure compute, no network, no GTK: recompute the event id with SHA-256
(nostr_utils.serialize_event — the canonical NIP-01 serialization), verify
the BIP-340 signature via the existing verify_event_sig (the same check the
zap lines run), and decode kind/tags through the vocabulary layer.

Copy follows the failure_copy doctrine: the verdict sentence is plain human
language (no protocol jargon); the protocol detail (hex ids, kind numbers,
tag letters, raw JSON) rides behind the Details drawer in the dialog.
"""

import json
from datetime import datetime

from . import vocab
from .nostr_utils import compute_event_id, hex_to_npub
from .zaps.request import verify_event_sig

VERDICT_OK = "ok"
VERDICT_BAD_ID = "bad_id"
VERDICT_BAD_SIG = "bad_sig"
VERDICT_MALFORMED = "malformed"

# Plain-language verdicts, one terminal period each (failure_copy.is_plain_sentence
# holds them to the house sentence shape).
VERDICT_SENTENCE = {
    VERDICT_OK: "This post checks out — its contents match its id, and the author confirmed it.",
    VERDICT_BAD_ID: "This post was changed — its id no longer matches its contents.",
    VERDICT_BAD_SIG: "This post was not confirmed by its author — its contents may have been rewritten.",
    VERDICT_MALFORMED: "This post could not be checked — its stored record is incomplete.",
}

_HEX_FIELD_LEN = {"pubkey": 32, "id": 32, "sig": 64}


def _hex_ok(value, length):
    if not isinstance(value, str):
        return False
    try:
        raw = bytes.fromhex(value)
    except ValueError:
        return False
    return len(raw) == length


def _tags_ok(tags):
    return isinstance(tags, list) and all(
        isinstance(t, list) and t and isinstance(t[0], str) for t in tags
    )


def explain_event(event):
    """Explain one event for the inspector dialog. Never raises.

    `event` is the stored record (id, pubkey, created_at, kind, tags, content,
    sig) — exactly what Database.get_event_by_id returns. Returns:
      verdict    VERDICT_OK | VERDICT_BAD_ID | VERDICT_BAD_SIG | VERDICT_MALFORMED
      sentence   plain-language verdict (failure-copy doctrine shape)
      id_ok      stored id == recomputed SHA-256 id
      sig_ok     the existing BIP-340 check (verify_event_sig) on the stored event
      kind / kind_label   numeric kind + vocab-decoded display name
      npub   signer key as npub (NIP-19), "" if malformed
      created_at_local   created_at rendered in the viewer's local timezone
      tag_summary  vocab-decoded "Related post ×2, Author mention ×1" style summary
      tag_decoded  vocab-decoded rows [(label, short-target), ...] for the drawer
      id_recomputed / raw_json   technical rows for the Details drawer
    """
    result = {
        "verdict": VERDICT_MALFORMED,
        "sentence": VERDICT_SENTENCE[VERDICT_MALFORMED],
        "id_ok": False,
        "sig_ok": False,
        "kind": None,
        "kind_label": "",
        "npub": "",
        "created_at_local": "",
        "tag_summary": "",
        "tag_decoded": [],
        "id_recomputed": "",
        "raw_json": "",
    }
    if not isinstance(event, dict):
        return result
    try:
        created_at = int(event.get("created_at"))
        kind = int(event.get("kind"))
    except (TypeError, ValueError):
        return result
    tags = event.get("tags")
    if (
        not _hex_ok(event.get("pubkey"), 32)
        or not _hex_ok(event.get("id"), 32)
        or not _tags_ok(tags)
        or not isinstance(event.get("content"), str)
    ):
        return result

    canonical = {
        "pubkey": event["pubkey"],
        "created_at": created_at,
        "kind": kind,
        "tags": tags,
        "content": event["content"],
    }
    recomputed = compute_event_id(canonical)
    result["id_recomputed"] = recomputed
    result["id_ok"] = recomputed == event["id"]

    # Signature verdict goes through the existing canonical check (the zap
    # lines use the same function): it only verifies when the stored id also
    # matches, which is the point — a tampered event must fail.
    try:
        result["sig_ok"] = bool(
            _hex_ok(event.get("sig"), 64) and verify_event_sig(event)
        )
    except Exception:
        result["sig_ok"] = False

    if result["id_ok"] and result["sig_ok"]:
        verdict = VERDICT_OK
    elif not result["id_ok"]:
        verdict = VERDICT_BAD_ID
    else:
        verdict = VERDICT_BAD_SIG

    result["verdict"] = verdict
    result["sentence"] = VERDICT_SENTENCE[verdict]
    result["kind"] = kind
    result["kind_label"] = vocab.kind_name(kind)
    result["npub"] = hex_to_npub(event["pubkey"]) or ""
    try:
        result["created_at_local"] = (
            datetime.fromtimestamp(created_at)
            .astimezone()
            .strftime("%Y-%m-%d %H:%M %Z")
        )
    except (OverflowError, OSError, ValueError):
        result["created_at_local"] = str(created_at)
    counts = []
    for t in tags:
        label = vocab.tag_label(t[0])
        for entry in counts:
            if entry[0] == label:
                entry[1] += 1
                break
        else:
            counts.append([label, 1])
    result["tag_summary"] = (
        ", ".join(f"{label} ×{n}" for label, n in counts) if counts else "None"
    )
    # Drawer rows: decoded label + the target it points at (short hex so the
    # row stays one line; the full value is in the raw JSON below).
    decoded = []
    for t in tags:
        target = t[1][:16] + ("…" if len(t[1]) > 16 else "") if len(t) > 1 else ""
        decoded.append((vocab.tag_label(t[0]), target))
    result["tag_decoded"] = decoded
    result["raw_json"] = json.dumps(event, indent=2, ensure_ascii=False)
    return result
