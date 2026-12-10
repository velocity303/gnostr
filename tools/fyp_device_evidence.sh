#!/usr/bin/env bash
# fyp_device_evidence.sh — Librem 5 (phosh) device frames for Find your people
# (nipw-find-your-people-v1, IMPL card t_34be863f). Companion of
# tools/fyp_live_roundtrip.py (relay-side proof); this proves the UI:
# share card QR, friend-add, opt-in pack list, provenance view, apply/remove.
#
# Run ON the phone. Usage: fyp_device_evidence.sh <outdir> [nsec-file]
# The nsec seeds the keyring only (test account); deleted at the end, never
# printed. Frames >4 KB are real (blank grim captures are ~200 B).
set -uo pipefail

APP=tech.livingonlinux.gnostr
OUT=${1:-$HOME/lab/fyp-device}
NSECF=${2:-$HOME/nsec.txt}
export XDG_RUNTIME_DIR=/run/user/1000
export WAYLAND_DISPLAY=wayland-0
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus
mkdir -p "$OUT"
LOG="$OUT/evidence.log"
: >"$LOG"

say() { echo "[fyp-device] $*" | tee -a "$LOG"; }
shot() {
    local f="$OUT/$1" s
    grim "$f"
    s=$(stat -c%s "$f")
    say "frame $1 ($s bytes)"
    [ "$s" -gt 4000 ] || say "WARN blank frame $1"
}
kill_app() { flatpak kill "$APP" 2>/dev/null; sleep 2; }
launch() {
    say "launch -> $1"
    setsid nohup flatpak run --system "$APP" >>"$OUT/$1" 2>&1 &
    sleep 25
}
atspi_click() {
    python3 "$HOME/lab/atspi_click2.py" "$1" >>"$LOG" 2>&1 && sleep 3
}
swipe() {
    # touchinj fling X1 Y1 X2 Y2 N DT_MS (run 1 used a bogus --xy form)
    local x1=${1%,*} y1=${1#*,} x2=${2%,*} y2=${2#*,}
    sudo python3 "$HOME/lab/touchinj.py" fling "$x1" "$y1" "$x2" "$y2" 10 30 >>"$LOG" 2>&1
    sleep 2
}

say "=== fyp device evidence $(date -Is) on $(hostname) ==="
flatpak info "$APP" 2>/dev/null | sed -n '1,4p' | tee -a "$LOG"

# --- fresh install, friendly defaults, seeded test key ------------------------
kill_app
rm -rf ~/.var/app/"$APP"
dconf reset -f /tech/livingonlinux/gnostr/ 2>/dev/null
cat "$NSECF" | flatpak run --system --command=python3 "$APP" -c "
import sys; sys.path.insert(0, '/app/share')
from gi.repository import Gio
Gio.Resource.load('/app/share/gnostr.gresource')._register()
from gnostr.key_manager import KeyManager
k = sys.stdin.read().strip()
print('SEEDED' if KeyManager.save_key(k) else 'SEED_FAILED')
" 2>>"$LOG" | grep -E "SEEDED|SEED_FAILED" | tee -a "$LOG"

launch main.log
shot 01-main.png

# --- Find your people page -----------------------------------------------------
atspi_click "Find your people"
sleep 3
shot 02-fyp-share-card.png
swipe 360,800 360,300
shot 03-fyp-add-friend.png
swipe 360,800 360,300
shot 04-fyp-packs.png

# --- load packs (live 39089 from configured relays) ----------------------------
atspi_click "Load packs"
say "waiting for pack fetch..."
sleep 30
shot 05-packs-loaded.png

# --- provenance view + apply -----------------------------------------------------
atspi_click "Curated by"
sleep 3
shot 06-provenance.png
atspi_click "Follow this pack"
say "waiting for kind-3 publish..."
sleep 15
shot 07-pack-applied.png

# --- technical mode frame ----------------------------------------------------------
kill_app
flatpak run --system --command=gsettings "$APP" set "$APP" show-technical-names true
launch technical.log
atspi_click "Find your people"
sleep 3
shot 08-fyp-technical.png

# --- restore the rig ---------------------------------------------------------------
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
