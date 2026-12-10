#!/usr/bin/env bash
# Host-side orchestrator for the Welcome Wizard device acceptance (spec §5.3).
# Run ON the Librem 5 rig as the desktop user (purism). Requires the branch
# flatpak installed (see build notes) and these two files in /tmp:
#   welcome_device_evidence.py   (in-app phase A)
#   welcome_device_atspi.py      (AT-SPI driver)
#
# Scenario:
#  A fresh install -> real create-account flow -> wizard exactly once, W0-W4,
#    persona Go routing, stage persisted.
#  B restart -> no wizard (once-only).
#  C seeded eligible data + session-count below threshold -> NO reveal.
#  D session-count at threshold -> reveal appears once; Got it dismisses.
#  E restart -> no reveal, no wizard.
#  F Settings shows the Welcome group rows.
#  G kill switch (welcome-wizard-enabled=false + stage reset) -> no wizard.
set -u
APP=tech.livingonlinux.gnostr
LAB=$HOME/lab
EVID=$LAB/welcome-evidence
OUT=$EVID
FAILS=0

say() { echo "== $*"; }
ck() { # ck DESC CMD...
  local desc=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $desc"; else echo "FAIL $desc"; FAILS=$((FAILS+1)); fi
}
shot() { grim "$OUT/$1.png"; echo "shot $1"; }
# NB: pkill -f "$APP" never matches the sandboxed processes (their cmdlines are
# "bwrap --args .. -- gnostr" / "/usr/bin/python3 /app/bin/gnostr"). A stale
# primary instance makes the in-app phase A GApplication remote-activate and
# exit silently (SUMMARY: 0/0). flatpak kill is the proven lever (vocab kit).
kill_app() { flatpak kill "$APP" 2>/dev/null; pkill -f "/app/bin/gnostr" 2>/dev/null; sleep 2; }
launch() { setsid flatpak run "$APP" >/dev/null 2>&1 & sleep 22; }
atspi() { python3 /tmp/welcome_device_atspi.py "$@"; }
gs() { flatpak run --command=gsettings "$APP" "$@"; }

