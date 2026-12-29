"""build_wordlists generator guards (spec curator-key-ops-v1 §1/§2/§7).

Tier-1, no GTK, no network: a small FAKE upstream fixture (fake words only)
exercises the preset mapping, severity gate, pipe expansion, elongation
collapse, allow_partial/exceptions drops, §3.4 length rule, WORD_CAP_B4
refusal and the build-manifest hash output.
"""

import hashlib
import importlib.util
import json
import pathlib

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "build_wordlists", REPO / "scripts" / "build_wordlists.py"
)
bw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bw)

FAKE_UPSTREAM = [
    # pipe expansion: both alternatives land in slurs
    {
        "id": "fakebadword",
        "match": "fakebadword|fakebadwords",
        "tags": ["racial"],
        "severity": 3,
    },
    # severity gate: below 2 -> excluded everywhere
    {
        "id": "mildfakegibberish",
        "match": "mildfakegibberish",
        "tags": ["sexual"],
        "severity": 1,
    },
    # sexual preset
    {"id": "naughtyfake", "match": "naughtyfake", "tags": ["sexual"], "severity": 2},
    # multi-tag entry lands in two presets
    {
        "id": "dualfakegibberish",
        "match": "dualfakegibberish",
        "tags": ["lgbtq", "sexual"],
        "severity": 2,
    },
    # shock preset (shock + general tags)
    {
        "id": "shockfakegibberish",
        "match": "shockfakegibberish",
        "tags": ["shock"],
        "severity": 4,
    },
    {
        "id": "generalfakegibberish",
        "match": "generalfakegibberish",
        "tags": ["general"],
        "severity": 2,
    },
    # elongation: '*' patterns collapse to the canonical id
    {
        "id": "elongfakegibberish",
        "match": "elong*fakegibberish|elongf*akegibberish",
        "tags": ["general"],
        "severity": 3,
    },
    # length rule: short single tokens dropped, multi-word phrase kept
    {
        "id": "shorty",
        "match": "shorty|abcd|bad fake phrase",
        "tags": ["racial"],
        "severity": 3,
    },
    # drops with reasons
    {
        "id": "exceptionfakegibberish",
        "match": "exceptionfakegibberish",
        "tags": ["sexual"],
        "severity": 3,
        "exceptions": ["notthis*"],
    },
    {
        "id": "partialfakegibberish",
        "match": "partialfakegibberish",
        "tags": ["sexual"],
        "severity": 3,
        "allow_partial": False,
    },
    # religious feeds slurs
    {
        "id": "religiousfakegibberish",
        "match": "religiousfakegibberish",
        "tags": ["religious"],
        "severity": 2,
    },
]


def _build(upstream=None, local=None):
    return bw.build(upstream if upstream is not None else FAKE_UPSTREAM, local)


def test_preset_mapping_and_severity_gate():
    words, _drops, _union, below = _build()
    assert "fakebadword" in words["slurs-v1"]
    assert "dualfakegibberish" in words["slurs-v1"]
    assert "dualfakegibberish" in words["sexual-content-v1"]
    assert "naughtyfake" in words["sexual-content-v1"]
    assert "religiousfakegibberish" in words["slurs-v1"]
    assert "shockfakegibberish" in words["shock-content-v1"]
    assert "generalfakegibberish" in words["shock-content-v1"]
    # severity 1 excluded everywhere
    assert "mildfakegibberish" not in words["sexual-content-v1"]
    assert below == 1


def test_pipe_expansion_and_elongation_collapse():
    words, _drops, _union, _below = _build()
    assert "fakebadwords" in words["slurs-v1"]  # pipe alternative expanded
    # '*' patterns collapse to the canonical id, never the pattern itself
    assert "elongfakegibberish" in words["shock-content-v1"]
    for slug in words:
        for w in words[slug]:
            assert "*" not in w


def test_drops_are_reported_with_reasons():
    _words, drops, _union, _below = _build()
    text = "\n".join(drops)
    assert "[exceptions] exceptionfakegibberish" in text
    assert "[allow_partial] partialfakegibberish" in text
    # length-rule drops are printed too (never silent)
    assert "[length] shorty" in text
    assert "exceptionfakegibberish" not in str(_build()[0])


