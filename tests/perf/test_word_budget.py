"""B5 perf guard (keyword-filter-v1 §5): the WordSnapshot pre-warm must keep
the word rung inside budget on x86. Thresholds calibrated against
docs/evidence/keyword-filter-v1_host_bench.json (prewarm at 500 words
measured 0.074 ms/event on this host class — the 0.3 ms limit keeps ~4x
headroom while still catching a regression that re-normalizes per event).

The phone budget (B1: <= 1.5 ms/event at 1500 words on the FLX1) is
measured on-device with the SAME script:
    python3 tests/perf/kwbench.py --sizes 1500 --json <out>
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from kwbench import run_bench  # noqa: E402


def test_prewarm_budget_500_words():
    out = run_bench(sizes=(500,), reps=3)
    res = out["results"]["words_500"]
    assert res["v6_identical"], f"V6 mismatch: {res['v6_mismatch']}"
    assert res["prewarm_hits"] == res["shipped_hits"]
    assert res["prewarm_per_event_ms"] <= 0.3, (
        f"B5 budget blown: prewarm {res['prewarm_per_event_ms']} ms/event "
        f"at 500 words (limit 0.3 ms)"
    )


def test_prewarm_beats_shipped_at_1500_words():
    # The point of the pre-warm: at big-list size the snapshot path must
    # beat the shipped per-event normalize_text loop (host bench measured
    # 1.96 vs 0.201 ms/event — a regression to per-event normalization
    # flips this).
    out = run_bench(sizes=(1500,), reps=1)
    res = out["results"]["words_1500"]
    assert res["v6_identical"], f"V6 mismatch: {res['v6_mismatch']}"
    assert res["prewarm_per_event_ms"] < res["shipped_per_event_ms"], (
        f"prewarm {res['prewarm_per_event_ms']} ms/event is not faster than "
        f"shipped {res['shipped_per_event_ms']} ms/event at 1500 words"
    )
