#!/usr/bin/env bash
# vocab_device_evidence3.sh — final phase: the Servers/Relays settings tab
# (carries the "Show technical names" row) in both toggle states.
set -uo pipefail
APP=tech.livingonlinux.gnostr
OUT=$HOME/lab/vocab-device3
NSECF=$HOME/nsec.txt
export XDG_RUNTIME_DIR=/run/user/1000 WAYLAND_DISPLAY=wayland-0
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus
mkdir -p "$OUT"; LOG="$OUT/evidence.log"; : >"$LOG"
say() { echo "[dev3] $*" | tee -a "$LOG"; }
gs() { flatpak run --command=gsettings "$APP" "$@" 2>>"$LOG"; }
shot() { grim "$OUT/$1"; local s=$(stat -c%s "$OUT/$1"); say "frame $1 ($s bytes)"; }
kill_app() { flatpak kill "$APP" 2>/dev/null; sleep 2; }
launch() { setsid nohup flatpak run "$APP" >>"$OUT/$1" 2>&1 & sleep 22; }
click() { python3 /tmp/vocab_device_atspi.py click "$1" >>"$LOG" 2>&1 && sleep 3; }
clicklast() { python3 /tmp/vocab_device_atspi.py clicklast "$1" >>"$LOG" 2>&1 && sleep 3; }

say "=== dev3 $(date -Is) ==="
kill_app
rm -rf ~/.var/app/"$APP"; dconf reset -f /tech/livingonlinux/gnostr/ 2>/dev/null
cat "$NSECF" | flatpak run --command=python3 "$APP" -c "
import sys; sys.path.insert(0, '/app/share')
from gi.repository import Gio
Gio.Resource.load('/app/share/gnostr.gresource')._register()
from gnostr.key_manager import KeyManager
print('SEEDED' if KeyManager.save_key(sys.stdin.read().strip()) else 'SEED_FAILED')
" 2>>"$LOG" | grep -E "SEEDED|SEED_FAILED" | tee -a "$LOG"

# friendly (fresh install default on mobile = friendly)
launch c-friendly.log
say "mode=$(gs get "$APP" show-technical-names)"
python3 /tmp/vocab_device_atspi.py unnamed 0 >>"$LOG" 2>&1; sleep 3
clicklast "Servers"
shot A5-friendly-serverstab.png
kill_app

# technical
gs set "$APP" show-technical-names true
launch d-technical.log
python3 /tmp/vocab_device_atspi.py unnamed 0 >>"$LOG" 2>&1; sleep 3
clicklast "Relays"
shot B5-technical-relaystab.png
kill_app

flatpak run --command=python3 "$APP" -c "
import sys; sys.path.insert(0, '/app/share')
from gi.repository import Gio
Gio.Resource.load('/app/share/gnostr.gresource')._register()
from gnostr.key_manager import KeyManager
KeyManager.delete_key()
print('KEY_REMOVED')
" 2>>"$LOG" | grep KEY_REMOVED | tee -a "$LOG"
dconf reset -f /tech/livingonlinux/gnostr/ 2>/dev/null
rm -rf ~/.var/app/"$APP"
say "rig restored; done: $(ls "$OUT"/*.png | wc -l) frames"
