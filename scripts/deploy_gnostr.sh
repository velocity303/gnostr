#!/bin/bash
# deploy_gnostr.sh — canonical gnostr deploy for the lab phone (librem5 / .236)
# This repo copy is the canonical source; the phone keeps a copy at
# ~/lab/deploy_gnostr.sh (VER-SYNC card t_072729e9).
# Usage: nohup bash -c "bash ~/lab/deploy_gnostr.sh > ~/deploy.log 2>&1; echo EXIT=$? >> ~/deploy.log" </dev/null >/dev/null 2>&1 &
# Poll: pgrep -f "flatpak-[b]uilder"; done = "DEPLOY_DONE" in ~/deploy.log (not builder exit).
# Set REPO_DIR to deploy a checkout that is not ~/lab/gnostr.
set -euo pipefail
REPO_DIR="${REPO_DIR:-$HOME/lab/gnostr}"
cd "$REPO_DIR"
# Tags must travel with the fetch: git describe against a stale tag list
# silently degrades to a bare sha (--always), so fetch tags explicitly.
git fetch --tags --force origin main
git checkout main 2>/dev/null || true
git pull --ff-only origin main
SHA=$(git rev-parse --short HEAD)
echo "BUILDING $SHA at $(date)"
# VER-SYNC (release-pipeline-v1 §2.3): bake the exact build identity into the
# bundle. git describe --tags --always --dirty yields e.g. v0.3.0-497-gabd16a1
# (plus -dirty when the tree is unclean); meson installs this file as
# /app/share/gnostr/VERSION and dialogs.app_version() shows it in Settings.
git describe --tags --always --dirty > VERSION
# stale state dirs silently feed OLD sources into the build — always wipe both
rm -rf .flatpak-builder build_dir
flatpak-builder --force-clean --repo=repo build_dir tech.livingonlinux.gnostr.json
flatpak build-bundle repo gnostr.flatpak tech.livingonlinux.gnostr
flatpak install --user --reinstall --noninteractive ./gnostr.flatpak
# `current` can point at an old branch — always pin master
flatpak make-current --user tech.livingonlinux.gnostr master
# verify the active tree matches the tested commit
grep -c "METRICS_GATE_MS" ~/.local/share/flatpak/app/tech.livingonlinux.gnostr/current/active/files/share/gnostr/ui/feed_view.py || echo "WARN: feed_view.py marker missing"
# prove the shipped bundle carries the version stamp Settings will show
grep -m1 . ~/.local/share/flatpak/app/tech.livingonlinux.gnostr/current/active/files/share/gnostr/VERSION || echo "WARN: VERSION missing in bundle"
echo "DEPLOY_DONE $SHA at $(date)"
