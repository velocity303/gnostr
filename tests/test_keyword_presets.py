"""Keyword Filter preset data guards (spec keyword-filter-v1 §3.4/§6.1/§10 +
curator-key-ops-v1 §7).

Tier-1, no GTK. The committed manifest (data/wordlists/presets.json) is
METADATA-ONLY — the word files are generated at build time and never live in
the git tree (§7), so every word-level check here runs against SYNTHETIC
fixtures (fake words only; no real profanity in tests). The FP probe
(scripts/fp_probe.py) runs here over a synthetic tree against the BUNDLED
corpus only (deterministic across machines); the >=100k-word publication
gate runs on curator machines via `python3 scripts/fp_probe.py --strict-corpus`.
"""

import hashlib
import json
import os
import re
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WL_DIR = os.path.join(REPO, "data", "wordlists")
GSCHEMA_PATH = os.path.join(REPO, "data", "tech.livingonlinux.gnostr.gschema.xml")

sys.path.insert(0, os.path.join(REPO, "scripts"))
import fp_probe  # noqa: E402

MANIFEST_PATH = os.path.join(WL_DIR, "presets.json")

# Spec §6.1 pins the exact plain-language strings shown in Settings.
EXPECTED_DESCS = {
    "sexual-content-v1": (
        "Blocks posts with explicit sexual words. Teen-safety list; "
        "does not block nudity-free romance."
    ),
    "slurs-v1": (
        "Blocks hate slurs. Written words only — it cannot catch every insult."
    ),
    "shock-content-v1": (
        "Blocks other strong profanity that is not a slur or sexual. "
        "Off by default; most people leave this off."
    ),
}

# Synthetic fixture words — fake by construction (§7: no real profanity in
# tests). All pass the §3.4 length rule and have zero corpus substring hits.
FAKE_WORDS = {
    "slurs-v1": ["fakebadword", "fake slur phrase", "naughtyfake"],
    "sexual-content-v1": ["fakebadword", "sillyfakegibberish"],
    "shock-content-v1": ["shockfakegibberish"],
}


def _manifest():
    with open(MANIFEST_PATH, encoding="utf-8") as fh:
        return json.load(fh)


@pytest.fixture
def fake_wordlists(tmp_path, monkeypatch):
    """Synthetic preset tree (manifest WITH hashes + generated word files),
    pointed at via GNOSTR_WORDLISTS_DIR so keyword_presets loads it."""
    from gnostr import keyword_presets as kp

    manifest = []
    for slug, words in FAKE_WORDS.items():
        payload = json.dumps(sorted(set(words)), indent=1, ensure_ascii=False).encode()
        (tmp_path / f"{slug}.json").write_bytes(payload)
        manifest.append(
            {
                "slug": slug,
                "title": slug.replace("-", " ").title(),
                "plain_language_desc": "Synthetic test list.",
                "curator_pubkey_hex": "0" * 64,
                "d": slug,
                "words_file": f"{slug}.json",
                "words_sha256": hashlib.sha256(payload).hexdigest(),
            }
        )
    (tmp_path / "presets.json").write_text(json.dumps(manifest))
    monkeypatch.setenv("GNOSTR_WORDLISTS_DIR", str(tmp_path))
    return tmp_path


# ---------------------------------------------------------------------------
# Committed manifest: metadata-only (§7)
# ---------------------------------------------------------------------------


def test_manifest_shape_and_spec_strings():
    manifest = _manifest()
    assert isinstance(manifest, list) and manifest
    slugs = [e["slug"] for e in manifest]
    assert slugs == ["sexual-content-v1", "slurs-v1", "shock-content-v1"]
    for entry in manifest:
        # §7: the committed manifest is metadata-only — NO words_sha256.
        assert set(entry) == {
            "slug",
            "title",
            "plain_language_desc",
            "curator_pubkey_hex",
            "d",
            "words_file",
        }, f"{entry.get('slug')}: committed manifest fields must match §7 exactly"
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


def test_word_files_not_in_git_tree():
    """§7: no offensive words in the repo — the generated word files must be
    absent from the working tree and gitignored."""
    import subprocess

    for slug in FAKE_WORDS:
        assert not os.path.exists(
            os.path.join(WL_DIR, f"{slug}.json")
        ), f"{slug}.json must not be committed (generated at build time, §7)"
    r = subprocess.run(
        ["git", "check-ignore", "-q", os.path.join(WL_DIR, "slurs-v1.json")],
        cwd=REPO,
    )
    assert r.returncode == 0, "data/wordlists/*-v1.json must be gitignored"


def test_upstream_pin_shape():
    with open(os.path.join(WL_DIR, "upstream-pin.json"), encoding="utf-8") as fh:
        pin = json.load(fh)
    assert pin["repo"] == "dsojevic/profanity-list"
    assert pin["file"] == "en.json"
    assert re.fullmatch(r"[0-9a-f]{40}", pin["commit"])
    assert re.fullmatch(r"[0-9a-f]{64}", pin["sha256"])
    assert pin["fetched"]


