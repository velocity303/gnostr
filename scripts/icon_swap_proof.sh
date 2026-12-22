#!/usr/bin/env bash
# GNOSTR-ICON pipeline property proof (CI step "Icon swap proof").
#
# Claim being demonstrated: the icon pipeline is artwork-pluggable. Replace
# the brand SVGs with ANY valid placeholder and every derived artifact
# (symbolic contract, 128/512 PNG exports, staged install, data validation,
# src icon-name contract tests) still succeeds — with ZERO changes to code,
# meson files, or .desktop entries. If this script ever needs an accompanying
# code edit to pass, the pipeline has silently coupled artwork to code.
#
# Method: copy the tracked worktree to a scratch dir, swap ONLY the two brand
# SVGs, then run the real meson pipeline + the tier-1 icon tests there.
set -euo pipefail
cd "$(dirname "$0")/.."
ORIG="$PWD"

command -v meson >/dev/null || { echo "meson missing"; exit 1; }
command -v rsvg-convert >/dev/null || { echo "rsvg-convert missing"; exit 1; }

# CI's python3 has pytest; dev shells may have a python3 without it and a
# standalone pytest on PATH (e.g. ~/.local/bin). Prefer python3 -m pytest.
PYTEST=(python3 -m pytest)
if ! python3 -c "import pytest" 2>/dev/null; then
  if command -v pytest >/dev/null 2>&1; then
    PYTEST=(pytest)
  else
    echo "ERROR: pytest not found (neither 'python3 -m pytest' nor 'pytest')" >&2
    exit 1
  fi
fi

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# Copy the TRACKED working tree (no .git bloat); includes staged new files.
git ls-files -z | while IFS= read -r -d '' f; do
  mkdir -p "$WORK/$(dirname "$f")"
  cp "$f" "$WORK/$f"
done

APP=tech.livingonlinux.gnostr
cd "$WORK"

# --- swap: any valid placeholder SVGs, nothing else touched ---------------
cat > "data/icons/hicolor/scalable/apps/$APP.svg" <<'SVG'
<svg width="512" height="512" viewBox="0 0 512 512" xmlns="http://www.w3.org/2000/svg"><rect x="64" y="64" width="384" height="384" rx="48" fill="#8F4CBB"/></svg>
SVG
cat > "data/icons/hicolor/symbolic/apps/$APP-symbolic.svg" <<'SVG'
<svg width="16" height="16" viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg"><rect x="2" y="2" width="12" height="12" fill="#2e3436"/></svg>
SVG

# --- pipeline must regenerate everything from the new artwork -------------
meson setup --prefix=/usr build >/dev/null
ninja -C build >/dev/null
meson test -C build --print-errorlogs \
  'Validate desktop file' 'Validate appstream file' 'Validate schema file'
DESTDIR="$WORK/staged" ninja -C build install >/dev/null

for f in \
  "share/icons/hicolor/scalable/apps/$APP.svg" \
  "share/icons/hicolor/symbolic/apps/$APP-symbolic.svg" \
  "share/icons/hicolor/128x128/apps/$APP.png" \
  "share/icons/hicolor/512x512/apps/$APP.png" \
  "share/applications/$APP.desktop"; do
  test -f "staged/usr/$f" || { echo "MISSING staged artifact after swap: $f"; exit 1; }
done

# The swapped placeholder is what landed in the tree (regenerated from it),
# and PNG exports are genuine derived artifacts of the new artwork.
grep -q 'fill="#8F4CBB"' "staged/usr/share/icons/hicolor/scalable/apps/$APP.svg"
grep -q 'fill="#2e3436"' "staged/usr/share/icons/hicolor/symbolic/apps/$APP-symbolic.svg"
head -c 8 "staged/usr/share/icons/hicolor/512x512/apps/$APP.png" | grep -q PNG

# Zero code changes: the swap script touched ONLY two SVGs; src/ is byte-identical
# to the tracked worktree and its contract tests still pass against swapped art.
# -x __pycache__: earlier CI steps ran pytest against the repo checkout and leave
# untracked bytecode dirs in ORIG; comparing those would fail the diff even though
# the swap itself changed zero code files.
diff -rq -x __pycache__ -x '*.pyc' "$ORIG/src" src >/dev/null
PYTHONPATH=. "${PYTEST[@]}" tests/test_icons.py -q \
  -k "not gtk_icon_theme" -p no:cacheprovider

echo "icon_swap_proof: OK (swap required zero code changes; artifacts regenerated)"
