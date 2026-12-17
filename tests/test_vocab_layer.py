"""NIPW-UA vocabulary-layer contract tests (spec: universal-appeal Pick 1).

The vocabulary layer is a pure rename: the technical strings are the OLD
app's strings byte-for-byte (technical mode == today), the friendly strings
never leak a protocol token outside a deliberate parenthetical, and the
wire/protocol modules never import the vocabulary module. These tests are
that contract, executable.
"""

import ast
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from gnostr import vocab  # noqa: E402

BASELINE = ROOT / "docs" / "vocab-baseline.json"

# Token regex per the universal-appeal spec §4.3 acceptance test: every
# renamed UI string in friendly mode contains no protocol token outside a
# parenthetical — the parenthetical IS the technical-name affordance on
# tooltip surfaces ("Copy handle (npub)").
BANNED = re.compile(r"\b(relays?|npub|nsec|ncryptsec|zaps?)\b", re.IGNORECASE)

# Wire modules per the handoff: they must never touch the vocab layer.
WIRE_FILES = [
    "src/gnostr/client.py",
    "src/gnostr/database.py",
    "src/gnostr/nostr_utils.py",
    "src/gnostr/groups.py",
    "src/gnostr/appdata.py",
]
WIRE_DIRS = ["src/gnostr/zaps", "src/gnostr/service", "src/gnostr/util"]


def _wire_sources():
    files = [ROOT / p for p in WIRE_FILES]
    for d in WIRE_DIRS:
        files.extend(sorted((ROOT / d).rglob("*.py")))
    return [f for f in files if f.is_file()]


def _baseline():
    return json.loads(BASELINE.read_text())


def _baseline_literals():
    literals = set()
    for entries in _baseline()["inventory"].values():
        for e in entries:
            literals.add(e["s"])
    return literals


@pytest.fixture
def env_mode(monkeypatch):
    """Force a mode via GNOSTR_VOCAB and neutralize GSettings."""

    def _set(mode):
        monkeypatch.setenv("GNOSTR_VOCAB", mode)
        monkeypatch.setattr(vocab, "_settings", lambda: None)
        vocab._SESSION_SHOW = True
        monkeypatch.setattr(vocab, "_FORM_FACTOR", "desktop")

    yield _set


def test_baseline_exists_and_documented():
    assert (
        BASELINE.is_file()
    ), "docs/vocab-baseline.json must exist (spec: inventory + counts)"
    data = _baseline()
    assert data["visible_literals_with_terms"] > 0
    for term in ("relay", "npub", "nsec", "ncryptsec", "zap"):
        assert data["counts"][term] >= 0
        assert data["raw_occurrences_all_files"][term] > 0
    assert data["methodology"], "baseline must state its counting methodology"


def test_technical_strings_trace_to_the_pre_change_source():
    """Lineage proof: every technical-mode glossary string is byte-identical
    to a string literal in the pre-change (baseline) UI source, recorded in
    docs/vocab-baseline.json under glossary_lineage. Placeholder (f-string)
    keys are matched with their placeholder gaps anchored. Only copy for the
    vocabulary switch itself is allowed to be new."""
    lineage = _baseline()["glossary_lineage"]
    for key, entry in vocab.GLOSSARY.items():
        if entry.get("surface") == "doc":
            continue
        assert key in lineage, f"glossary[{key}] has no recorded lineage"
        lin = lineage[key]
        if lin.get("file") is None:
            assert "new affordance" in lin.get("note", ""), key
            continue
        tech = entry["technical"]
        lit = lin["literal"]
        if "@@" in lit:  # placeholder gap (f-string) in the head literal
            tech = re.sub(r"\{[a-z_]+\}", "@@", tech)
        assert (
            tech == lit
        ), f"glossary[{key}].technical differs from the pre-change literal"


def test_every_key_is_wired_into_a_ui_call_site():
    """Round-trip: each glossary key must actually be referenced via
    vocab.text() somewhere in the UI layer (no orphan glossary entries)."""
    srcs = []
    for f in (ROOT / "src" / "gnostr").rglob("*.py"):
        if f.name == "vocab.py":
            continue
        srcs.append(f.read_text(encoding="utf-8"))
    joined = "\n".join(srcs)
    for key in vocab.GLOSSARY:
        if vocab.GLOSSARY[key].get("surface") == "doc":
            continue
        assert (
            f'vocab.text("{key}"' in joined
            or f"vocab.text('{key}'" in joined
            or f'vocab.subtitle_markup("{key}"' in joined
            or f"vocab.subtitle_markup('{key}'" in joined
        ), f"glossary key {key} has no call site"


