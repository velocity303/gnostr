#!/usr/bin/env bash
# GNOSTR-FILES-EVID (t_a67dca10): host-side grim capture loop for the
# Librem 5 My Files run. Standalone file (attempt 1's inline systemd-run
# quoting collapsed the marker handshake -> shot-.png, zero named shots).
# Marker protocol: driver writes $LAB/step-<name>; we wait for it to appear,
# settle, grim to shot-<name>.png atomically (.part + mv).
set -u
LAB="$HOME/lab/evid-files"
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"
while :; do
  for m in "$LAB"/step-*; do
    [ -e "$m" ] || continue
    n=$(basename "$m"); n=${n#step-}
    [ -n "$n" ] || continue
    [ -e "$LAB/shot-$n.png" ] && continue
    sleep 1.2
    grim "$LAB/shot-$n.png.part" 2>/dev/null && mv "$LAB/shot-$n.png.part" "$LAB/shot-$n.png"
  done
  sleep 0.3
done