# ---------------------------------------------------------------------------
# Loader semantics (synthetic fixtures)
# ---------------------------------------------------------------------------


def test_load_presets_verifies_hashes(fake_wordlists):
    from gnostr import keyword_presets as kp

    presets = kp.load_presets()
    assert [p["d"] for p in presets] == list(FAKE_WORDS)
    for p in presets:
        assert p["words"] == sorted(set(FAKE_WORDS[p["d"]]))
        assert p["word_count"] == len(p["words"])


def test_hash_mismatch_fails_closed(fake_wordlists):
    from gnostr import keyword_presets as kp

    (fake_wordlists / "slurs-v1.json").write_text('["tamperedword"]')
    loaded = {p["d"] for p in kp.load_presets()}
    assert "slurs-v1" not in loaded
    assert "sexual-content-v1" in loaded  # only the bad entry is skipped


def test_missing_word_file_skips(fake_wordlists):
    from gnostr import keyword_presets as kp

    (fake_wordlists / "slurs-v1.json").unlink()
    loaded = {p["d"] for p in kp.load_presets()}
    assert "slurs-v1" not in loaded


def test_unpinned_entry_valid_when_file_exists(fake_wordlists):
    """§7: the committed repo manifest carries no words_sha256 — an entry
    without a hash is unpinned-but-valid when its file exists."""
    from gnostr import keyword_presets as kp

    manifest_path = fake_wordlists / "presets.json"
    manifest = json.loads(manifest_path.read_text())
    for entry in manifest:
        entry.pop("words_sha256")
    manifest_path.write_text(json.dumps(manifest))
    presets = kp.load_presets()
    assert [p["d"] for p in presets] == list(FAKE_WORDS)


def test_empty_wordlist_skips(fake_wordlists):
    from gnostr import keyword_presets as kp

    path = fake_wordlists / "slurs-v1.json"
    payload = b"[]"
    path.write_bytes(payload)
    manifest_path = fake_wordlists / "presets.json"
    manifest = json.loads(manifest_path.read_text())
    for entry in manifest:
        if entry["slug"] == "slurs-v1":
            entry["words_sha256"] = hashlib.sha256(payload).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    loaded = {p["d"] for p in kp.load_presets()}
    assert "slurs-v1" not in loaded


# ---------------------------------------------------------------------------
# FP probe + allowlist review record (synthetic words)
# ---------------------------------------------------------------------------


def test_fp_probe_passes_on_synthetic_presets(fake_wordlists, monkeypatch):
    """CI guard pattern: the probe runs over a preset tree with zero
    accidental hits. Deterministic: the system dict is excluded here; the
    publication gate adds it via --strict-corpus on curator machines (§10)."""
    monkeypatch.setattr(fp_probe, "DICT_DIRS", [])
    code, report = fp_probe.run_probe(str(fake_wordlists))
    failures = [
        f"{r['preset']}:{r['word']} -> {r['accidental_hits'][:5]}"
        for r in report
        if not r["pass"]
    ]
    assert code == 0 and not failures, "FP probe failed:\n" + "\n".join(failures)


def test_allowlist_is_a_justified_review_record():
    """Structural review-record guard. The old 'key must be a preset word'
    check is gone with §7: word files no longer live in the tree, so the
    allowlist is validated on its own shape (reason + sorted+unique hits
    that are strict superstrings of the key). The allowlist itself is
    curator data (its keys are real words) — fetched like the corpora, so
    CI skips when it is absent."""
    path = os.path.join(WL_DIR, "fp-allowlist.json")
    if not os.path.isfile(path):
        pytest.skip("fp-allowlist.json is curator data, not committed (§7)")
    with open(path, encoding="utf-8") as fh:
        allow = json.load(fh)
    for word, rec in allow.items():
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


# ---------------------------------------------------------------------------
# gschema gate (first-run defaults, formerly the wizard gate)
# ---------------------------------------------------------------------------


def test_gschema_mute_wizard_seen_is_boolean_default_false():
    """House gschema contract guard (test_community_shield pattern): the
    first-run gate key exists as boolean defaulting FALSE (local-only state,
    spec §6.3 — never broadcast). curator-key-ops-v1 §1: the flag now gates
    the silent first-run auto-enable, not a wizard page."""
    xml = open(GSCHEMA_PATH, encoding="utf-8").read()
    m = re.search(r'<key name="mute-wizard-seen" type="b">(.*?)</key>', xml, re.S)
    assert m, "mute-wizard-seen must exist in the gschema as a boolean key"
    assert re.search(
        r"<default>\s*false\s*</default>", m.group(1)
    ), "mute-wizard-seen must default false — first run applies the defaults"
