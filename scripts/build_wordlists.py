#!/usr/bin/env python3
"""Build preset wordlists from the pinned upstream (spec curator-key-ops-v1 §1/§2).

Usage:
    python3 scripts/build_wordlists.py --upstream <en.json> \
        [--local-additions <file>] [--manifest <presets.json>] --out <dir>

Input: dsojevic/profanity-list ``en.json`` — a JSON list of entries
``{id, match, severity 1-4, tags[], allow_partial?, exceptions?}``.

§1 preset mapping (severity >= 2 only):
    slurs-v1          <- tags racial | lgbtq | religious
    sexual-content-v1 <- tag  sexual
    shock-content-v1  <- tags shock  | general

Gates on every word (§1/§3.4): normalize (strip + lowercase), length rule
(>= 5 letters unless a multi-word phrase — same semantics as
keyword_presets.normalize_word / is_short_latin via the §3.4 rule), dedupe,
sort. Entries with ``allow_partial: false`` or non-empty ``exceptions`` are
DROPPED with a printed reason — never silently. Pipe-separated ``match``
alternatives expand into separate words; ``*`` elongation patterns collapse to
the canonical ``id`` form. Per-preset and overall word unions must stay within
WORD_CAP_B4 or the build fails.

Output into ``--out``: the three ``<slug>.json`` sorted arrays plus a
``presets.json`` build manifest = repo manifest metadata + ``words_sha256``
of the written files (the repo manifest itself is metadata-only; §7).

This is a BUILD-TIME tool (flatpak module / ``make wordlists``). It is never
run in CI and its real-word output never enters the git tree.
"""

import argparse
import hashlib
import json
import sys
from pathlib import Path

# §1 mapping: preset slug -> upstream tags that feed it (severity >= 2).
PRESET_TAGS = {
    "sexual-content-v1": {"sexual"},
    "slurs-v1": {"racial", "lgbtq", "religious"},
    "shock-content-v1": {"shock", "general"},
}
PRESET_ORDER = ["sexual-content-v1", "slurs-v1", "shock-content-v1"]
MIN_SEVERITY = 2

# Keep in sync with src/gnostr/keyword_presets.py WORD_CAP_B4 (spec §10 B4).
WORD_CAP_B4 = 2000

# Metadata fallback when no repo manifest is available (e.g. the flatpak
# module only ships this script). Must match data/wordlists/presets.json.
FALLBACK_MANIFEST = [
    {
        "slug": "sexual-content-v1",
        "title": "Sexual content",
        "plain_language_desc": (
            "Blocks posts with explicit sexual words. Teen-safety list; "
            "does not block nudity-free romance."
        ),
        "curator_pubkey_hex": "0" * 64,
        "d": "sexual-content-v1",
        "words_file": "sexual-content-v1.json",
    },
    {
        "slug": "slurs-v1",
        "title": "Hate slurs",
        "plain_language_desc": (
            "Blocks hate slurs. Written words only — it cannot catch every insult."
        ),
        "curator_pubkey_hex": "0" * 64,
        "d": "slurs-v1",
        "words_file": "slurs-v1.json",
    },
    {
        "slug": "shock-content-v1",
        "title": "Shock content",
        "plain_language_desc": (
            "Blocks other strong profanity that is not a slur or sexual. "
            "Off by default; most people leave this off."
        ),
        "curator_pubkey_hex": "0" * 64,
        "d": "shock-content-v1",
        "words_file": "shock-content-v1.json",
    },
]

REPO_ROOT = Path(__file__).resolve().parents[1]


class CapError(Exception):
    """A per-preset or overall word union exceeded WORD_CAP_B4."""


def normalize(word):
    """§3.1 storage normalization (same as keyword_presets.normalize_word)."""
    return str(word or "").strip().lower()


def letter_count(word):
    return sum(1 for ch in word if ch.isalpha())


def passes_length_rule(word):
    """§3.4: >= 5 letters, or a multi-word phrase (space anchor). Mirrors
    keyword_presets.is_short_latin semantics: a short Latin token hides
    unrelated posts ('ass' hides 'class'); non-Latin short tokens are exempt
    upstream because upstream words are Latin."""
    if not word:
        return False
    if " " in word:
        return True
    return letter_count(word) >= 5


def expand_entry(entry):
    """match alternatives -> candidate words (§1). Pipe-separated alternatives
    expand into separate words; a '*' elongation pattern collapses to the
    canonical ``id`` form (the pattern itself is not a word)."""
    out = []
    for alt in str(entry.get("match", "")).split("|"):
        alt = normalize(alt)
        if not alt:
            continue
        if "*" in alt:
            out.append(normalize(entry.get("id", "")))
        else:
            out.append(alt)
    return [w for w in out if w]


