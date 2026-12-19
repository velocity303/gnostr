#!/usr/bin/env bash
# GNOSTR-BOLT11 evidence driver: runs the tier-2 real-GTK invoice-card
# harness under xvfb and captures one frame per step marker the harness
# raises (step-N -> shot-N.png -> ack-N).
#
#   step 1: payable cards (live invoices when bolt11-live.json is present)
#   step 2: confirm sheet (the payment boundary — nothing paid yet)
#   step 3: QR dialog (segno matrix on a DrawingArea)
#   step 4: no-amount invoice confirm sheet (amount entry)
#
# Usage: tools/bolt11_evidence.sh <out-dir>
# Optional env: GNOSTR_BOLT11_JSON=<path> (self-minted TEST-node invoices).
set -euo pipefail

OUT="${1:?usage: bolt11_evidence.sh <out-dir>}"
HERE="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$OUT"
rm -f "$OUT"/step-* "$OUT"/ack-* "$OUT"/shot-*.png
export GNOSTR_SHOTS_DIR="$OUT"

# Self-wrap under xvfb when no display exists (host python3 must carry gi+segno).
if [ -z "${DISPLAY:-}" ] && [ -z "${WAYLAND_DISPLAY:-}" ]; then
  exec xvfb-run -a -s "-screen 0 1280x800x24" bash "$0" "$@"
fi

"${GNOSTR_PYTHON:-/usr/bin/python3}" "$HERE/tests/test_invoice_card_gtk_real.py" &
HARNESS=$!

steps="${GNOSTR_EVIDENCE_STEPS:-1 2 3 4}"
for n in $steps; do
  got=0
  for _ in $(seq 1 600); do
    [ -f "$OUT/step-$n" ] && { got=1; break; }
    # Harness finished before raising this marker (e.g. vector mode has no
    # step-4 zero-amount frame): step-$n is optional, stop the driver loop.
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
if [ "$RC" -eq 0 ] && [ "$SHOTS" -ge 3 ]; then
  echo "EVIDENCE_OK -> $OUT"
else
  echo "EVIDENCE_FAILED"
  exit 1
fi