def test_technical_mode_returns_original_strings(env_mode):
    env_mode("technical")
    for key, entry in vocab.GLOSSARY.items():
        assert vocab.text(key) == entry["technical"], key


def test_friendly_mode_no_banned_tokens_outside_parenthetical(env_mode):
    env_mode("friendly")
    for key, entry in vocab.GLOSSARY.items():
        if entry.get("surface") == "doc":
            continue
        for form in ("desktop", "mobile"):
            value = entry.get(form)
            if value is None:
                continue
            stripped = re.sub(
                r"\([^()]*\)", "", value
            )  # parentheticals are the affordance
            stripped = re.sub(r"\{[a-z_]+\}", "", stripped)  # user data placeholders
            stripped = re.sub(r"(wss?|https?)://\S+", "", stripped)  # address payloads
            stripped = stripped.replace("onion", "")  # .onion is a URL form, not jargon
            hits = BANNED.findall(stripped)
            assert not hits, f"friendly[{key}][{form}] leaks token(s) {hits}: {value!r}"


def test_friendly_mode_form_factor_split(env_mode):
    """Desktop and phone get their own friendly wording ('sync server' vs
    'server'), and desktop-friendly must NOT serve the phone copy."""
    env_mode("friendly")
    monkey_form = vocab._FORM_FACTOR
    assert monkey_form == "desktop"
    assert vocab.text("relays_page_title") == "Sync servers"
    import importlib

    saved = vocab._FORM_FACTOR
    try:
        vocab._FORM_FACTOR = "mobile"
        assert vocab.text("relays_page_title") == "Servers"
    finally:
        vocab._FORM_FACTOR = saved


def test_friendly_mode_still_resolves_placeholders(env_mode):
    env_mode("friendly")
    assert vocab.text("net_status", state="connected").startswith(
        "Sync servers: connected"
    )
    assert "http://xyz.onion" in vocab.text(
        "invalid_relay_hint", relay="http://xyz.onion"
    )
    assert vocab.text("ws_refused_toast", url="ws://x.onion").startswith(
        "ws://x.onion refused"
    )


def test_wire_modules_never_import_vocab():
    pattern = re.compile(
        r"\bfrom\s+\S*\s+import\s+[^#\n]*\bvocab\b|^\s*import\s+.*\bvocab\b", re.M
    )
    for f in _wire_sources():
        src = f.read_text(encoding="utf-8")
        assert not pattern.search(src), f"{f.relative_to(ROOT)} imports the vocab layer"