def test_length_rule():
    words, drops, _union, _below = _build()
    assert "abcd" not in words["slurs-v1"]  # 4 letters, no anchor
    assert "shorty" in words["slurs-v1"]  # 6 letters
    assert "bad fake phrase" in words["slurs-v1"]  # space anchor


def test_sorted_deduped_and_union():
    words, _drops, union, _below = _build()
    for slug, ws in words.items():
        assert ws == sorted(set(ws)), f"{slug} not sorted+unique"
    all_words = set().union(*words.values())
    assert union == len(all_words)


def test_local_additions_merged_with_gates():
    words, drops, _union, _below = _build(
        local={"slurs-v1": ["localaddedword", "tiny"]}
    )
    assert "localaddedword" in words["slurs-v1"]
    assert "tiny" not in words["slurs-v1"]  # length gate applies
    assert any("local-additions" in d for d in drops)
    # bare list defaults to shock-content-v1
    words2, _d, _u, _b = _build(local=["extrashockfakegibberish"])
    assert "extrashockfakegibberish" in words2["shock-content-v1"]
    with pytest.raises(ValueError):
        _build(local={"bogus-slug": ["whateverword"]})


def test_cap_refusal_fails_build(monkeypatch, tmp_path):
    monkeypatch.setattr(bw, "WORD_CAP_B4", 3)
    with pytest.raises(bw.CapError):
        _build()
    # and via main(): exit code 1, nothing written
    monkeypatch.setattr(bw, "WORD_CAP_B4", 2)

    def _boom(*a, **k):
        raise bw.CapError("boom")

    monkeypatch.setattr(bw, "build", _boom)
    up = tmp_path / "bw-cap-upstream.json"
    up.write_text(json.dumps(FAKE_UPSTREAM))
    out = tmp_path / "bw-cap-out"
    assert bw.main(["--upstream", str(up), "--out", str(out), "--skip-pin-check"]) == 1
    assert not out.exists()


def test_main_writes_files_and_manifest(tmp_path):
    upstream = tmp_path / "en.json"
    upstream.write_text(json.dumps(FAKE_UPSTREAM))
    out = tmp_path / "out"
    rc = bw.main(
        [
            "--upstream",
            str(upstream),
            "--out",
            str(out),
            "--skip-pin-check",
            "--manifest",
            str(REPO / "data" / "wordlists" / "presets.json"),
        ]
    )
    assert rc == 0
    manifest = json.loads((out / "presets.json").read_text())
    assert [e["slug"] for e in manifest] == [
        "sexual-content-v1",
        "slurs-v1",
        "shock-content-v1",
    ]
    for entry in manifest:
        wf = out / entry["words_file"]
        assert wf.exists()
        # build manifest carries the hash of the WRITTEN bytes (§7)
        assert entry["words_sha256"] == hashlib.sha256(wf.read_bytes()).hexdigest()
        # repo metadata preserved (desc strings)
        assert entry["plain_language_desc"]
        words = json.loads(wf.read_text())
        assert words == sorted(words)


def test_pin_check_rejects_unpinned_upstream(tmp_path):
    pin = tmp_path / "pin.json"
    pin.write_text(json.dumps({"sha256": "0" * 64}))
    upstream = tmp_path / "en.json"
    upstream.write_text(json.dumps(FAKE_UPSTREAM))
    rc = bw.main(
        ["--upstream", str(upstream), "--out", str(tmp_path / "out"), "--pin", str(pin)]
    )
    assert rc == 2
    assert not (tmp_path / "out").exists()


def test_repo_pin_matches_flatpak_source():
    """The committed pin and the flatpak module source must agree (single
    source of truth for the upstream snapshot)."""
    pin = json.loads((REPO / "data" / "wordlists" / "upstream-pin.json").read_text())
    flatpak = json.loads((REPO / "tech.livingonlinux.gnostr.json").read_text())
    module = next(m for m in flatpak["modules"] if m["name"] == "gnostr-wordlists")
    src = next(s for s in module["sources"] if s.get("type") == "file" and "url" in s)
    assert src["sha256"] == pin["sha256"]
    assert pin["commit"] in src["url"]
