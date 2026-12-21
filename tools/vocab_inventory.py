#!/usr/bin/env python3
"""User-visible string inventory + glossary lineage for the NIPW-UA vocabulary pass.

Anchoring contract (decision t_a345c1bf, Option A — self-anchoring tool):
  - The committed docs/vocab-baseline.json is the source of truth for its own
    anchors. Default mode re-scans the RECORDED anchors and reproduces the
    file byte-identically from any checkout, so future main merges never move
    an anchor implicitly (no CI treadmill).
  - Per-section anchors: top-level `baseline_commit` covers counts/inventory/
    raw_occurrences_all_files/headline_crosscheck; `lineage_baseline_commit`
    covers glossary_lineage (pinned at the pre-pass tree so the lineage proof
    stays live); friendly_token_scan is anchor-independent (working tree).
  - An anchor moves ONLY via an explicit `--re-anchor [inventory|lineage|both]
    [--at <sha>]` run; the commit diff of the regenerated file IS the recorded
    re-anchor. merge-base(HEAD, origin/main) is used only to bootstrap when no
    committed file exists. An unresolvable recorded anchor fails loudly —
    baseline semantics are never silently rewritten.

Methodology (documented in docs/glossary.md):
  - Baseline = the recorded anchor commit, extracted with `git archive` — so
    the counts describe the app at the anchor (pre-pass at the original pin).
  - Files: src/gnostr/**/*.py + **/*.ui  (UI layer only; wire modules are
    excluded from the rename scope but listed for reference).
  - A "user-visible string" is a Python string literal (or f-string constant
    part) that appears in a UI context: assigned/compared nowhere — we take
    every string literal in the UI-layer files, then drop obvious non-UI ones
    (docstrings, imports, pure-key strings like signal names, css classes,
    icon names, gsettings keys).
  - Count = occurrences of the term (case-insensitive) inside those literals.
  - lineage: for every non-doc glossary key in src/gnostr/vocab.py, the
    technical string is matched (byte-exact, or with placeholder gaps
    replaced by `@@` for f-strings) against a literal in the baseline tree.
    That is the proof that technical mode reproduces the pre-pass copy.
  - headline_crosscheck: the brainstorm's headline counts (relay x48,
    npub x21, nsec x14) recorded next to the measured variants, because no
    counting rule reproduces them (see docs/glossary.md).

Run:  python3 tools/vocab_inventory.py [repo-root] [out.json]
          [--re-anchor inventory|lineage|both] [--at <sha>]
      (defaults: repo root = '.', out = docs/vocab-baseline.json;
       no flags = reproduce the committed file from its recorded anchors)
"""

import argparse
import ast
import json
import os
import re
import subprocess
import tempfile

TERMS = [
    "relay",
    "npub",
    "nsec",
    "ncryptsec",
    "zap",
    "EOSE",
    "CLOSED",
    "wss://",
]

# The brainstorm's headline counts (2026-12-03-universal-appeal.md §3.1).
HEADLINE_CLAIM = {"relay": 48, "npub": 21, "nsec": 14}

UI_FILES = [
    "main.py",
    "dialogs.py",
    "derive_key.py",
    "key_manager.py",
    "renderer.py",
]
UI_DIRS = ["ui/"]

# Literals that are technical plumbing, not user-visible copy.
NON_UI_PATTERNS = [
    re.compile(
        r"^[a-z0-9_-]+$"
    ),  # bare slugs: signal names, css classes, gsettings keys
    re.compile(r"^[A-Z0-9_]+$"),  # constants
    re.compile(r"^-?\d+$"),
    re.compile(r"^\W*$"),  # punctuation-only
    re.compile(r"symbolic$"),  # icon names
]


def is_ui_file(rel):
    top = rel[len("src/gnostr/") :] if rel.startswith("src/gnostr/") else rel
    if top in UI_FILES:
        return True
    return any(top.startswith(d) for d in UI_DIRS)


