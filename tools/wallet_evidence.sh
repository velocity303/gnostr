#!/usr/bin/env bash
# LN-WALLET evidence driver: runs the tier-2 real-GTK wallet-page harness
# under xvfb and captures one frame per step marker the harness raises
# (step-N -> shot-N.png -> ack-N).
#
#   step 1: onboarding page (no NWC configured)
#   step 2: connected panel (balance + redacted sub-label)
#   step 3: confirm sheet (the payment boundary — nothing paid yet)
#   step 4: after confirm (canned error toast + balance refresh)
#
# Usage: tools/wallet_evidence.sh <out-dir>
set -euo pipefail

OUT="${1:?usage: wallet_evidence.sh <out-dir>}"
HERE="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$OUT"
rm -f "$OUT"/step-* "$OUT"/ack-* "$OUT"/shot-*.png
export GNOSTR_SHOTS_DIR="$OUT"

# Self-wrap under xvfb when no display exists (host python3 must carry gi+segno).
if [ -z "${DISPLAY:-}" ] && [ -z "${WAYLAND_DISPLAY:-}" ]; then
  exec xvfb-run -a -s "-screen 0 1280x800x24" bash "$0" "$@"
fi

"${GNOSTR_PYTHON:-/usr/bin/python3}" "$HERE/tests/test_wallet_page_gtk_real.py" &
HARNESS=$!

steps="${GNOSTR_EVIDENCE_STEPS:-1 2 3 4}"
for n in $steps; do
  got=0
  for _ in $(seq 1 600); do
    [ -f "$OUT/step-$n" ] && { got=1; break; }
    kill -0 "$HARNESS" 2>/dev/null || break
    sleep 0.1
  done
  [ "$got" = 1 ] || break
  sleep 0.4  # let the compositor paint the new surface
  import -window root "$OUT/shot-$n.png"
  touch "$OUT/ack-$n"
done

RC=0; wait "$HARNESS" || RC=$?
SHOTS=$(ls "$OUT"/shot-*.png 2>/dev/null | wc -l)
echo "EVIDENCE shots=$SHOTS harness_rc=$RC -> $OUT"
if [ "$RC" -eq 0 ] && [ "$SHOTS" -ge 4 ]; then
  echo "EVIDENCE_OK -> $OUT"
else
  echo "EVIDENCE_FAILED"
  exit 1
fi
