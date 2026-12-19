#!/usr/bin/env bash
# badgescroll_device_evidence.sh — Librem 5 (phosh) device frames for the
# scrollable badge-expansion sheet (GNOSTR-BADGESCROLL, card t_03d28b74).
#
# Runs the REAL-GTK harness (tests/test_badge_list_scroll_gtk_real.py) inside
# the app flatpak against a staged source bundle, and grim-captures a frame
# per shot marker (same step-marker handshake as tools/fyp_device_evidence.sh).
# The harness's own geometry assertions (fit-monitor cap, scroll range,
# tail-visible-after-bottom-scroll, kinetic on, 2-row natural height) run
# ON-DEVICE against the phone monitor, so the log is the proof and the PNGs
# are the human evidence.
#
# Bundle layout expected at $BUNDLE (tarball of repo tests/ + src/gnostr/):
#   $BUNDLE/tests/test_badge_list_scroll_gtk_real.py
#   $BUNDLE/src/gnostr/profile_nips.py
#   $BUNDLE/src/gnostr/ui/badge_dialog.py
#
# Run ON the phone: badgescroll_device_evidence.sh [bundle-dir]
# Frames >4 KB are real (blank grim captures are ~200 B).
set -uo pipefail

APP=tech.livingonlinux.gnostr
BUNDLE=${1:-$HOME/lab/badgescroll}
OUT=$BUNDLE/evidence
MARK=$BUNDLE/markers
# Portrait 1080x1920 fits 24 rows almost naturally; 40 proves a large range.
ROWS=${ROWS:-40}
export XDG_RUNTIME_DIR=/run/user/1000
export WAYLAND_DISPLAY=wayland-0
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus

say() { echo "[badgescroll-device] $*"; }

[ -f "$BUNDLE/tests/test_badge_list_scroll_gtk_real.py" ] || { say "missing harness in $BUNDLE"; exit 1; }
[ -f "$BUNDLE/src/gnostr/ui/badge_dialog.py" ] || { say "missing badge_dialog.py in $BUNDLE"; exit 1; }
command -v grim >/dev/null || { say "grim not found"; exit 1; }

rm -rf "$OUT" "$MARK"; mkdir -p "$OUT" "$MARK"
flatpak kill "$APP" 2>/dev/null; sleep 2

# capture loop: grim every shot marker the in-sandbox harness drops
(
    while [ -d "$MARK" ]; do
        for m in "$MARK"/badge_sheet_*; do
            [ -e "$m" ] || continue
            name=${m##*/}
            sleep 1.2  # let phosh paint the presented sheet before grim
            grim "$OUT/$name"
            say "captured $name ($(stat -c%s "$OUT/$name") bytes)"
            rm -f "$m"
        done
        sleep 0.3
    done
) &
CPID=$!

say "harness ROWS=$ROWS inside $APP"
timeout 300 flatpak run --command=python3 \
    --filesystem=home \
    --env=GNOSTR_SHOT_DIR="$OUT" \
    --env=GNOSTR_BADGE_SHOT_MARKERS="$MARK" \
    --env=GNOSTR_BADGE_NO_SHOTS=1 \
    --env=GNOSTR_BADGE_FIXTURE_ROWS="$ROWS" \
    "$APP" "$BUNDLE/tests/test_badge_list_scroll_gtk_real.py" \
    >"$OUT/harness.log" 2>&1
RC=$?
sleep 1
kill $CPID 2>/dev/null; wait $CPID 2>/dev/null
rmdir "$MARK" 2>/dev/null
flatpak kill "$APP" 2>/dev/null

grep -E "^(PASS|FAIL|RESULT|SKIP)" "$OUT/harness.log" || true
say "harness exit=$RC"
for f in "$OUT"/badge_sheet_*.png; do
    [ -e "$f" ] || { say "MISSING frame $f"; RC=1; continue; }
    sz=$(stat -c%s "$f")
    say "frame $(basename "$f") $sz bytes"
    [ "$sz" -gt 4096 ] || { say "frame too small (blank capture?)"; RC=1; }
done
[ "$RC" -eq 0 ] && say "EVIDENCE_DONE"
exit "$RC"