def non_ui(s):
    s2 = s.strip()
    if len(s2) < 2:
        return True
    if any(p.match(s2) for p in NON_UI_PATTERNS):
        return True
    return False


def literals(path):
    if path.endswith(".ui"):
        # GtkBuilder XML: label / title / subtitle / tooltip-text attributes
        out = []
        text = open(path, encoding="utf-8").read()
        for m in re.finditer(
            r'<property name="(label|title|subtitle|tooltip-text|text|placeholder-text)">([^<]*)</property>',
            text,
        ):
            out.append((text[: m.start()].count("\n") + 1, m.group(2)))
        for m in re.finditer(r'(?:label|title)="([^"]+)"', text):
            out.append((text[: m.start()].count("\n") + 1, m.group(1)))
        return out
    try:
        tree = ast.parse(open(path, encoding="utf-8").read())
    except SyntaxError:
        return []
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            out.append((node.lineno, node.value))
    # drop docstrings
    docs = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            body = getattr(node, "body", [])
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
            ):
                if isinstance(body[0].value.value, str):
                    docs.add((body[0].value.lineno, body[0].value.value))
    return [(ln, s) for (ln, s) in out if (ln, s) not in docs]


def listing_for(root):
    return subprocess.run(
        [
            "bash",
            "-c",
            f'find {root}/src/gnostr \\( -name "*.py" -o -name "*.ui" \\) | sort',
        ],
        capture_output=True,
        text=True,
    ).stdout.split()


def inventory_of(root):
    """(inventory, counts, raw_occ, total_literals) for one tree."""
    root = root.rstrip("/")
    inventory = {}
    counts = {t: 0 for t in TERMS}
    raw_occ = {t: 0 for t in TERMS}
    total_literals = 0
    for path in listing_for(root):
        rel = path[len(root) + 1 :]
        raw = open(path, encoding="utf-8").read()
        for t in TERMS:
            raw_occ[t] += len(re.findall(re.escape(t), raw, re.IGNORECASE))
        if not is_ui_file(rel):
            continue
        hits = []
        for ln, s in literals(path):
            if non_ui(s):
                continue
            found = [t for t in TERMS if re.search(re.escape(t), s, re.IGNORECASE)]
            if found:
                total_literals += 1
                for t in found:
                    counts[t] += len(re.findall(re.escape(t), s, re.IGNORECASE))
                hits.append({"line": ln, "s": s, "terms": found})
        if hits:
            inventory[rel] = hits
    return inventory, counts, raw_occ, total_literals


def grep_variants(root):
    """Alternate counting rules, so the brainstorm headline can be reconciled."""
    root = root.rstrip("/")
    ui = [p for p in listing_for(root) if is_ui_file(p[len(root) + 1 :])]
    lines = {t: 0 for t in TERMS}
    lits = {t: 0 for t in TERMS}
    for path in ui:
        text = open(path, encoding="utf-8").read()
        for t in TERMS:
            lines[t] += sum(
                1
                for ln in text.splitlines()
                if re.search(re.escape(t), ln, re.IGNORECASE)
            )
        for _, s in literals(path):
            for t in TERMS:
                if re.search(re.escape(t), s, re.IGNORECASE):
                    lits[t] += 1
    return {
        "lines_matching_term_in_ui_files": lines,
        "ui_literals_containing_term_including_non_visible": lits,
    }


def _git(cwd, *args):
    return subprocess.run(["git"] + list(args), cwd=cwd, capture_output=True, text=True)


