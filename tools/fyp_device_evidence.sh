#!/usr/bin/env bash
# fyp_device_evidence.sh — Librem 5 (phosh) device frames for Find your people
# (nipw-find-your-people-v1, IMPL card t_34be863f). Companion of
# tools/fyp_live_roundtrip.py (relay-side proof); this proves the UI:
# share card QR, friend-add, opt-in pack list, provenance view, apply/remove.
#
# Drives the REAL FindPeopleView in-app through tools/pm_fyp_evidence.py
# (same harness pattern as pm_onboarding_evidence.py): the driver calls the
# real view methods and asserts each step; this host loop watches step
# markers and grim-captures a frame per step. ATSPI clicking was tried first
# and is useless on phosh rows (no click action exposed) — do not resurrect it.
#
# Run ON the phone. Usage: fyp_device_evidence.sh <outdir> [nsec-file]
# The nsec seeds the keyring only (test account); deleted at the end, never
# printed. Frames >4 KB are real (blank grim captures are ~200 B).
set -uo pipefail

APP=tech.livingonlinux.gnostr
OUT=${1:-$HOME/lab/fyp-device}
NSECF=${2:-$HOME/nsec.txt}
DRIVER=${DRIVER:-$HOME/lab/pm_fyp_evidence.py}
export XDG_RUNTIME_DIR=/run/user/1000
export WAYLAND_DISPLAY=wayland-0
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus
mkdir -p "$OUT"
LOG="$OUT/evidence.log"
: >"$LOG"

say() { echo "[fyp-device] $*" | tee -a "$LOG"; }

kill_app() { flatpak kill "$APP" 2>/dev/null; sleep 2; }

# capture loop: grim every step marker the in-app driver drops
capture() {
    local evid=$1
    while [ -f "$OUT/.capture-alive" ]; do
        for m in "$evid"/step-*; do
            [ -e "$m" ] || continue
            local name=${m##*/step-}
            sleep 1.2  # let phosh paint the new view before grim
            grim "$evid/shot-$name.png"
            rm -f "$m"
            python3 "$HOME/lab/fyp_atspi_dump.py" >"$evid/atspi-$name.txt" 2>&1
            say "captured $name ($(stat -c%s "$evid/shot-$name.png") bytes)"
        done
        sleep 0.3
    done
}

run_driver() {
    local mode=$1 evid=$2
    rm -rf "$evid"; mkdir -p "$evid"
    touch "$OUT/.capture-alive"
    capture "$evid" &
    local cpid=$!
    say "driver FYP_MODE=$mode"
    # SSL_CERT_FILE: the GNOME runtime installs the CA bundle at
    # /etc/ssl/certs/ca-certificates.crt but its python defaults to the
    # Fedora path /etc/pki/tls/cert.pem (absent) — without this every wss
    # connect fails cert verification inside the sandbox (measured on the
    # Librem 5, 2026-12-10). The manifest now ships the same env; passing
    # it here also covers builds made before that fix.
    timeout 300 flatpak run --system --command=python3 \
        --filesystem=home \
        --env=SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
        --env=EVID_DIR="$evid" --env=FYP_MODE="$mode" \
        "$APP" "$DRIVER" >>"$OUT/driver.log" 2>&1
    local rc=$?
    sleep 1
    rm -f "$OUT/.capture-alive"; wait $cpid 2>/dev/null
    say "driver exit=$rc"
    grep -E "^(PASS|FAIL|SUMMARY|EVIDENCE_DONE)" "$OUT/driver.log" | tail -40 | tee -a "$LOG"
    kill_app
}

collect() {
    local evid=$1 prefix=$2 i=1 f
    for f in "$evid"/shot-*.png; do
        [ -e "$f" ] || continue
        local n; n=$(basename "$f" .png); n=${n#shot-}
        cp "$f" "$OUT/$(printf '%02d' "$i")-$prefix-$n.png"
        i=$((i + 1))
    done
}

say "=== fyp device evidence $(date -Is) on $(hostname) ==="
flatpak info "$APP" 2>/dev/null | sed -n '1,4p' | tee -a "$LOG"
# Screen awake: idle-delay is 0 on this rig and phosh exposes no
# SetBlankMethod on this build (name not activatable) and phoc's
# IdleMonitor has no MarkBusy — verified 2026-12-10. Assert instead:
# backlight must be powered (bl_power 0) or grim frames freeze.
if sudo -n sh -c 'cat /sys/class/backlight/*/bl_power' 2>/dev/null | grep -qx 0; then
    say "backlight powered (bl_power 0)"
else
    say "WARN backlight not confirmed on — frames may freeze"
fi

# --- fresh install, friendly defaults, seeded test key ------------------------
kill_app
rm -rf ~/.var/app/"$APP"
dconf reset -f /tech/livingonlinux.gnostr/ 2>/dev/null
cat "$NSECF" | flatpak run --system --command=python3 "$APP" -c "
import sys; sys.path.insert(0, '/app/share')
from gi.repository import Gio
Gio.Resource.load('/app/share/gnostr.gresource')._register()
from gnostr.key_manager import KeyManager
k = sys.stdin.read().strip()
print('SEEDED' if KeyManager.save_key(k) else 'SEED_FAILED')
" 2>>"$LOG" | grep -E "SEEDED|SEED_FAILED" | tee -a "$LOG"

# --- full flow (friendly vocab defaults) ---------------------------------------
: >"$OUT/driver.log"
run_driver full "$OUT/run-full"
collect "$OUT/run-full" fyp

# --- technical mode share card (full npub line) --------------------------------
flatpak run --system --command=gsettings "$APP" set "$APP" show-technical-names true
run_driver share "$OUT/run-tech"
collect "$OUT/run-tech" tech

# --- restore the rig -------------------------------------------------------------
kill_app
flatpak run --system --command=python3 "$APP" -c "
import sys; sys.path.insert(0, '/app/share')
from gi.repository import Gio
Gio.Resource.load('/app/share/gnostr.gresource')._register()
from gnostr.key_manager import KeyManager
KeyManager.delete_key()
print('KEY_REMOVED')
" 2>>"$LOG" | grep -E "KEY_REMOVED" | tee -a "$LOG"
dconf reset -f /tech/livingonlinux/gnostr/ 2>/dev/null
rm -rf ~/.var/app/"$APP"
say "rig restored (key removed, state reset)"
say "=== done: $(ls "$OUT"/*.png 2>/dev/null | wc -l) frames in $OUT ==="
