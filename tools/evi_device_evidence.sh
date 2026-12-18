#!/bin/bash
# GNOSTR-EVI phone-evidence host runner (Librem 5 phosh rig, run as purism).
# Launches the in-flatpak driver, photographs each marker with grim at the
# device's native 720px resolution, writes a run log.
set -u
LAB=/home/purism/lab/evi
TREE=/home/purism/lab/evi-tree
rm -rf "$LAB" && mkdir -p "$LAB"
export XDG_RUNTIME_DIR=/run/user/1000
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus
export WAYLAND_DISPLAY=wayland-0
export GNOSTR_TREE=$TREE

echo "bl_power=$(cat /sys/class/backlight/*/bl_power 2>/dev/null)" | tee "$LAB/run.log"

flatpak run --filesystem=home --command=python3 tech.livingonlinux.gnostr \
  /home/purism/lab/evi_device_evidence.py "$LAB" > "$LAB/driver.log" 2>&1 &
DRV=$!

waitmark() {
  for _ in $(seq 1 120); do [ -f "$LAB/$1" ] && return 0; sleep 0.1; done
  return 1
}
shot() {
  sleep 0.7
  if grim "$LAB/$2.png" 2>>"$LAB/run.log"; then
    echo "SHOT $2 $(stat -c%s "$LAB/$2.png")" >> "$LAB/run.log"
  else
    echo "SHOTFAIL $2" >> "$LAB/run.log"
  fi
}

for m in m1_menu m2_dialog m3_details m4_tampered; do
  case $m in
    m1_menu) name=01_menu ;;
    m2_dialog) name=02_dialog ;;
    m3_details) name=03_details ;;
    m4_tampered) name=04_tampered ;;
  esac
  if waitmark "$m"; then shot x "$name"; else echo "MARKTIMEOUT $m" >> "$LAB/run.log"; fi
done

wait $DRV
RC=$?
echo "DRIVER_RC=$RC" >> "$LAB/run.log"
tail -6 "$LAB/driver.log" >> "$LAB/run.log"
echo "bl_power_after=$(cat /sys/class/backlight/*/bl_power 2>/dev/null)" >> "$LAB/run.log"
sha256sum "$LAB"/*.png >> "$LAB/run.log" 2>/dev/null
[ -f "$LAB/m5_done" ] && echo "RUN_COMPLETE" >> "$LAB/run.log"
exit $RC