mkdir -p "$EVID"; rm -f "$EVID"/step-* "$EVID"/shot-* "$EVID"/*.png

# hard preflight: no stale instance may survive into Phase A
kill_app
if flatpak ps 2>/dev/null | grep -q "$APP"; then
  echo "FATAL: a $APP instance is still running (flatpak ps); refusing to start"
  exit 1
fi

# ---- capture loop (host side of shot() in the in-app script) --------------
CAP=1
( while [ "$CAP" = 1 ]; do
    for m in "$EVID"/step-*; do
      [ -e "$m" ] || continue
      n=$(basename "$m"); n=${n#step-}
      [ -e "$EVID/shot-$n.png" ] && continue
      sleep 1.2
      grim "$EVID/shot-$n.png.part" 2>/dev/null && mv "$EVID/shot-$n.png.part" "$EVID/shot-$n.png"
    done
    sleep 0.3
  done ) &
CAPPID=$!

# ---- Phase A: fresh install -> create account -> wizard walk ---------------
say "A: fresh state"
kill_app
rm -rf "$HOME/.var/app/$APP"
mkdir -p "$HOME/.var/app/$APP"
say "A: create-account flow + wizard walk"
# NB: each flatpak instance gets a PRIVATE /tmp — the in-app script must be
# staged under $LAB (bind-mounted rw) or the sandbox never sees it.
cp /tmp/welcome_device_evidence.py "$LAB/welcome_device_evidence.py"
flatpak run --command=python3 --filesystem="$LAB":rw --env=EVID_DIR="$EVID" \
  "$APP" "$LAB/welcome_device_evidence.py" >"$EVID/phaseA.log" 2>&1
A_RC=$?
grep -E "^(PASS|FAIL|SUMMARY|EVIDENCE_DONE)" "$EVID/phaseA.log"
[ "$A_RC" = 0 ] || FAILS=$((FAILS+1))

# ---- Phase B: restart -> wizard must NOT reappear --------------------------
say "B: restart, no wizard"
kill_app; launch
ck "B no Welcome frame" atspi noframe Welcome
shot 20-restart-no-wizard

# ---- Phase C: eligible data but session-count below threshold --------------
say "C: seed follows+post, session-count low -> no reveal"
flatpak run --command=python3 "$APP" - <<'PY'
import sys, time
sys.path.insert(1, "/app/share")
from gi.repository import Gio
Gio.Resource.load("/app/share/gnostr.gresource")._register()
from gnostr.database import Database
# The logged-in pubkey is exactly what H3 records in session-account —
# reading it from GSettings avoids any keyring decode (stale rig entries
# made the old KeyManager.load_key() path derive the WRONG pubkey).
pub = Gio.Settings.new("tech.livingonlinux.gnostr").get_string("session-account")
if not pub:
    print("SEED_FAIL: session-account empty — Phase A did not log in")
    sys.exit(1)
db = Database()
for i in range(5):
    db.set_following(pub, "%064x" % (0xA1 + i), True)
post_id = pub[:56] + "0" * 8
db.conn.execute(
    "INSERT OR IGNORE INTO events (id, pubkey, created_at, kind, content, tags, sig)"
    " VALUES (?,?,?,?,?,?,?)",
    (post_id, pub, int(time.time()), 1, "hello device", "[]", "00" * 64),
)
# root-tolerant reply (spec Q3): kind-1 by another author e-tagging my post
db.conn.execute(
    "INSERT OR IGNORE INTO events (id, pubkey, created_at, kind, content, tags, sig)"
    " VALUES (?,?,?,?,?,?,?)",
    (
        "%064x" % 0xB1, "%064x" % 0xA1, int(time.time()), 1,
        "nice first post!", '[["e", "%s"]]' % post_id, "00" * 64,
    ),
)
db.conn.commit()
print("SEEDED pub=" + pub[:12] + "...")
PY
if [ $? -ne 0 ]; then echo "FAIL C seed script"; FAILS=$((FAILS+1)); fi
gs set "$APP" session-count 2
kill_app; launch
sleep 75   # reveal timer is 60 s after login
ck "C no reveal frame below threshold" atspi noframe "About your account"
shot 25-no-reveal-below-threshold

# ---- Phase D: session-count at threshold -> reveal once --------------------
say "D: session-count at threshold -> reveal appears"
gs set "$APP" session-count 4   # login tick makes it 5
kill_app; launch
sleep 75
ck "D reveal frame present" atspi frame "About your account"
shot 30-reveal
atspi clicklast "Got it"
sleep 1
ck "D reveal dismissed by Got it" atspi noframe "About your account"

# ---- Phase E: restart -> no reveal, no wizard ------------------------------
say "E: restart after reveal"
kill_app; launch
sleep 75
ck "E no reveal after restart" atspi noframe "About your account"
ck "E no wizard after restart" atspi noframe Welcome
shot 35-after-reveal

# ---- Phase F: Settings shows the Welcome group -----------------------------
say "F: Settings Welcome group"
atspi unnamed 0   # gear button on the main header
sleep 3
ck "F Re-run welcome row" atspi has "Settings" "Re-run welcome"
ck "F About your account row" atspi has "Settings" "About your account"
shot 40-settings-welcome

# ---- Phase G: kill switch ----------------------------------------------------
say "G: welcome-wizard-enabled=false + stage reset -> no wizard"
gs set "$APP" welcome-wizard-enabled false
gs set "$APP" welcome-stage 0
kill_app; launch
sleep 25
ck "G no wizard with kill switch" atspi noframe Welcome
shot 45-killswitch

kill -0 $CAPPID 2>/dev/null && CAP=0 && kill $CAPPID 2>/dev/null
echo "DEVICE-SUMMARY: FAILS=$FAILS"
[ "$FAILS" = 0 ] && echo DEVICE_PASS || echo DEVICE_FAIL
