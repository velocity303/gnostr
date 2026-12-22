#!/usr/bin/env python3
"""Convert SARIF 2.1.0 files into Gitea Actions annotation workflow commands.

Gitea has no code-scanning SARIF ingestion API (unlike GitHub), but act_runner
surfaces `::error` / `::warning` / `::notice` workflow commands as annotations
on the run's check. This script reads SARIF and prints those commands so PRs
get inline findings without any server-side feature.

Usage: sarif_to_annotations.py [--max N] file1.sarif [file2.sarif ...]
Exit code is always 0 — gating is the caller's job (severity thresholds).
"""
import argparse
import json
import sys

LEVEL_MAP = {"error": "error", "warning": "warning", "note": "notice", "none": "notice"}


def emit(level, title, path, line, col, message):
    # Escape per GitHub/Gitea workflow-command rules
    msg = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    parts = [f"::{level} title={title}"]
    if path:
        parts.append(f",file={path}")
        if line:
            parts.append(f",line={line}")
        if col:
            parts.append(f",col={col}")
    parts.append(f"::{msg}")
    print("".join(parts))


def sarif_results(doc):
    for run in doc.get("runs", []):
        tool = run.get("tool", {}).get("driver", {})
        driver_name = tool.get("name", "scanner")
        rules = {r.get("id"): r for r in tool.get("rules", []) or []}
        for res in run.get("results", []) or []:
            rule_id = res.get("ruleId", "?")
            rule = rules.get(rule_id, {})
            title = f"[{driver_name}] {rule_id}"[:120]
            level = LEVEL_MAP.get(res.get("level", "note"), "notice")
            msg = (res.get("message") or {}).get("text", "") or rule.get("shortDescription", {}).get("text", "")
            loc = (res.get("locations") or [{}])[0]
            phys = loc.get("physicalLocation") or {}
            uri = (phys.get("artifactLocation") or {}).get("uri", "")
            region = phys.get("region") or {}
            yield level, title, uri, region.get("startLine"), region.get("startColumn"), msg


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max", type=int, default=50, help="max annotations (default 50)")
    ap.add_argument("sarif", nargs="+")
    args = ap.parse_args()

    count = 0
    for path in args.sarif:
        try:
            with open(path) as f:
                doc = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            print(f"::warning title=SARIF::{path}: unreadable ({e})")
            continue
        for level, title, uri, line, col, msg in sarif_results(doc):
            if count >= args.max:
                print(f"::notice title=SARIF::annotation limit ({args.max}) reached; see SARIF artifacts for the rest")
                return 0
            emit(level, title, uri, line, col, msg[:500])
            count += 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
