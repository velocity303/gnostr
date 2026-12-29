"""Curated keyword-filter presets (spec keyword-filter-v1 §6).

Shared by the first-run wizard (ui/onboarding.py) and Settings -> Content
filters (dialogs.py). The bundled manifest (data/wordlists/presets.json)
names each preset's curator key, d tag and word file; the file's sha256
must match the manifest or the preset is skipped (never half-trusted).

Local-first (§6.3): enabling a preset writes ONLY the local subscribed-set
store (record + coord + enabled toggle) and flips community-shield. This
module never publishes 10026 and never touches the client at all — the
signature takes a Database, which structurally proves the local-only
contract (a future publish would need the client, not the db).
"""

import hashlib
import json
import sys
from pathlib import Path

# B4 (spec §10): the word budget is own list ∪ enabled sets, counted as
# DISTINCT word values. Enabling a preset that would cross it is refused
# with a UI notice (the overlay tag cap in nip51 stays the hard ceiling).
WORD_CAP_B4 = 2000

# §3.4: short Latin words produce false positives ('ass' hides 'class').
# The UI warns once and requires a second confirm tap before adding.
SHORT_WORD_WARNING = "This may hide unrelated posts, e.g. 'ass' hides 'class'."


def wordlist_dir():
    """Locate the installed wordlists dir across runtimes.

    Order: GNOSTR_WORDLISTS_DIR (tests) -> flatpak pkgdatadir -> dev tree
    (repo checkout: src/gnostr/../../data/wordlists) -> sys.prefix install.
    """
    env = __import__("os").environ.get("GNOSTR_WORDLISTS_DIR")
    if env:
        return Path(env)
    candidates = [
        Path("/app/share/gnostr/wordlists"),
        Path(__file__).resolve().parents[2] / "data" / "wordlists",
        Path(sys.prefix) / "share" / "gnostr" / "wordlists",
    ]
    for c in candidates:
        if (c / "presets.json").is_file():
            return c
    return candidates[0]


def load_presets():
    """Manifest entries with words loaded and sha256-verified.

    A manifest entry whose word file is missing, unparseable, empty or
    hash-mismatched is skipped entirely — a corrupt list must never be
    half-applied. Each returned dict is the manifest entry plus
    'words' (sorted lowercase list) and 'word_count'.
    """
    d = wordlist_dir()
    try:
        manifest = json.loads((d / "presets.json").read_text(encoding="utf-8"))
    except Exception:
        return []
    out = []
    for entry in manifest if isinstance(manifest, list) else []:
        try:
            raw = (d / str(entry.get("words_file", ""))).read_bytes()
            words = json.loads(raw)
        except Exception:
            continue
        if hashlib.sha256(raw).hexdigest() != entry.get("words_sha256"):
            continue
        if not isinstance(words, list) or not words:
            continue
        q = dict(entry)
        q["words"] = sorted({str(w).strip().lower() for w in words if str(w).strip()})
        q["word_count"] = len(q["words"])
        if q["word_count"]:
            out.append(q)
    return out


def preset_coord(preset):
    """Kind-30029 coordinate of a preset (None when the curator key is
    malformed — a bad manifest entry must never reach the store)."""
    from gnostr import nip51

    try:
        return nip51.mute_set_coord(
            str(preset.get("curator_pubkey_hex", "")), str(preset.get("d", ""))
        )
    except Exception:
        return None


def preset_record(preset):
    """Subscribed-set store record for a preset (§6.3).

    id='' and created_at=0: the bundled file is a bootstrap, not an event.
    set_mute_set's newest-created_at-wins rule then lets a real curator
    30029 on the relay replace it automatically (migration step 4).
    """
    coord = preset_coord(preset)
    words = list(preset.get("words") or [])
    return {
        "list_id": coord,
        "coord": coord,
        "author": str(preset.get("curator_pubkey_hex", "")),
        "d": str(preset.get("d", "")),
        "title": str(preset.get("title") or preset.get("d") or ""),
        "id": "",
        "created_at": 0,
        "state": {"p": [], "word": words, "t": [], "e": []},
        "source": "preset",
    }


def word_union(db):
    """B4 meter: DISTINCT words across the own list ∪ enabled sets."""
    words = set(db.get_mute_state().get("word") or ())
    coords = db.get_subscribed_mute_sets()
    disabled = db.get_disabled_mute_sets()
    records = db.get_mute_sets()
    for c in coords:
        if c in disabled:
            continue
        rec = records.get(c)
        if rec:
            words |= set((rec.get("state") or {}).get("word") or ())
    return words


def preset_enabled(db, preset):
    coord = preset_coord(preset)
    if not coord:
        return False
    return coord in db.get_subscribed_mute_sets() and coord not in (
        db.get_disabled_mute_sets()
    )


def enable_preset(db, preset):
    """B4 gate, then local-first enable. Returns (ok, notice).

    Writes: preset record, subscribed coord, enabled toggle, and
    community-shield=true (the overlay flag the feed filter reads).
    Nothing is published (§6.3).
    """
    coord = preset_coord(preset)
    if not coord:
        return False, "This filter list is not usable (bad curator key)."
    if coord not in db.get_subscribed_mute_sets():
        current = word_union(db)
        added = set(preset.get("words") or ()) - current
        if len(current) + len(added) > WORD_CAP_B4:
            return False, (
                f"Word budget is {WORD_CAP_B4} words; this list would add "
                f"{len(added)} more. Remove some words or disable another "
                "list first."
            )
    db.set_mute_set(preset_record(preset))
    coords = db.get_subscribed_mute_sets()
    if coord not in coords:
        db.set_subscribed_mute_sets(coords + [coord])
    db.set_mute_set_enabled(coord, True)
    from gnostr import shield_settings

    shield_settings.shield_set("community-shield", True)
    return True, ""


def disable_preset(db, preset):
    """Disable a preset (record and subscription stay; the enabled toggle
    is what the overlay reads)."""
    coord = preset_coord(preset)
    if not coord:
        return False
    db.set_mute_set_enabled(coord, False)
    return True


def normalize_word(word):
    """§3.1 storage normalization: strip + lowercase (matching itself does
    word-boundary matching on the same normalization)."""
    return str(word or "").strip().lower()


def is_short_latin(word):
    """§3.4 heuristic: a short Latin token (<=4 chars) is a false-positive
    risk — 'ass' hides 'class'. Non-Latin scripts are exempt (the curated
    Arabic lists anchor their short words with prefixes instead)."""
    if not word or len(word) > 4:
        return False
    return all(ch.isascii() and (ch.isalnum() or ch in "-'") for ch in word)
