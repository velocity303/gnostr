"""Keyword Filter v1 preset data guards (spec docs/specs/keyword-filter-v1.md §3.4, §6.1, §10).

Tier-1, no GTK: the shipped preset wordlists, the presets.json manifest, the
fp-allowlist review record, and the mute-wizard-seen gschema key. The FP probe
(scripts/fp_probe.py) runs here over the shipped presets against the BUNDLED
corpus only (deterministic across machines); the >=100k-word publication gate
runs on curator machines via `python3 scripts/fp_probe.py --strict-corpus`.
"""

import hashlib
import json
import os
import re
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WL_DIR = os.path.join(REPO, "data", "wordlists")
GSCHEMA_PATH = os.path.join(REPO, "data", "tech.livingonlinux.gnostr.gschema.xml")

sys.path.insert(0, os.path.join(REPO, "scripts"))
import fp_probe  # noqa: E402

MANIFEST_PATH = os.path.join(WL_DIR, "presets.json")

# Spec §6.1 pins the exact plain-language strings shown in the wizard.
EXPECTED_DESCS = {
    "sexual-content-v1": (
        "Blocks posts with explicit sexual words. Teen-safety list; "
        "does not block nudity-free romance."
    ),
    "slurs-v1": (
        "Blocks hate slurs. Written words only — it cannot catch every insult."
    ),
}


def _manifest():
    with open(MANIFEST_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def _words(entry):
    with open(os.path.join(WL_DIR, entry["words_file"]), encoding="utf-8") as fh:
        return json.load(fh)


def test_manifest_shape_and_spec_strings():
    manifest = _manifest()
    assert isinstance(manifest, list) and manifest
    slugs = [e["slug"] for e in manifest]
    assert slugs == ["sexual-content-v1", "slurs-v1"]
    for entry in manifest:
        assert set(entry) == {
            "slug",
            "title",
            "plain_language_desc",
            "curator_pubkey_hex",
            "d",
            "words_file",
            "words_sha256",
        }, f"{entry.get('slug')}: manifest fields must match spec §6.1 exactly"
        # d-tag == slug (NIP-23 addressable set, spec §6.1)
        assert entry["d"] == entry["slug"]
        assert entry["words_file"] == entry["slug"] + ".json"
        assert entry["plain_language_desc"] == EXPECTED_DESCS[entry["slug"]]
        assert entry["title"]
        # Placeholder key until the ops card lands (data/wordlists/README.md);
        # must still be 64-hex so the step-3 publisher can sign without a
        # schema change.
        assert re.fullmatch(r"[0-9a-f]{64}", entry["curator_pubkey_hex"]), (
            "curator_pubkey_hex must be 64-hex (all-zero placeholder until the "
            "ops card sets the real curator key — see data/wordlists/README.md)"
        )


def test_v7_integrity_sha256():
    """V7: sha256(words_file bytes) == manifest words_sha256."""
    for entry in _manifest():
        path = os.path.join(WL_DIR, entry["words_file"])
        digest = hashlib.sha256(open(path, "rb").read()).hexdigest()
        assert digest == entry["words_sha256"], (
            f"{entry['slug']}: words_sha256 drifted from the shipped file — "
            "re-hash after any wordlist edit"
        )


def test_wordlists_sorted_lowercase_unique():
    for entry in _manifest():
        words = _words(entry)
        assert words, f"{entry['slug']}: empty wordlist"
        for w in words:
            assert isinstance(w, str) and w == w.strip() and w, "blank word"
            assert w == w.casefold(), f"{entry['slug']}: {w!r} not lowercase"
        assert len(words) == len(set(words)), f"{entry['slug']}: duplicates"
        assert words == sorted(words), f"{entry['slug']}: not sorted"


def test_curation_policy_min_length_or_anchored():
    """§3.4: every preset word is >=5 letters or carries a space anchor."""
    for entry in _manifest():
        for w in _words(entry):
            assert fp_probe.policy_ok(w), (
                f"{entry['slug']}: {w!r} violates §3.4 "
                "(needs >=5 letters or a space anchor)"
            )


def test_fp_probe_passes_on_bundled_corpus(monkeypatch):
    """CI guard: no shipped word has >=3 accidental substring hits in the
    bundled corpus once allowlisted families are subtracted. Deterministic:
    the system dict is excluded here; the publication gate adds it via
    --strict-corpus on curator machines (spec §10)."""
    monkeypatch.setattr(fp_probe, "DICT_DIRS", [])
    code, report = fp_probe.run_probe(WL_DIR)
    failures = [
        f"{r['preset']}:{r['word']} -> {r['accidental_hits'][:5]}"
        for r in report
        if not r["pass"]
    ]
    assert code == 0 and not failures, "FP probe failed:\n" + "\n".join(failures)


def test_allowlist_is_a_justified_review_record():
    path = os.path.join(WL_DIR, "fp-allowlist.json")
    with open(path, encoding="utf-8") as fh:
        allow = json.load(fh)
    preset_words = set()
    for entry in _manifest():
        preset_words.update(fp_probe.casefold(w) for w in _words(entry))
    for word, rec in allow.items():
        assert word in preset_words, f"allowlist key {word!r} is not a preset word"
        assert (
            isinstance(rec, dict) and rec.get("reason", "").strip()
        ), f"allowlist[{word!r}] needs a non-empty reason (review record)"
        assert rec["words"] == sorted(
            set(rec["words"])
        ), f"allowlist[{word!r}] words must be sorted+unique"
        for hit in rec["words"]:
            assert (
                word in hit and hit != word
            ), f"allowlist[{word!r}]: {hit!r} is not a substring hit of it"


def test_gschema_mute_wizard_seen_is_boolean_default_false():
    """House gschema contract guard (test_community_shield pattern): the
    wizard gate key exists as boolean defaulting FALSE (local-only state,
    spec §6.3 — never broadcast)."""
    xml = open(GSCHEMA_PATH, encoding="utf-8").read()
    m = re.search(r'<key name="mute-wizard-seen" type="b">(.*?)</key>', xml, re.S)
    assert m, "mute-wizard-seen must exist in the gschema as a boolean key"
    assert re.search(
        r"<default>\s*false\s*</default>", m.group(1)
    ), "mute-wizard-seen must default false — first-run shows the wizard"