def test_wire_ast_is_vocab_free():
    """Stronger: no `vocab` name anywhere in the wire/protocol modules."""
    for f in _wire_sources():
        tree = ast.parse(f.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == "vocab":
                raise AssertionError(f"{f.relative_to(ROOT)} references vocab")


def test_form_factor_defaults_applied_once(monkeypatch):
    monkeypatch.delenv("GNOSTR_VOCAB", raising=False)
    monkeypatch.setattr(vocab, "_settings", lambda: None)
    vocab._SESSION_SHOW = None
    vocab.ensure_defaults(is_phone=True)
    assert vocab.show_technical_names() is False  # phones ship friendly
    vocab._SESSION_SHOW = None
    vocab.ensure_defaults(is_phone=False)
    assert vocab.show_technical_names() is True  # desktop unchanged
    # A later run must not silently rewrite an applied choice.
    vocab.ensure_defaults(is_phone=False)
    assert vocab.show_technical_names() is True


def test_env_override_wins(monkeypatch):
    monkeypatch.setenv("GNOSTR_VOCAB", "friendly")
    monkeypatch.setattr(vocab, "_settings", lambda: None)
    vocab._SESSION_SHOW = True
    assert vocab.show_technical_names() is False


def test_vocab_toggle_handler_signature():
    """The notify::active handler takes the row, not a GSettings position
    (repo notify-handler guard, mirrors test_proxy_settings)."""
    src = (ROOT / "src" / "gnostr" / "dialogs.py").read_text()
    assert "def _on_vocab_toggled(self, row, _ps):" in src


def test_single_switch_single_key():
    """One switch: exactly one SwitchRow, driving exactly one GSettings key."""
    src = (ROOT / "src" / "gnostr" / "dialogs.py").read_text()
    assert src.count('vocab.text("show_technical_names_row")') == 1
    assert src.count('vocab.vocab_set("show-technical-names"') == 1


def test_vocab_set_api_name():
    """The module exports vocab_set, not set — the shipped AttributeError
    ('module gnostr.vocab has no attribute set', phone log 2026-12-10) must
    not come back through a renamed call site."""
    assert callable(vocab.vocab_set)
    assert not hasattr(vocab, "set")


def test_shield_coord_subtitle_is_markup_safe(monkeypatch):
    """Adw.ActionRow subtitles are parsed as Pango markup; the coordinate
    placeholders must arrive escaped in every mode (phone log: '(npub)' is
    not a valid name)."""
    for mode in ("technical", "friendly"):
        monkeypatch.setenv("GNOSTR_VOCAB", mode)
        monkeypatch.setattr(vocab, "_settings", lambda: None)
        monkeypatch.setattr(vocab, "_SESSION_SHOW", mode == "technical")
        raw = vocab.text("shield_coord_subtitle")
        esc = vocab.subtitle_markup("shield_coord_subtitle")
        assert "<" not in esc and ">" not in esc
        assert esc.replace("&lt;", "<").replace("&gt;", ">") == raw


def test_gschema_keys_registered():
    xml = (ROOT / "data" / "tech.livingonlinux.gnostr.gschema.xml").read_text()
    assert '<key name="show-technical-names" type="b">' in xml
    assert (
        "<default>true</default>" in xml.split('name="show-technical-names"')[1][:200]
    )
    assert '<key name="vocab-defaults-applied" type="i">' in xml


def test_friendly_token_scan_is_clean():
    """The spec's acceptance test, run over the committed vocabulary: no
    rename-target token leaks into friendly copy outside a parenthetical."""
    scan = _baseline()["friendly_token_scan"]
    assert scan["friendly_forms_scanned"] >= 40
    assert scan["violations"] == [], scan["violations"][:3]
    assert scan["violation_count"] == 0


def test_headline_counts_are_reconciled_not_forced():
    """The brainstorm headline (relay x48 / npub x21 / nsec x14) is recorded
    next to the measured variants instead of being reverse-engineered: no
    counting rule reproduces it at the baseline commit, and the baseline says
    so explicitly."""
    data = _baseline()
    hc = data["headline_crosscheck"]
    assert hc["brainstorm_claim"] == {"relay": 48, "npub": 21, "nsec": 14}
    assert hc["note"]
    vis = hc["measured_variants"]["visible_literals_with_terms_per_term"]
    lines = hc["measured_variants"]["matching_lines_in_ui_files"]
    assert vis == data["counts"]
    assert vis["relay"] != 48 and vis["npub"] != 21 and vis["nsec"] != 14
    assert lines["relay"] != 48 and lines["npub"] != 21 and lines["nsec"] != 14


def _git(cwd, *args):
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def _run_tool(repo, out):
    return subprocess.run(
        [
            sys.executable,
            str(Path(repo) / "tools" / "vocab_inventory.py"),
            str(repo),
            str(out),
        ],
        capture_output=True,
        text=True,
    )


def _clone_repo(tmp_path):
    """Throwaway clone of this checkout. The future-main simulation needs the
    recorded anchor commits reachable — exactly like a real CI checkout."""
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "--quiet", "--no-checkout", str(ROOT), str(clone)],
        check=True,
        capture_output=True,
        text=True,
    )
    _git(clone, "checkout", "-B", "sim-main", _git(ROOT, "rev-parse", "HEAD"))
    _git(clone, "config", "user.email", "vocab-sim@example.invalid")
    _git(clone, "config", "user.name", "vocab baseline simulation")
    return clone


def _assert_reproduces_committed(out_path):
    """The Option-A contract (t_a345c1bf): default mode reproduces the
    committed file — counts, inventory, lineage — byte-identically."""
    regen = json.loads(out_path.read_text())
    committed = _baseline()
    assert regen["baseline_commit"] == committed["baseline_commit"]
    assert regen["lineage_baseline_commit"] == committed["lineage_baseline_commit"]
    assert regen["counts"] == committed["counts"]
    assert (
        regen["visible_literals_with_terms"] == committed["visible_literals_with_terms"]
    )
    assert regen["inventory"] == committed["inventory"]
    assert regen["glossary_lineage"] == committed["glossary_lineage"]
    assert regen["friendly_token_scan"]["violation_count"] == 0
    # The contract is byte-identical reproduction, not just field equality.
    assert out_path.read_bytes() == BASELINE.read_bytes()


