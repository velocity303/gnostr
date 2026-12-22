#!/usr/bin/env bash
# meson install script for the generated 128/512 PNG exports of the app
# icon (registered in this dir's meson.build when rsvg-convert is present).
#
# The custom_targets put the PNGs in the build tree at
# <build>/data/icons/gnostr-appicon-<px>.png; this script copies them to
# hicolor/<px>x<px>/apps/<app-id>.png in the install destination, renaming
# to the app-id basename hicolor requires (fit-7/ff-17 parity).
#
# Invocation quirks (measured against meson 1.12 + flatpak-builder, same
# family pattern as firechef's scripts/prune_pycache.sh):
#   - meson runs install scripts from the BUILD ROOT with NO args and
#     exports MESON_INSTALL_DESTDIR_PREFIX = DESTDIR+prefix (exactly where
#     meson installed the rest of the tree, e.g. $staged/usr/share in CI
#     staging or /app in flatpak). Older mesons / hand-invoked scripts may
#     pass the destination as the first absolute arg instead.
#   - flatpak-builder: meson install runs inside the build sandbox with
#     prefix=/app, so MESON_INSTALL_DESTDIR_PREFIX=/app (FLATPAK_DEST is
#     exported by flatpak-builder as a fallback too).
# An install script that silently no-ops is how icon export decays into
# "works on the dev host, missing in the flatpak" — every unresolved path
# exits non-zero instead.
set -uo pipefail

app=tech.livingonlinux.gnostr
build_root="$PWD"

dest="${MESON_INSTALL_DESTDIR_PREFIX:-}"
if [ -z "$dest" ]; then
  dest="${FLATPAK_DEST:-}"
fi
if [ -z "$dest" ]; then
  for arg in "$@"; do
    case "$arg" in
      /*) dest="$arg"; break ;;
    esac
  done
fi
if [ -z "$dest" ]; then
  dest="${DESTDIR:-}"
fi
if [ -z "$dest" ]; then
  info="$build_root/meson-info/intro-install.json"
  if [ -f "$info" ]; then
    dest=$(sed -n 's/.*"dest_dir":[ ]*"\([^"]*\)".*/\1/p' "$info" | head -n1)
  fi
fi
if [ -z "$dest" ]; then
  echo "install-icon-pngs: could not resolve install destination (no MESON_INSTALL_DESTDIR_PREFIX, no FLATPAK_DEST, no absolute arg, no DESTDIR, no meson-info)" >&2
  exit 1
fi

for px in 128 512; do
  src="$build_root/data/icons/gnostr-appicon-$px.png"
  if [ ! -f "$src" ]; then
    echo "install-icon-pngs: expected build output missing: $src" >&2
    exit 1
  fi
  target_dir="$dest/share/icons/hicolor/${px}x${px}/apps"
  mkdir -p "$target_dir"
  cp "$src" "$target_dir/$app.png"
done
echo "install-icon-pngs: installed 128x128 + 512x512 PNGs as $app.png into $dest/share/icons/hicolor"
