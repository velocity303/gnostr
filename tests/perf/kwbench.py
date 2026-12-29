"""KWV1 word-rung benchmark + V6 equivalence harness (keyword-filter-v1 §5).

Corpus generators are ported BYTE-IDENTICAL from
docs/evidence/keyword-filter-v1_kwbench.py (the researcher's FLX1/host
bench) so pre/post migration numbers stay comparable against
keyword-filter-v1_host_bench.json and the librem5 run logs. Unlike the
research bench — which mirrored the rung inline — this drives the REAL
gnostr.nip51.mute_state_match twice per size: shipped loop (no snapshot)
vs WordSnapshot pre-warm, and asserts V6 (identical hit/no-hit AND same
first word, per event) before timing.

Standalone:
    python3 tests/perf/kwbench.py [--json out.json] [--sizes 100,500,1500]
                                  [--reps 3] [--events 200]
pytest gate (B5, x86): tests/perf/test_word_budget.py imports run_bench().
"""

import argparse
import json
import os
import random
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.abspath(os.path.join(_HERE, "..", "..", "src"))

if "pytest" in sys.modules or "gnostr" in sys.modules:
    # under pytest: conftest already mocked gi, the real package imports.
    from gnostr import nip51
else:
    # standalone outside pytest: the real gnostr/__init__ pulls GTK
    # templates needing a compiled GResource — nip51 itself is GTK-free,
    # so stub the package (house tier-2 trick) and import the module only.
    _pkg = __import__("types").ModuleType("gnostr")
    _pkg.__path__ = [os.path.join(_SRC, "gnostr")]
    sys.modules["gnostr"] = _pkg
    from gnostr import nip51

mute_state_match = nip51.mute_state_match
state_with_word_snapshot = nip51.state_with_word_snapshot
word_snapshot = nip51.word_snapshot

rnd = random.Random(1337)

# ---- word lists (byte-identical to the research bench) --------------------
LATIN_WORDS = [
    "spam",
    "scam",
    "giveaway",
    "crypto pump",
    "free money",
    "click here",
    "subscribe now",
    "dm for price",
    "fakefans01",
    "fakehub02",
    "xxx",
    "nude",
    "nudes",
    "fake tape03",
    "escort",
    "kinky",
    "bdsm",
    "orgy",
    "fakebadword04",
    "naughtyfake05",
    "rape",
    "rapist",
    "molest",
    "creepfake06",
    "negro",
    "fag",
    "retard",
    "spic",
    "kike",
    "coon",
    "shockfake07",
    "slut",
    "badfake08",
    "cunt",
]
AR_WORDS = [
    "مثابر",
    "خبيث",
    "استغلال",
    "احتيال",
    "فيكبادو",
    "مواقع",
    "تحرش",
    "قمار",
    "مخدرات",
    "نوشيفاك",
]


def make_words(n):
    words = []
    i = 0
    while len(words) < n:
        base = LATIN_WORDS[i % len(LATIN_WORDS)]
        w = base if i < len(LATIN_WORDS) else f"{base}{i}"
        if w not in words:
            words.append(w)
        i += 1
    j = 0
    while len(words) < n + len(AR_WORDS):
        base = AR_WORDS[j % len(AR_WORDS)]
        w = base if j < len(AR_WORDS) else f"{base}{j}"
        if w not in words:
            words.append(w)
        j += 1
    return sorted(words)