def build(upstream, local_additions=None):
    """Map + gate the upstream entries.

    Returns (words_by_preset, drops, union_size). Raises CapError when a
    per-preset or overall union exceeds WORD_CAP_B4.
    """
    drops = []
    words = {slug: set() for slug in PRESET_ORDER}
    below_severity = 0
    for entry in upstream:
        eid = str(entry.get("id", "?"))
        if entry.get("allow_partial") is False:
            drops.append(
                f"[allow_partial] {eid}: allow_partial=false cannot be "
                "honored by substring matching"
            )
            continue
        if entry.get("exceptions"):
            drops.append(
                f"[exceptions] {eid}: {len(entry['exceptions'])} exception "
                "pattern(s) cannot be honored by substring matching"
            )
            continue
        if entry.get("severity", 0) < MIN_SEVERITY:
            below_severity += 1
            continue
        tags = set(entry.get("tags") or [])
        targets = [slug for slug in PRESET_ORDER if tags & PRESET_TAGS[slug]]
        if not targets:
            continue
        for word in expand_entry(entry):
            if not passes_length_rule(word):
                drops.append(
                    f"[length] {eid}: '{word}' has {letter_count(word)} "
                    "letters (< 5) and no space anchor"
                )
                continue
            for slug in targets:
                words[slug].add(word)
    if local_additions is not None:
        if isinstance(local_additions, list):
            # A bare list is LoL shock-word curation (the only list the
            # curator adds by hand; slurs/sexual come from upstream).
            local_additions = {"shock-content-v1": local_additions}
        for slug, extra in local_additions.items():
            if slug not in words:
                raise ValueError(f"local-additions: unknown preset slug {slug!r}")
            for raw in extra:
                word = normalize(raw)
                if not word:
                    continue
                if not passes_length_rule(word):
                    drops.append(
                        f"[length] local-additions/{slug}: '{word}' fails "
                        "the §3.4 length rule"
                    )
                    continue
                words[slug].add(word)
    result = {slug: sorted(ws) for slug, ws in words.items()}
    union = set().union(*result.values()) if result else set()
    for slug in PRESET_ORDER:
        if len(result[slug]) > WORD_CAP_B4:
            raise CapError(
                f"{slug}: {len(result[slug])} words exceeds WORD_CAP_B4={WORD_CAP_B4}"
            )
    if len(union) > WORD_CAP_B4:
        raise CapError(
            f"overall word union {len(union)} exceeds WORD_CAP_B4={WORD_CAP_B4}"
        )
    return result, drops, len(union), below_severity


def load_manifest(path):
    """Repo manifest metadata (words_sha256 stripped; §7). Falls back to the
    built-in metadata when the file is absent."""
    try:
        entries = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        entries = []
    by_slug = {}
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and entry.get("slug"):
            meta = {k: v for k, v in entry.items() if k != "words_sha256"}
            by_slug[str(entry["slug"])] = meta
    out = []
    for fallback in FALLBACK_MANIFEST:
        meta = dict(by_slug.get(fallback["slug"], {}))
        merged = dict(fallback)
        merged.update(meta)
        out.append(merged)
    return out


def write_outputs(out_dir, words_by_preset, manifest):
    """Write the three word files + the build manifest (with words_sha256)."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    hashes = {}
    for slug in PRESET_ORDER:
        payload = (
            json.dumps(words_by_preset[slug], indent=1, ensure_ascii=False) + "\n"
        ).encode("utf-8")
        (out / f"{slug}.json").write_bytes(payload)
        hashes[slug] = hashlib.sha256(payload).hexdigest()
    manifest_out = []
    for entry in manifest:
        q = {
            k: entry[k]
            for k in (
                "slug",
                "title",
                "plain_language_desc",
                "curator_pubkey_hex",
                "d",
                "words_file",
            )
            if k in entry
        }
        q["words_sha256"] = hashes.get(str(entry.get("slug")), "")
        manifest_out.append(q)
    (out / "presets.json").write_text(
        json.dumps(manifest_out, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return hashes


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--upstream", required=True, help="pinned upstream en.json")
    ap.add_argument("--local-additions", help="JSON: {slug: [words]} or [words]")
    ap.add_argument("--out", required=True, help="output directory")
    ap.add_argument(
        "--manifest",
        default=str(REPO_ROOT / "data" / "wordlists" / "presets.json"),
        help="metadata manifest source (default: repo data/wordlists/presets.json)",
    )
    ap.add_argument(
        "--pin",
        default=str(REPO_ROOT / "data" / "wordlists" / "upstream-pin.json"),
        help="upstream-pin.json used to verify the upstream sha256",
    )
    ap.add_argument(
        "--skip-pin-check",
        action="store_true",
        help="skip the upstream-pin.json sha256 check",
    )
    args = ap.parse_args(argv)

    try:
        raw = Path(args.upstream).read_bytes()
        upstream = json.loads(raw)
    except Exception as exc:
        print(f"FATAL: cannot read upstream {args.upstream}: {exc}", file=sys.stderr)
        return 2
    if not isinstance(upstream, list):
        print("FATAL: upstream en.json must be a JSON list", file=sys.stderr)
        return 2
    if not args.skip_pin_check:
        try:
            pin = json.loads(Path(args.pin).read_text(encoding="utf-8"))
        except Exception:
            pin = None
        if pin and pin.get("sha256"):
            got = hashlib.sha256(raw).hexdigest()
            if got != pin["sha256"]:
                print(
                    f"FATAL: upstream sha256 {got} does not match "
                    f"upstream-pin.json ({pin['sha256']}) — re-pin first",
                    file=sys.stderr,
                )
                return 2
    local_additions = None
    if args.local_additions:
        try:
            local_additions = json.loads(
                Path(args.local_additions).read_text(encoding="utf-8")
            )
        except Exception as exc:
            print(f"FATAL: cannot read local-additions: {exc}", file=sys.stderr)
            return 2

    try:
        words_by_preset, drops, union, below_severity = build(upstream, local_additions)
    except (CapError, ValueError) as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        return 1

    hashes = write_outputs(args.out, words_by_preset, load_manifest(args.manifest))

    print(f"build_wordlists: upstream {len(upstream)} entries")
    for slug in PRESET_ORDER:
        print(f"  {slug}: {len(words_by_preset[slug])} words")
    print(f"  below severity {MIN_SEVERITY} (skipped): {below_severity} entries")
    print(f"drops ({len(drops)}):")
    for line in drops:
        print(f"  {line}")
    print(f"word union: {union} vs WORD_CAP_B4 {WORD_CAP_B4} (OK)")
    for slug in PRESET_ORDER:
        print(f"  sha256 {slug}: {hashes[slug]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
