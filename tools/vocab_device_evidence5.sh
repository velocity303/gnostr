#!/usr/bin/env bash
# vocab_device_evidence5.sh — Network tab scrolled to the Advanced group
# ("Show technical names" row) in both toggle states.
set -uo pipefail
APP=tech.livingonlinux.gnostr
NSECF=$HOME/nsec.txt
export XDG_RUNTIME_DIR=/run/user/1000 WAYLAND_DISPLAY=wayland-0
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus
OUT=$HOME/lab/vocab-device5; mkdir -p "$OUT"; LOG="$OUT/evidence.log"; : >"$LOG"
say() { echo "[dev5] $*" | tee -a "$LOG"; }
gs() { flatpak run --command=gsettings "$APP" "$@" 2>>"$LOG"; }
shot() { grim "$OUT/$1"; say "frame $1 ($(stat -c%s "$OUT/$1") bytes)"; }
kill_app() { flatpak kill "$APP" 2>/dev/null; sleep 2; }
launch() { setsid nohup flatpak run "$APP" >>"$OUT/$1" 2>&1 & sleep 22; }
scroll_down() { for _ in 1 2 3; do sudo -n python3 ~/lab/touchinj.py fling 360 1100 360 300 10 30 >>"$LOG" 2>&1; sleep 1; done; sleep 2; }

say "=== dev5 $(date -Is) ==="
kill_app
rm -rf ~/.var/app/"$APP"; dconf reset -f /tech/livingonlinux/gnostr/ 2>/dev/null
cat "$NSECF" | flatpak run --command=python3 "$APP" -c "
import sys; sys.path.insert(0, '/app/share')
from gi.repository import Gio
Gio.Resource.load('/app/share/gnostr.gresource')._register()
from gnostr.key_manager import KeyManager
print('SEEDED' if KeyManager.save_key(sys.stdin.read().strip()) else 'SEED_FAILED')
" 2>>"$LOG" | grep -E "SEEDED|SEED_FAILED" | tee -a "$LOG"

launch a-friendly.log
python3 /tmp/vocab_device_atspi.py unnamed 0 >>"$LOG" 2>&1; sleep 3
python3 /tmp/vocab_device_atspi.py clicklast Network >>"$LOG" 2>&1; sleep 2
scroll_down
shot A7-friendly-advanced.png
kill_app

gs set "$APP" show-technical-names true
launch b-technical.log
python3 /tmp/vocab_device_atspi.py unnamed 0 >>"$LOG" 2>&1; sleep 3
python3 /tmp/vocab_device_atspi.py clicklast Network >>"$LOG" 2>&1; sleep 2
scroll_down
shot B7-technical-advanced.png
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
say "rig restored; done"
