#!/usr/bin/env python3
"""Flatpak finish-args allowlist gate + red-flag audit.

Every permission in the manifest's finish-args must appear in the allowlist
(one arg per line; '*' globs allowed). Anything else is a NEW grant -> ERROR.
Additionally, well-known over-broad grants are flagged even when allowlisted
(set them in the allowlist to accept, they downgrade to WARNING).

Usage: audit_flatpak_manifest.py MANIFEST.json --allowlist FILE [--sarif OUT]
Exit: 1 if new grants found, 0 otherwise, 2 on usage/parse error.
"""
import argparse
import fnmatch
import json
import sys

# Grants that deserve a second look in any Flatpak app. Flagged as WARNING
# when allowlisted, ERROR when not.
RED_FLAGS = {
    "--device=all": "broadest device grant; enumerate specific devices instead",
    "--filesystem=host": "whole host filesystem",
    "--filesystem=home": "whole home dir WITHOUT :ro — use home:ro or specific dirs",
    "--talk-name=org.freedesktop.Flatpak": "lets the app escape its sandbox",
    "--socket=x11": "prefer fallback-x11; full x11 socket",
}

SEVERITY_REDFLAG_UNLISTED = "error"
SEVERITY_REDFLAG_LISTED = "warning"
SEVERITY_NEW_GRANT = "error"


def load_allowlist(path):
    entries = []
    with open(path) as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if line:
                entries.append(line)
    return entries


def allowed(arg, entries):
    return any(fnmatch.fnmatch(arg, e) for e in entries)


def collect_finish_args(manifest):
    args = list(manifest.get("finish-args", []) or [])
    # modules may carry finish-args too (rare for app manifests, but check)
    def walk(mods):
        for m in mods:
            args.extend(m.get("finish-args", []) or [])
            walk(m.get("modules", []) or [])
    walk(manifest.get("modules", []) or [])
    return args


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("manifest")
    ap.add_argument("--allowlist", required=True)
    ap.add_argument("--sarif", default=None, help="also write SARIF to this path")
    args = ap.parse_args()

    try:
        with open(args.manifest) as f:
            manifest = json.load(f)
        entries = load_allowlist(args.allowlist)
    except (OSError, json.JSONDecodeError) as e:
        print(f"::error title=Flatpak audit::{args.manifest or args.allowlist}: {e}")
        return 2

    finish = collect_finish_args(manifest)
    findings = []  # (level, arg, message)
    for arg in finish:
        listed = allowed(arg, entries)
        red = next((msg for flag, msg in RED_FLAGS.items() if arg == flag or arg.startswith(flag + "=")), None)
        if not listed:
            findings.append((SEVERITY_NEW_GRANT, arg,
                             f"NEW finish-args grant '{arg}' not in {args.allowlist} — review & explicitly allowlist it"))
        elif red:
            findings.append((SEVERITY_REDFLAG_LISTED, arg, f"allowlisted but over-broad: {red}"))
        if red and not listed:
            # already added as new grant; add the red-flag explanation too
            findings.append((SEVERITY_REDFLAG_UNLISTED, arg, f"over-broad grant: {red}"))

    for level, arg, msg in findings:
        print(f"::{level} title=Flatpak finish-args,file={args.manifest}::{arg}: {msg}")

    if args.sarif:
        sarif = {
            "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
            "version": "2.1.0",
            "runs": [{
                "tool": {"driver": {"name": "audit-flatpak-manifest", "version": "1.0", "rules": [
                    {"id": "new-finish-args-grant", "shortDescription": {"text": "Permission not in allowlist"}},
                    {"id": "over-broad-permission", "shortDescription": {"text": "Over-broad Flatpak permission"}},
                ]}},
                "results": [{
                    "ruleId": "new-finish-args-grant" if level == SEVERITY_NEW_GRANT else "over-broad-permission",
                    "level": {"error": "error", "warning": "warning"}[level],
                    "message": {"text": f"{arg}: {msg}"},
                    "locations": [{"physicalLocation": {"artifactLocation": {"uri": args.manifest}, "region": {"startLine": 1}}}],
                } for level, arg, msg in findings],
            }],
        }
        with open(args.sarif, "w") as f:
            json.dump(sarif, f, indent=2)

    n_err = sum(1 for l, _, _ in findings if l == "error")
    print(f"::notice title=Flatpak finish-args::{args.manifest}: {len(finish)} grants audited, {n_err} error-level findings")
    return 1 if n_err else 0


if __name__ == "__main__":
    sys.exit(main())
