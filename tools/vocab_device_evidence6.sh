#!/usr/bin/env bash
# vocab_device_evidence6.sh — Librem 5 login dialog + Settings (Account tab)
# in both toggle states, using scoped AT-SPI clicks (tools/vocab_device_atspi.py).
# Supersedes vocab_device_evidence2.sh (its unscoped clicks matched labels
# behind the dialogs and captured the wrong frames).
set -uo pipefail
APP=tech.livingonlinux.gnostr
NSECF=$HOME/nsec.txt
AT=/tmp/vocab_device_atspi.py
export XDG_RUNTIME_DIR=/run/user/1000 WAYLAND_DISPLAY=wayland-0
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus
OUT=$HOME/lab/vocab-device6; mkdir -p "$OUT"; LOG="$OUT/evidence.log"; : >"$LOG"
say() { echo "[dev6] $*" | tee -a "$LOG"; }
gs() { flatpak run --command=gsettings "$APP" "$@" 2>>"$LOG"; }
shot() { grim "$OUT/$1"; say "frame $1 ($(stat -c%s "$OUT/$1") bytes)"; }
kill_app() { flatpak kill "$APP" 2>/dev/null; sleep 2; }
launch() { setsid nohup flatpak run "$APP" >>"$OUT/$1" 2>&1 & sleep 22; }

say "=== dev6 $(date -Is) ==="
kill_app
rm -rf ~/.var/app/"$APP"; dconf reset -f /tech/livingonlinux/gnostr/ 2>/dev/null

# friendly (fresh mobile install defaults to friendly): login dialog
launch a-friendly.log
say "mode=$(gs get "$APP" show-technical-names)"
python3 "$AT" click Login >>"$LOG" 2>&1; sleep 6
python3 "$AT" windows >>"$LOG" 2>&1
shot A3-friendly-login.png
kill_app

# technical: login dialog
gs set "$APP" show-technical-names true
launch b-technical.log
python3 "$AT" click Login >>"$LOG" 2>&1; sleep 6
python3 "$AT" windows >>"$LOG" 2>&1
shot B3-technical-login.png
kill_app

# logged in, technical: Settings gear -> Account tab (Relays tab label visible)
cat "$NSECF" | flatpak run --command=python3 "$APP" -c "
import sys; sys.path.insert(0, '/app/share')
from gi.repository import Gio
Gio.Resource.load('/app/share/gnostr.gresource')._register()
from gnostr.key_manager import KeyManager
print('SEEDED' if KeyManager.save_key(sys.stdin.read().strip()) else 'SEED_FAILED')
" 2>>"$LOG" | grep -E "SEEDED|SEED_FAILED" | tee -a "$LOG"
launch c-technical-logged.log
python3 "$AT" unnamed 0 >>"$LOG" 2>&1; sleep 3
python3 "$AT" windows >>"$LOG" 2>&1
shot B4-technical-settings.png
kill_app

# friendly: same view (Servers tab label visible)
gs set "$APP" show-technical-names false
launch d-friendly-logged.log
python3 "$AT" unnamed 0 >>"$LOG" 2>&1; sleep 3
python3 "$AT" windows >>"$LOG" 2>&1
shot A4-friendly-settings.png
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
