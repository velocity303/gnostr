#!/usr/bin/env bash
# GNOSTR-FILES-EVID (t_a67dca10): Librem 5 device run of the My Files
# evidence driver against the installed gn-files-evid flatpak (b5d59c7).
# Launched via systemd-run --user so it survives the ssh session.
set -u
LAB=$HOME/lab/evid-files
APP=tech.livingonlinux.gnostr
BRANCH=gn-files-evid
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"

rm -f "$LAB"/step-* "$LAB"/shot-*.png "$LAB"/run.log "$LAB"/results.json "$LAB"/driver.log 2>/dev/null

# Fresh in-app profile: the run must show the first-launch state.
rm -rf "$HOME/.var/app/$APP"

# No instance may survive between runs.
flatpak kill "$APP" 2>/dev/null
pkill -f "/app/bin/gnostr" 2>/dev/null
# A leftover browser window covered gnostr in run 1 (grim captured it).
flatpak kill org.gnome.Epiphany 2>/dev/null
pkill -f epiphany 2>/dev/null
pkill -f firefox 2>/dev/null
# Wake the display and drop any lock/overview before launching.
gdbus call --session --dest org.gnome.ScreenSaver \
  --object-path /org/gnome/ScreenSaver \
  --method org.gnome.ScreenSaver.SimulateUserActivity 2>/dev/null
sleep 1

# Keep the compositor from blanking during the run (grim would capture black).
IDLE_OLD=$(gsettings get org.gnome.desktop.session idle-delay 2>/dev/null)
gsettings set org.gnome.desktop.session idle-delay 0 2>/dev/null

# grim capture loop as its own manager-owned unit.
systemctl --user stop gnfiles-grim.service 2>/dev/null
systemd-run --user --unit=gnfiles-grim --quiet bash "$HOME/lab/files_grim_loop.sh"
sleep 1

timeout 960 flatpak run \
  --command=python3 \
  --filesystem="$LAB":rw \
  --env=EVID_DIR="$LAB" \
  --env=EVID_PNG="$LAB/upload.png" \
  --env=EVID_DEVICE=librem5 \
  "$APP//$BRANCH" "$LAB/files_evidence.py" > "$LAB/run.log" 2>&1
RC=$?
echo "driver rc=$RC" >> "$LAB/run.log"

systemctl --user stop gnfiles-grim.service 2>/dev/null
gsettings set org.gnome.desktop.session idle-delay "$IDLE_OLD" 2>/dev/null
echo "DONE rc=$RC $(date -Is)" >> "$LAB/run.log"