def test_baseline_is_reproducible_by_rerunning_the_tool(tmp_path):
    """docs/vocab-baseline.json is generated, not hand-written: default-mode
    tools/vocab_inventory.py re-scans the anchors RECORDED inside the
    committed file and reproduces it byte-identically from any checkout
    (contract t_a345c1bf Option A)."""
    out = tmp_path / "regen.json"
    proc = _run_tool(ROOT, out)
    assert proc.returncode == 0, proc.stderr[-500:]
    _assert_reproduces_committed(out)


def test_reproducibility_survives_future_main_merge(tmp_path):
    """The assertion this guard exists to protect: any future merge commit on
    main moves merge-base(HEAD, origin/main) off the recorded anchor. The old
    live merge-base derivation failed exactly there (the CI treadmill). The
    self-anchoring tool must stay byte-identical, so the reproducibility
    assertion may NEVER go red merely because the merge-base moved — only
    counts/inventory/lineage/re-anchor validity mismatches may fail it."""
    clone = _clone_repo(tmp_path)
    # A future UI-touching PR, merged into main with a merge commit...
    _git(clone, "checkout", "-B", "sim-feature")
    target = clone / "src" / "gnostr" / "dialogs.py"
    with target.open("a", encoding="utf-8") as fh:
        fh.write('\n_SIMULATED_FUTURE_COPY = "Simulated future relay copy"\n')
    _git(clone, "add", "-A")
    _git(clone, "commit", "-q", "-m", "sim: future UI-touching change")
    _git(clone, "checkout", "-q", "sim-main")
    _git(
        clone,
        "merge",
        "-q",
        "--no-ff",
        "sim-feature",
        "-m",
        "Merge simulated future PR",
    )
    # ...and origin/main advanced to the merge commit (the CI checkout state).
    _git(clone, "update-ref", "refs/remotes/origin/main", "HEAD")
    merge_commit = _git(clone, "rev-parse", "HEAD")
    merge_base = _git(clone, "merge-base", "HEAD", "origin/main")
    committed = _baseline()
    # The treadmill condition is really present: the old derivation would have
    # recorded the merge commit and failed the baseline_commit assertion.
    assert merge_base == merge_commit
    assert merge_base != committed["baseline_commit"]
    assert merge_base != committed["lineage_baseline_commit"]
    # Default-mode regeneration from the post-merge checkout stays green and
    # byte-identical to the committed file.
    out = tmp_path / "regen-post-merge.json"
    proc = _run_tool(clone, out)
    assert proc.returncode == 0, proc.stderr[-500:]
    _assert_reproduces_committed(out)


def test_unresolvable_recorded_anchor_fails_loudly(tmp_path):
    """Re-anchor validity: a recorded anchor that does not resolve (history
    rewrite, shallow clone) must abort loudly — the tool must never silently
    re-derive anchors from live repo state."""
    clone = _clone_repo(tmp_path)
    path = clone / "docs" / "vocab-baseline.json"
    data = json.loads(path.read_text())
    data["baseline_commit"] = "0" * 40
    path.write_text(json.dumps(data, indent=1))
    proc = _run_tool(clone, tmp_path / "regen.json")
    assert proc.returncode != 0
    assert "FATAL" in proc.stderr
    assert "baseline_commit" in proc.stderr


def test_bootstrap_without_committed_file_uses_merge_base(tmp_path):
    """Bootstrap-only fallback: with no committed baseline file the tool
    derives the anchor from merge-base(HEAD, origin/main) — the one place
    live derivation is allowed."""
    clone = _clone_repo(tmp_path)
    (clone / "docs" / "vocab-baseline.json").unlink()
    expected = None
    for ref in ("origin/main", "main"):
        proc = subprocess.run(
            ["git", "merge-base", "HEAD", ref],
            cwd=str(clone),
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            expected = proc.stdout.strip()
            break
    if expected is None:
        expected = _git(clone, "rev-parse", "HEAD")
    out = tmp_path / "regen-bootstrap.json"
    proc = _run_tool(clone, out)
    assert proc.returncode == 0, proc.stderr[-500:]
    regen = json.loads(out.read_text())
    assert regen["baseline_commit"] == expected
    assert regen["lineage_baseline_commit"] == expected
