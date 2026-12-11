#!/usr/bin/env bash
# vocab_device_evidence.sh — Librem 5 (phosh) device frames for the vocabulary
# toggle, both states, welcome screen + (optionally) logged-in main window.
#
# Run ON the phone (or via ssh into it). Companion of vocab_evidence.sh, which
# covers the desktop sandbox; this one proves the real-device form factor:
# a fresh install on a 540px-wide phosh display must default to friendly copy
# (show-technical-names=false), and the technical state must restore the
# technical strings after relaunch.
#
# Usage: vocab_device_evidence.sh <outdir> [nsec-file]
#   nsec-file  optional path to a TEST nsec, used only to seed the keyring so
#              the main window is reachable. The key is deleted again at the
#              end; it is never printed. Omit for welcome-screen frames only.
#
# Exit codes: frames >4 KB are real (blank grim captures are ~200 B); a WARN
# line in the log means a frame must be re-taken.
set -uo pipefail

APP=tech.livingonlinux.gnostr
OUT=${1:-$HOME/lab/vocab-device}
NSECF=${2:-}
export XDG_RUNTIME_DIR=/run/user/1000
export WAYLAND_DISPLAY=wayland-0
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus
mkdir -p "$OUT"
LOG="$OUT/evidence.log"
: >"$LOG"

say() { echo "[device] $*" | tee -a "$LOG"; }
gs() { flatpak run --command=gsettings "$APP" "$@" 2>>"$LOG"; }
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
    setsid nohup flatpak run "$APP" >>"$OUT/$1" 2>&1 &
    sleep 20
}
atspi_click() {
    # best-effort: drive the app via AT-SPI (pyatspi on the phosh host)
    python3 "$HOME/lab/atspi_click.py" "$1" >>"$LOG" 2>&1 && sleep 3
}

say "=== vocab device evidence $(date -Is) on $(hostname) ==="
flatpak info "$APP" 2>/dev/null | sed -n '1,7p' | tee -a "$LOG"

# --- Phase 1: fresh install -> mobile default must be friendly ---------------
kill_app
rm -rf ~/.var/app/"$APP"
dconf reset -f /tech/livingonlinux/gnostr/ 2>/dev/null
say "fresh install: show-technical-names=$(gs get "$APP" show-technical-names 2>/dev/null || echo unset) vocab-defaults-applied=$(gs get "$APP" vocab-defaults-applied 2>/dev/null || echo unset)"
launch friendly-welcome.log
say "after first launch: show-technical-names=$(gs get "$APP" show-technical-names) vocab-defaults-applied=$(gs get "$APP" vocab-defaults-applied)"
shot A1-friendly-welcome.png
kill_app

# --- Phase 2: technical names on the welcome screen ---------------------------
gs set "$APP" show-technical-names true
launch technical-welcome.log
say "technical mode: show-technical-names=$(gs get "$APP" show-technical-names)"
shot B1-technical-welcome.png
kill_app

# --- Phase 3: friendly main window (needs a keyring key) ----------------------
if [ -n "$NSECF" ] && [ -f "$NSECF" ]; then
    cat "$NSECF" | flatpak run --command=python3 "$APP" -c "
import sys; sys.path.insert(0, '/app/share')
from gi.repository import Gio
Gio.Resource.load('/app/share/gnostr.gresource')._register()
from gnostr.key_manager import KeyManager
k = sys.stdin.read().strip()
print('SEEDED' if KeyManager.save_key(k) else 'SEED_FAILED')
" 2>>"$LOG" | grep -E "SEEDED|SEED_FAILED" | tee -a "$LOG"
    gs set "$APP" show-technical-names false
    launch friendly-main.log
    shot A2-friendly-main.png
    atspi_click "Sync log" && shot A3-friendly-synclog.png
    kill_app

    # --- Phase 4: technical main window ----------------------------------------
    gs set "$APP" show-technical-names true
    launch technical-main.log
    shot B2-technical-main.png
    atspi_click "Relay Activity" && shot B3-technical-relayactivity.png
    kill_app

    # restore the rig: remove the seeded key and app state
    flatpak run --command=python3 "$APP" -c "
import sys; sys.path.insert(0, '/app/share')
from gi.repository import Gio
Gio.Resource.load('/app/share/gnostr.gresource')._register()
from gnostr.key_manager import KeyManager
KeyManager.delete_key()
print('KEY_REMOVED')
" 2>>"$LOG" | grep -E "KEY_REMOVED" | tee -a "$LOG"
else
    say "no nsec-file given: skipping main-window phases (welcome frames only)"
fi

dconf reset -f /tech/livingonlinux/gnostr/ 2>/dev/null
rm -rf ~/.var/app/"$APP"
say "rig restored (keyring key removed, app state reset)"
say "=== done: $(ls "$OUT"/*.png 2>/dev/null | wc -l) frames in $OUT ==="
