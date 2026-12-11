#!/usr/bin/env bash
# NIPW-UA vocabulary evidence, v5: the three runs v3 lost to a stale
# rofiles-fuse mount (left by an interrupted run) and v4 lost to an invalid
# flag. Same recipe as tools/vocab_evidence.sh, minus the bad flag: clean any
# leftover rofiles mounts first, private config home per run, isolated Xvfb
# displays (1280x800 desktop / 540x1170 phone).
set -u
W=/home/james/.hermes/kanban/workspaces/t_c22636df
G=$W/gnostr
E=$W/evidence
MAN=tech.livingonlinux.gnostr.json
APPID=tech.livingonlinux.gnostr
mkdir -p "$E"
for m in $(mount | grep -o '/[^ ]*rofiles[^ ]*'); do fusermount3 -u "$m" 2>/dev/null; done
find "$E" -name "*.png" -size -2k -delete
cp "$W/vocab_probe.py" "$G/build_dir/files/vocab_probe.py"
cp "$W/vocab_display_probe.py" "$G/build_dir/files/vocab_display_probe.py"

Xvfb :99 -screen 0 1280x800x24 >/dev/null 2>&1 & XP_DESKTOP=$!
Xvfb :98 -screen 0 540x1170x24 >/dev/null 2>&1 & XP_PHONE=$!
sleep 3

ISO='export HOME=/tmp/run XDG_CONFIG_HOME=/tmp/run/config XDG_DATA_HOME=/tmp/run/data XDG_CACHE_HOME=/tmp/run/cache GSETTINGS_BACKEND=keyfile'

run_capture() { # label display pre_command
  local label=$1 disp=$2 pre=$3
  {
    echo "=== $label (DISPLAY=$disp) ==="
    echo "screen: $(DISPLAY=$disp xrandr 2>/dev/null | grep -m1 '\*')"
  } >"$E/$label.log"
  ( cd "$G" && DISPLAY=$disp timeout 80 flatpak-builder --run build_dir "$MAN" \
      bash -c "rm -rf /tmp/run; mkdir -p /tmp/run; $ISO; $pre; exec /app/bin/gnostr" ) \
      >>"$E/$label.log" 2>&1 &
  local pid=$!
  sleep 24; shot "${label}_a" "$disp"
  sleep 14; shot "${label}_b" "$disp"
  wait $pid
  echo "$label app-exit=$?" >>"$E/summary.txt"
}

shot() {
  DISPLAY="$2" import -window root -silent "$E/$1.png" 2>>"$E/shot.log" \
    && echo "shot $1 ok" >>"$E/summary.txt" || echo "shot $1 FAILED" >>"$E/summary.txt"
}

{
  echo "=== probe phone display-detect (540px) ==="
  ( cd "$G" && DISPLAY=:98 timeout 60 flatpak-builder --run build_dir "$MAN" \
      bash -c "$ISO; PYTHONPATH=/app/share python3 /app/vocab_display_probe.py" )
} >"$E/probe_phone_display_detect.log" 2>&1
echo "probe_phone_display_detect exit=$?" >>"$E/summary.txt"

run_capture desktop_friendly :99 \
  "gsettings set $APPID show-technical-names false; gsettings get $APPID show-technical-names"
run_capture phone_first_install_friendly :98 \
  "gsettings get $APPID show-technical-names; gsettings get $APPID vocab-defaults-applied"
run_capture phone_technical :98 \
  "gsettings set $APPID show-technical-names true; gsettings get $APPID show-technical-names"

kill $XP_DESKTOP $XP_PHONE 2>/dev/null
for m in $(mount | grep -o '/[^ ]*rofiles[^ ]*'); do fusermount3 -u "$m" 2>/dev/null; done
echo "done-v5" >>"$E/summary.txt"
