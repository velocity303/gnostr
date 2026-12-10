#!/usr/bin/env bash
# v6: one capture (phone first-install -> friendly) plus the corrected
# 540px display-detection probe, with rofiles cleanup between spawns.
set -u
W=/home/james/.hermes/kanban/workspaces/t_c22636df
G=$W/gnostr
E=$W/evidence
MAN=tech.livingonlinux.gnostr.json
APPID=tech.livingonlinux.gnostr
clean() { for m in $(mount | grep -o '/[^ ]*rofiles[^ ]*'); do fusermount3 -u "$m" 2>/dev/null; done; sleep 2; }
clean
cp "$W/vocab_display_probe.py" "$G/build_dir/files/vocab_display_probe.py"
Xvfb :98 -screen 0 540x1170x24 >/dev/null 2>&1 & XP=$!
sleep 2
ISO='export HOME=/tmp/run XDG_CONFIG_HOME=/tmp/run/config XDG_DATA_HOME=/tmp/run/data XDG_CACHE_HOME=/tmp/run/cache GSETTINGS_BACKEND=keyfile'

{
  echo "=== probe phone display-detect (540px, corrected) ==="
  ( cd "$G" && DISPLAY=:98 timeout 60 flatpak-builder --run build_dir "$MAN" \
      bash -c "$ISO; PYTHONPATH=/app/share python3 /app/vocab_display_probe.py" )
} >"$E/probe_phone_display_detect.log" 2>&1
echo "probe exit=$?" >>"$E/summary.txt"
clean

{
  echo "=== phone_first_install_friendly (DISPLAY=:98) ==="
  echo "screen: $(DISPLAY=:98 xrandr 2>/dev/null | grep -m1 '\*')"
} >"$E/phone_first_install_friendly.log"
( cd "$G" && DISPLAY=:98 timeout 60 flatpak-builder --run build_dir "$MAN" \
    bash -c "rm -rf /tmp/run; mkdir -p /tmp/run; $ISO; gsettings get $APPID show-technical-names; gsettings get $APPID vocab-defaults-applied; exec /app/bin/gnostr" ) \
    >>"$E/phone_first_install_friendly.log" 2>&1 &
PID=$!
sleep 22; DISPLAY=:98 import -window root -silent "$E/phone_first_install_friendly_a.png" 2>>"$E/shot.log" && echo "shot phone_a ok" >>"$E/summary.txt"
sleep 10; DISPLAY=:98 import -window root -silent "$E/phone_first_install_friendly_b.png" 2>>"$E/shot.log" && echo "shot phone_b ok" >>"$E/summary.txt"
wait $PID; echo "phone_first_install_friendly app-exit=$?" >>"$E/summary.txt"
kill $XP 2>/dev/null; clean
echo "done-v6" >>"$E/summary.txt"