# ---- corpus (byte-identical to the research bench) -------------------------
EN_SNIPPETS = [
    "Just shipped a new release of the app after three weeks of work.",
    "The weather in Sarasota is perfect today, took the kids to the beach.",
    "Check out this article on systemd user services and lingering.",
    "class pass assessment — substring false positive probe for ass hell tit.",
    "Nostr relay operators should rate limit registration per NIP-13.",
    "Made sourdough again; the crumb finally opened up this time.",
    "buy!!! now spam probe with punctuation attached to catch token matchers.",
    "GTK4 libadwaita list rows finally scroll smoothly on mobile.",
]
AR_SNIPPETS = [
    "منشور عادي عن البرميات الحرة ومصدرها المفتوح.",
    "هذا منشور يحتوي على كلمة مُثابر مع التشكيل لاختبار التطبيع.",
    "المثابر على العمل مفتاح النجاح — صيغة ال التعريف.",
    "وبالمثابر تصل إلى الهدف — سلسلة بادئات موصولة.",
    "منشور عن الاحتيال المالي وكيفية تجنبه.",
    "يكتب المستخدم عن لينكس وهندسة البرمجيات هذا الأسبوع.",
]


def make_events(n):
    evs = []
    for i in range(n):
        if i % 4 == 0:
            body = " ".join(rnd.choice(AR_SNIPPETS) for _ in range(2))
        else:
            body = " ".join(rnd.choice(EN_SNIPPETS) for _ in range(3))
        evs.append(
            {
                "id": f"{i:064x}",
                "pubkey": "a" * 64,
                "kind": 1,
                "content": body[:600],
                "tags": [],
            }
        )
    return evs


# ---- timing -----------------------------------------------------------------
def bench_match(state, evs, reps=3):
    """ms/event through the REAL mute_state_match + total hits (across reps)."""
    t0 = time.perf_counter()
    hits = 0
    for _ in range(reps):
        for ev in evs:
            if mute_state_match(state, ev):
                hits += 1
    return (time.perf_counter() - t0) / reps / len(evs) * 1000, hits


def v6_compare(words, evs):
    """(identical, first_mismatch). shipped loop vs WordSnapshot pre-warm,
    full mute_state_match on both sides — verdict AND first word per event."""
    shipped = {"word": words}
    prewarmed = state_with_word_snapshot({"word": words})
    for ev in evs:
        a = mute_state_match(shipped, ev)
        b = mute_state_match(prewarmed, ev)
        if a != b:
            return False, {
                "id": ev["id"],
                "shipped": list(a) if a else None,
                "prewarmed": list(b) if b else None,
            }
    return True, None


def run_bench(sizes=(100, 500, 1500), reps=3, n_events=200):
    evs = make_events(n_events)
    avg_len = sum(len(e["content"]) for e in evs) / len(evs)
    out = {
        "avg_content_len": round(avg_len, 1),
        "n_events": len(evs),
        "python": sys.version.split()[0],
        "reps": reps,
        "results": {},
    }
    for n in sizes:
        words = make_words(n)
        shipped = {"word": words}
        t0 = time.perf_counter()
        prewarmed = state_with_word_snapshot({"word": words})
        build_ms = (time.perf_counter() - t0) * 1000
        identical, mismatch = v6_compare(words, evs)
        ms_ship, hits_ship = bench_match(shipped, evs, reps)
        ms_pre, hits_pre = bench_match(prewarmed, evs, reps)
        out["results"][f"words_{n}"] = {
            "shipped_per_event_ms": round(ms_ship, 3),
            "prewarm_per_event_ms": round(ms_pre, 3),
            "prewarm_build_ms": round(build_ms, 3),
            "shipped_hits": hits_ship,
            "prewarm_hits": hits_pre,
            "v6_identical": identical,
            "v6_mismatch": mismatch,
        }
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", metavar="PATH", help="write the report here")
    ap.add_argument(
        "--sizes", default="100,500,1500", help="comma-separated word-list sizes"
    )
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--events", type=int, default=200)
    args = ap.parse_args(argv)
    sizes = tuple(int(s) for s in args.sizes.split(","))
    out = run_bench(sizes=sizes, reps=args.reps, n_events=args.events)
    text = json.dumps(out, indent=1, ensure_ascii=False)
    print(text)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    bad = [k for k, r in out["results"].items() if not r["v6_identical"]]
    if bad:
        print(f"V6 EQUIVALENCE FAILED at: {', '.join(bad)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
