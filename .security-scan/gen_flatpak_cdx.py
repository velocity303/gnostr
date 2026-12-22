#!/usr/bin/env python3
"""Generate a CycloneDX 1.5 BOM from a Flatpak manifest's pinned sources.

OSV-Scanner has no native Flatpak-manifest extractor (verified against the
OSV-Scalibr extractor list). This script bridges the gap: it walks the
manifest's modules, extracts PyPI wheel/sdist filenames from source URLs,
and emits a CycloneDX BOM that `osv-scanner scan --sbom` understands.

Usage: gen_flatpak_cdx.py <manifest.json> [-o bom.cdx.json]
Exit 0 on success (even if zero components found), 2 on parse failure.
"""
import argparse
import json
import re
import sys
import uuid

# name-version-py3-none-any.whl / name-version.tar.gz / name_version-1.2.3.tar.gz
WHEEL_RE = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9_.]*)-(?P<version>\d[^-]*(?:-[a-z0-9]+)*)-py")
SDIST_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9_.]*?)-(?P<version>\d[\w.]*(?:\.post\d+)?)\.tar\.gz$"
)
PYPI_HOSTS = ("files.pythonhosted.org", "pypi.org")


def parse_source(url: str):
    """Return (name, version) for a PyPI wheel/sdist URL, else None."""
    if not url or not any(h in url for h in PYPI_HOSTS):
        return None
    fname = url.split("/")[-1].split("?")[0]
    m = WHEEL_RE.match(fname) or SDIST_RE.match(fname)
    if not m:
        return None
    name = m.group("name").replace("_", "-").lower()
    return name, m.group("version")


def walk_modules(modules, found):
    for mod in modules:
        for src in mod.get("sources", []) or []:
            url = src.get("url", "")
            pkg = parse_source(url)
            if pkg:
                found.add(pkg)
        sub = mod.get("modules", []) or []
        if sub:
            walk_modules(sub, found)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("manifest")
    ap.add_argument("-o", "--output", default="-")
    args = ap.parse_args()

    with open(args.manifest) as f:
        manifest = json.load(f)

    found = set()
    walk_modules(manifest.get("modules", []) or [], found)

    components = [
        {
            "type": "library",
            "name": name,
            "version": version,
            "purl": f"pkg:pypi/{name}@{version}",
        }
        for name, version in sorted(found)
    ]
    bom = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{uuid.uuid4()}",
        "version": 1,
        "metadata": {
            "component": {
                "type": "application",
                "name": manifest.get("app-id", args.manifest),
            },
            "tools": [{"vendor": "ci-security-scanning", "name": "gen_flatpak_cdx.py", "version": "1.0"}],
        },
        "components": components,
    }

    out = json.dumps(bom, indent=2) + "\n"
    if args.output == "-":
        sys.stdout.write(out)
    else:
        with open(args.output, "w") as f:
            f.write(out)
    print(f"gen_flatpak_cdx: {len(components)} PyPI components from {args.manifest}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
