#!/usr/bin/env bash
# NIPW-UA vocabulary evidence: real flatpak runs + real Gio.Settings probes.
#
# Every run gets a PRIVATE config/data home inside the sandbox
# (HOME/XDG_* under /tmp/run, GSETTINGS_BACKEND=keyfile), so each invocation
# sees true first-install state and nothing is written into the user's
# installed ~/.var/app/<id> tree. Screenshots are taken on a 1280x800 desktop
# display and a 540x1170 phone display (the app's own monitor-width<600
# discriminator fires there) in both toggle states.
#
# Usage:  cd <repo> && bash tools/vocab_evidence.sh
# Needs:  flatpak-builder, Xvfb, ImageMagick `import`, and a built build_dir/
#         (flatpak-builder build build_dir tech.livingonlinux.gnostr.json).
# --disable-rofiles-fuse keeps the read-only overlay from wedging when an
# interrupted run leaves a stale mount behind.
# Run matrix: probes (fresh desktop / fresh phone / 540px display detection),
# then app runs (desktop technical -> friendly -> technical; phone friendly
# -> technical), two frames each, all written to evidence/.
set -u
G=$(cd "$(dirname "$0")/.." && pwd)
E=$G/evidence
MAN=tech.livingonlinux.gnostr.json
APPID=tech.livingonlinux.gnostr
mkdir -p "$E"
for m in $(mount | grep -o '/[^ ]*rofiles[^ ]*'); do fusermount3 -u "$m" 2>/dev/null; done
# drop the blank frames v3 produced for the runs that failed to spawn
find "$E" -name "*.png" -size -2k -delete
cp "$G/tools/vocab_probe.py" "$G/build_dir/files/vocab_probe.py"

Xvfb :99 -screen 0 1280x800x24 >/dev/null 2>&1 & XP_DESKTOP=$!
Xvfb :98 -screen 0 540x1170x24 >/dev/null 2>&1 & XP_PHONE=$!
sleep 3

ISO='export HOME=/tmp/run XDG_CONFIG_HOME=/tmp/run/config XDG_DATA_HOME=/tmp/run/data XDG_CACHE_HOME=/tmp/run/cache GSETTINGS_BACKEND=keyfile'
RUN="flatpak-builder --disable-rofiles-fuse --run build_dir $MAN"

run_capture() { # label display pre_command
  local label=$1 disp=$2 pre=$3
  {
    echo "=== $label (DISPLAY=$disp) ==="
    echo "screen: $(DISPLAY=$disp xrandr 2>/dev/null | grep -m1 '\*')"
  } >"$E/$label.log"
  ( cd "$G" && DISPLAY=$disp timeout 80 $RUN \
      bash -c "rm -rf /tmp/run; mkdir -p /tmp/run; $ISO; $pre; exec /app/bin/gnostr" ) \
      >>"$E/$label.log" 2>&1 &
  local pid=$!
  sleep 24; shot "${label}_a" "$disp"
  sleep 14; shot "${label}_b" "$disp"
  wait $pid
  echo "$label app-exit=$?" >>"$E/summary.txt"
  clean_rofiles
}

shot() {
  DISPLAY="$2" import -window root -silent "$E/$1.png" 2>>"$E/shot.log" \
    && echo "shot $1 ok" >>"$E/summary.txt" || echo "shot $1 FAILED" >>"$E/summary.txt"
}

# A timed-out run can leave its read-only rofiles-fuse overlay mounted; the
# next --run then fails to spawn ("failed to access mountpoint … Permission
# denied"). Unmount between runs so every capture is independent.
clean_rofiles() {
  for m in $(mount | grep -o '/[^ ]*rofiles[^ ]*'); do fusermount3 -u "$m" 2>/dev/null; done
  sleep 1
}

# in-app form-factor detection on a 540px-wide screen: register the compiled
# gresource first (importing gnostr pulls the Gtk.Template widgets)
{
  echo "=== probe phone display-detect (540px) ==="
  ( cd "$G" && DISPLAY=:98 timeout 60 $RUN bash -c "
    $ISO
    PYTHONPATH=/app/share python3 - <<'PY'
import gi
gi.require_version('Gtk', '4.0')
from gi.repository import Gio, Gdk
Gio.resources_register(Gio.Resource.load('/app/share/gnostr.gresource'))
from gnostr import vocab
mon = Gdk.Display.get_default().get_monitors().get_item(0).get_geometry()
print('monitor width:', mon.get_width())
vocab.ensure_defaults(is_phone=mon.get_width() < 600)
print('form factor:', vocab.form_factor())
print('show_technical_names():', vocab.show_technical_names())
print('page title:', vocab.text('relays_page_title'))
print('copy action:', vocab.text('copy_npub_label'))
PY
  " )
} >"$E/probe_phone_display_detect.log" 2>&1
echo "probe_phone_display_detect exit=$?" >>"$E/summary.txt"

run_capture desktop_friendly :99 \
  "gsettings set $APPID show-technical-names false; gsettings get $APPID show-technical-names"
run_capture phone_first_install_friendly :98 \
  "gsettings get $APPID show-technical-names; gsettings get $APPID vocab-defaults-applied"
run_capture phone_technical :98 \
  "gsettings set $APPID show-technical-names true; gsettings get $APPID show-technical-names"


run_capture desktop_first_install_technical :99 \
  "gsettings get $APPID show-technical-names; gsettings get $APPID vocab-defaults-applied"
run_capture desktop_back_to_technical :99 \
  "gsettings set $APPID show-technical-names true; gsettings get $APPID show-technical-names"

sandbox() { local label=$1; shift; ( cd "$G" && timeout 90 $RUN bash -c "rm -rf /tmp/run; mkdir -p /tmp/run; $ISO; $*" ) >"$E/$label.log" 2>&1; echo "$label exit=$?" >>"$E/summary.txt"; }
sandbox probe_desktop_first_install "PYTHONPATH=/app/share python3 /app/vocab_probe.py desktop"
sandbox probe_phone_first_install   "PYTHONPATH=/app/share python3 /app/vocab_probe.py phone"

kill $XP_DESKTOP $XP_PHONE 2>/dev/null
for m in $(mount | grep -o '/[^ ]*rofiles[^ ]*'); do fusermount3 -u "$m" 2>/dev/null; done
echo "done-v4" >>"$E/summary.txt"