def rev_parse(cwd, ref):
    """Resolve ref to a commit sha, or None when unresolvable."""
    proc = _git(cwd, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return proc.stdout.strip() if proc.returncode == 0 else None


def merge_base(cwd):
    """Bootstrap anchor derivation: merge-base(HEAD, main). Only used when no
    committed baseline file exists, or by an explicit --re-anchor run."""
    for ref in ("origin/main", "main"):
        proc = _git(cwd, "merge-base", "HEAD", ref)
        if proc.returncode == 0:
            return proc.stdout.strip()
    return _git(cwd, "rev-parse", "HEAD").stdout.strip()


def load_recorded(root):
    """The committed docs/vocab-baseline.json (its own anchors), or None when
    no committed file exists yet (bootstrap)."""
    path = os.path.join(root, "docs", "vocab-baseline.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"FATAL: {path} exists but cannot be parsed: {exc}")


def _recorded_anchor(cwd, recorded, field):
    anchor = recorded.get(field)
    if not anchor:
        raise SystemExit(
            f"FATAL: {field!r} is not recorded in docs/vocab-baseline.json, "
            f"and default mode never derives anchors from live repo state. "
            f"Record it explicitly: --re-anchor ... [--at <sha>]."
        )
    sha = rev_parse(cwd, anchor)
    if sha is None:
        raise SystemExit(
            f"FATAL: recorded {field} {anchor!r} does not resolve to a commit "
            f"(history rewrite or shallow clone?). Refusing to silently "
            f"re-derive it — re-anchor explicitly: --re-anchor ... [--at <sha>]."
        )
    return sha


def _explicit_anchor(cwd, at):
    if at:
        sha = rev_parse(cwd, at)
        if sha is None:
            raise SystemExit(f"FATAL: --at {at!r} does not resolve to a commit")
        return sha
    return merge_base(cwd)


def baseline_commit(cwd, recorded=None, explicit=False, at=None):
    """Inventory anchor (top-level `baseline_commit`). Self-anchoring
    contract: prefer the resolvable anchor recorded in the committed
    docs/vocab-baseline.json; merge-base only bootstraps when no committed
    file exists, or serves an explicit --re-anchor run."""
    if explicit:
        return _explicit_anchor(cwd, at)
    if recorded is None:
        return merge_base(cwd)
    return _recorded_anchor(cwd, recorded, "baseline_commit")


def lineage_anchor(cwd, recorded=None, explicit=False, at=None):
    """Lineage anchor (`lineage_baseline_commit`). Same resolution order as
    baseline_commit(); pinned at the pre-pass tree so the lineage proof
    ("technical mode == pre-change copy") stays live forever."""
    if explicit:
        return _explicit_anchor(cwd, at)
    if recorded is None:
        return merge_base(cwd)
    return _recorded_anchor(cwd, recorded, "lineage_baseline_commit")


def extract_commit(cwd, sha):
    tmp = tempfile.mkdtemp(prefix="vocab-baseline-")
    tar = subprocess.run(
        ["git", "archive", "--format=tar", sha, "src/gnostr"],
        cwd=cwd,
        capture_output=True,
        check=True,
    ).stdout
    proc = subprocess.Popen(["tar", "-xf", "-", "-C", tmp], stdin=subprocess.PIPE)
    proc.stdin.write(tar)
    proc.stdin.close()
    proc.wait()
    return tmp


def load_glossary(cwd):
    """Read vocab.GLOSSARY by AST — importing gnostr pulls in gi/window.ui,
    which only exists in an installed build (see tests/AGENTS.md)."""
    src = os.path.join(cwd, "src", "gnostr", "vocab.py")
    tree = ast.parse(open(src, encoding="utf-8").read())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "GLOSSARY" for t in node.targets
        ):
            return ast.literal_eval(node.value)
    raise SystemExit(f"GLOSSARY not found in {src}")


def matchable_literals(path):
    """Literals for lineage matching: f-strings are reconstructed with each
    {expression} gap rendered as `@@` (the baseline copy's placeholder)."""
    text = open(path, encoding="utf-8").read()
    if path.endswith(".ui"):
        return [s for _, s in literals(path)]
    tree = ast.parse(text)
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            out.append(node.value)
        elif isinstance(node, ast.JoinedStr):
            parts = []
            for v in node.values:
                if isinstance(v, ast.Constant) and isinstance(v.value, str):
                    parts.append(v.value)
                elif isinstance(v, ast.FormattedValue):
                    parts.append("@@")
            out.append("".join(parts))
    return out


def glossary_lineage(base_root, glossary):
    """key -> {file, literal} | {file: None, technical, note} for new copy."""
    base_lits = {}
    for path in listing_for(base_root):
        rel = path[len(base_root) + 1 :]
        if not is_ui_file(rel):
            continue
        base_lits[rel] = matchable_literals(path)

    lineage = {}
    for key, entry in glossary.items():
        if entry.get("surface") == "doc":
            continue
        tech = entry["technical"]
        placeholders = re.findall(r"\{[a-z_]+\}", tech)
        collapsed_tech = re.sub(r"\{[a-z_]+\}", "@@", tech)
        match = None
        found = None
        for rel, lits in base_lits.items():
            for lit in lits:
                if lit == tech:
                    match, found = rel, lit
                    break
                if placeholders and lit == collapsed_tech:
                    match, found = rel, lit
                    break
            if match:
                break
        if match is None:
            lineage[key] = {
                "file": None,
                "technical": tech,
                "note": "new affordance copy not present at the lineage "
                "anchor (added after the vocabulary pass)",
            }
        else:
            lineage[key] = {"file": match, "literal": found}
    return lineage


def friendly_token_scan(glossary):
    """Acceptance scan: friendly copy may mention a rename-target technical
    token (npub/nsec/ncryptsec/relay/zap) only inside a parenthetical.
    `wss://` addresses and the protocol event tokens (EOSE/OK/CLOSED) are
    excluded by decision — addresses stay visible everywhere, and the event
    tokens are never user-facing copy. `{placeholder}` format fields are not
    user-visible text and are stripped before scanning."""
    tokens = ["npub", "nsec", "ncryptsec", "relay", "zap"]
    allowed, violations = [], []
    for key, entry in glossary.items():
        for form in ("desktop", "mobile"):
            text = entry.get(form)
            if not text:
                continue
            visible = re.sub(r"\{[^}]*\}", "", text)  # format fields
            stripped = re.sub(r"\([^)]*\)", "", visible)  # drop parentheticals
            for t in tokens:
                if re.search(re.escape(t), stripped, re.IGNORECASE):
                    violations.append(
                        {"key": key, "form": form, "term": t, "text": text}
                    )
                elif re.search(re.escape(t), visible, re.IGNORECASE):
                    allowed.append({"key": key, "form": form, "term": t})
    return {
        "tokens_scanned": tokens,
        "excluded_by_decision": ["wss://", "EOSE", "CLOSED"],
        "friendly_forms_scanned": sum(
            1 for e in glossary.values() for f in ("desktop", "mobile") if e.get(f)
        ),
        "parenthetical_mentions_allowed": allowed,
        "violations": violations,
        "violation_count": len(violations),
    }


def main(root, out_path, re_anchor=(), at=None):
    root = root.rstrip("/") or "."
    recorded = load_recorded(root)
    sha = baseline_commit(root, recorded, explicit=("inventory" in re_anchor), at=at)
    lsha = lineage_anchor(root, recorded, explicit=("lineage" in re_anchor), at=at)
    base_root = extract_commit(root, sha)
    lineage_root = base_root if lsha == sha else extract_commit(root, lsha)
    try:
        inventory, counts, raw_occ, total = inventory_of(base_root)
        variants = grep_variants(base_root)
        files = listing_for(base_root)
        ui_count = sum(1 for p in files if is_ui_file(p[len(base_root) + 1 :]))
        all_count = len(files)
        glossary = load_glossary(root)
        lineage = glossary_lineage(lineage_root, glossary)
    finally:
        subprocess.run(["rm", "-rf", base_root], check=False)
        if lineage_root != base_root:
            subprocess.run(["rm", "-rf", lineage_root], check=False)

    data = {
        "baseline_commit": sha,
        "lineage_baseline_commit": lsha,
        "methodology": (
            "user-visible string literals in the BASELINE UI-layer files "
            "(the tree at baseline_commit), extracted by AST from `git archive "
            "<baseline_commit>` (docstrings/icon-names/css-classes/signal-names "
            "excluded); counts = case-insensitive term occurrences inside those "
            "literals. Anchors are recorded in this file (baseline_commit, "
            "lineage_baseline_commit) and move only via an explicit --re-anchor "
            "run; default mode re-scans the recorded anchors and reproduces "
            "this file byte-identically from any checkout"
        ),
        "ui_files_scanned": ui_count,
        "all_files_scanned": all_count,
        "visible_literals_with_terms": total,
        "counts": counts,
        "raw_occurrences_all_files": raw_occ,
        "headline_crosscheck": {
            "brainstorm_claim": HEADLINE_CLAIM,
            "note": (
                "the brainstorm's headline counts do not reproduce at this "
                "baseline commit under any counting rule tried (a sweep of "
                "file scopes x counting rules, scratch probe3.py, found no "
                "match at either f74e547 or 923a703); the measured variants "
                "below are the honest inventory"
            ),
            "measured_variants": {
                "visible_literals_with_terms_per_term": counts,
                "matching_lines_in_ui_files": variants[
                    "lines_matching_term_in_ui_files"
                ],
                "ui_literals_containing_term": variants[
                    "ui_literals_containing_term_including_non_visible"
                ],
                "raw_occurrences_all_files": raw_occ,
            },
        },
        "inventory": inventory,
        "glossary_lineage": lineage,
        "friendly_token_scan": friendly_token_scan(glossary),
        "lineage_methodology": (
            "For every non-doc glossary key: the technical string was matched "
            "(byte-exact, or with f-string placeholder gaps anchored as `@@`) "
            "against a literal in the tree at lineage_baseline_commit (the "
            "pre-pass anchor, pinned so this proof stays live). That proves "
            "technical mode reproduces the exact pre-pass copy."
        ),
    }
    json.dump(data, open(out_path, "w"), indent=1)
    print(
        f"baseline_commit={sha} lineage_baseline_commit={lsha} "
        f"literals_with_terms={total}"
    )
    print("visible-literal counts:", json.dumps(counts))
    print("headline claim:", json.dumps(HEADLINE_CLAIM))
    print(
        "matching lines (UI files):",
        json.dumps(variants["lines_matching_term_in_ui_files"]),
    )
    print("raw counts (all files):", json.dumps(raw_occ))
    print(
        f"lineage keys: {len(lineage)} (new-copy keys: "
        f"{sum(1 for v in lineage.values() if v['file'] is None)})"
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser(
        description="Generate docs/vocab-baseline.json (self-anchoring: "
        "default mode reproduces the committed file from its recorded "
        "anchors; see the module docstring for the anchoring contract)."
    )
    ap.add_argument("root", nargs="?", default=".", help="repo root (default: .)")
    ap.add_argument(
        "out",
        nargs="?",
        default="docs/vocab-baseline.json",
        help="output file (default: docs/vocab-baseline.json)",
    )
    ap.add_argument(
        "--re-anchor",
        choices=("inventory", "lineage", "both"),
        default=None,
        help="explicitly move the named anchor(s) — to --at, else to "
        "merge-base(HEAD, origin/main) — and record them in the output. The "
        "commit diff of the regenerated file IS the recorded re-anchor. "
        "Default mode never moves an anchor.",
    )
    ap.add_argument(
        "--at",
        default=None,
        metavar="SHA",
        help="anchor commit for --re-anchor (default: merge-base derivation)",
    )
    args = ap.parse_args()
    if args.at and not args.re_anchor:
        ap.error("--at requires --re-anchor")
    main(
        args.root,
        args.out,
        re_anchor=(args.re_anchor,) if args.re_anchor else (),
        at=args.at,
    )
