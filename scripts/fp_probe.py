#!/usr/bin/env python3
"""FP probe — keyword-filter-v1 curator tooling (spec docs/specs/keyword-filter-v1.md §3.4, §10).

Substring matching is locked (§3.1), so a preset word can accidentally fire
inside an unrelated longer word ("ass" in "class"). Publication policy:

  * every preset word MUST be >=5 letters or carry a space anchor
    (multi-word phrases cannot be satisfied accidentally), and
  * every preset word is run against a corpus; a word with >=3 ACCIDENTAL
    substring hits fails publication review.

A hit is a corpus word c != w that contains w. A hit is NOT accidental when:
  - c is an inflected form of w (English suffixes, Arabic prefix chain:
    ال/و/ب/ف/ك/ل — same word, not a false positive; cf. spec V2/V3),
  - c is itself a preset word in any shipped list (intentional overlap),
  - c is allowlisted in fp-allowlist.json (curator-reviewed overlap; the
    allowlist IS the review record — keep it small and justified).

Corpus: scripts/fp-corpus/{en,ar}.txt — NOT committed (curator-key-ops-v1 §7:
no offensive words in the tree; the frequency lists contain them). Fetch with
`make fp-corpus` (hermitdave/FrequencyWords, MIT; raw "word count" lines are
parsed directly). Plus /usr/share/dict/* when present. The publication gate
(spec §10: "100k-word corpus") runs on a curator machine with a system dict
and MUST pass --strict-corpus; CI passes synthetic corpora via --corpus.

Usage:
  python3 scripts/fp_probe.py                     # probe shipped presets
  python3 scripts/fp_probe.py --strict-corpus     # publication gate (>=100k)
  python3 scripts/fp_probe.py --show word,word    # only report these words
Exit 0 = all words pass; exit 1 = policy violation or >=3 accidental hits.
"""

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
WORDLISTS = os.path.join(REPO, "data", "wordlists")
BUNDLED_CORPORA = [
    os.path.join(HERE, "fp-corpus", "en.txt"),
    os.path.join(HERE, "fp-corpus", "ar.txt"),
]
DICT_DIRS = ["/usr/share/dict"]
DICT_FILES = ["words", "american-english", "british-english"]
ALLOWLIST_PATH = os.path.join(WORDLISTS, "fp-allowlist.json")
MAX_ACCIDENTAL = 3  # >=3 accidental hits fails publication (spec §10)
MIN_LETTERS = 5  # §3.4: >=5 letters or anchored

# English inflectional suffixes: "fakebadwords" containing "fakebadword" is
# the same word.
_EN_SUFFIXES = {"s", "es", "ed", "ing", "er", "ers", "est", "ly", "y", "ies", "d"}
# Arabic function letters attach as prefixes (spec §3.1); stripping the chain
# back to w proves the hit is the same word with prefixes, not a foreign word.
_AR_PREFIXES = (
    "",
    "و",
    "ب",
    "ف",
    "ك",
    "ل",
    "ال",
    "وال",
    "بال",
    "فال",
    "كال",
    "وب",
    "فل",
    "بل",
    "وبال",
)


def casefold(word):
    return word.strip().casefold()


def is_anchored(word):
    """Space anchor: multi-word phrases cannot occur accidentally inside one word."""
    return " " in word


def letter_count(word):
    return sum(1 for ch in word if ch.isalpha())


def policy_ok(word):
    """§3.4: >=5 letters or anchored."""
    return is_anchored(word) or letter_count(word) >= MIN_LETTERS


def same_word_variant(word, corpus_word):
    """True when corpus_word is word + inflection/prefix chain (not accidental)."""
    if corpus_word == word:
        return True
    if corpus_word.startswith(word):
        rest = corpus_word[len(word) :]
        if rest in _EN_SUFFIXES:
            return True
        # Arabic suffixes: ـها/ـه/ـهم/ـنا possessives on the same stem.
        if (
            rest
            and all(ch in "هاومهتني" for ch in rest)
            and any("؀" <= ch <= "ۿ" for ch in word)
        ):
            return True
    if any("؀" <= ch <= "ۿ" for ch in corpus_word):
        for prefix in _AR_PREFIXES:
            if corpus_word.startswith(prefix) and corpus_word[len(prefix) :] == word:
                return True
    return False


def load_corpus(extra_paths=None):
    words = set()
    paths = list(BUNDLED_CORPORA)
    if not any(os.path.isfile(p) for p in paths) and not any(
        os.path.isdir(d) for d in DICT_DIRS
    ):
        print(
            "warning: no FP corpus found — run `make fp-corpus` (not committed,"
            " §7 word-free tree); probing against dict only",
            file=sys.stderr,
        )
    for d in DICT_DIRS:
        if os.path.isdir(d):
            for name in DICT_FILES:
                p = os.path.join(d, name)
                if os.path.isfile(p):
                    paths.append(p)
    paths.extend(extra_paths or [])
    for p in paths:
        if not os.path.isfile(p):
            continue
        with open(p, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                w = casefold(line.split()[0] if line.split() else "")
                if w:
                    words.add(w)
    return words


def load_presets(presets_dir=WORDLISTS):
    with open(os.path.join(presets_dir, "presets.json"), encoding="utf-8") as fh:
        manifest = json.load(fh)
    out = []
    for entry in manifest:
        path = os.path.join(presets_dir, entry["words_file"])
        with open(path, encoding="utf-8") as fh:
            words = json.load(fh)
        out.append((entry, [casefold(w) for w in words]))
    return out


def load_allowlist(path=None):
    """fp-allowlist.json: {preset_word: {"words": [corpus_word...], "reason": str}}.

    The allowlist IS the curator review record: every entry names the
    accidental-hit family and why the overlap is acceptable. Keep it small.
    """
    path = path or ALLOWLIST_PATH
    if not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        return {
            k: set(casefold(x) for x in v["words"]) for k, v in json.load(fh).items()
        }


def probe_word(word, corpus, all_preset_words, allowlist):
    """Return (policy_ok, sorted accidental hits) for one preset word."""
    ok = policy_ok(word)
    allowed = allowlist.get(word, set())
    accidental = set()
    for c in corpus:
        if (
            word in c
            and not same_word_variant(word, c)
            and c not in all_preset_words
            and c not in allowed
        ):
            accidental.add(c)
    return ok, sorted(accidental)


def run_probe(presets_dir=WORDLISTS, extra_corpus=None, strict_corpus=False, show=None):
    corpus = load_corpus(extra_corpus)
    presets = load_presets(presets_dir)
    allowlist = (
        load_allowlist()
    )  # resolved at call time (module attr may be overridden)
    all_preset_words = set()
    for _, words in presets:
        all_preset_words.update(words)
    report = []
    failed = False
    if strict_corpus and len(corpus) < 100000:
        print(
            f"FATAL: strict corpus gate needs >=100k words, have {len(corpus)} "
            "(install a system dict: /usr/share/dict)"
        )
        return 1
    for entry, words in presets:
        for w in words:
            if show and w not in show:
                continue
            ok, hits = probe_word(w, corpus, all_preset_words, allowlist)
            bad = (not ok) or len(hits) >= MAX_ACCIDENTAL
            failed = failed or bad
            report.append(
                {
                    "preset": entry["slug"],
                    "word": w,
                    "policy_ok": ok,
                    "accidental_hits": hits,
                    "pass": not bad,
                }
            )
    return 0 if not failed else 1, report


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--presets", default=WORDLISTS)
    ap.add_argument(
        "--corpus", action="append", default=None, help="extra corpus file (repeatable)"
    )
    ap.add_argument(
        "--strict-corpus",
        action="store_true",
        help="publication gate: require >=100k-word corpus",
    )
    ap.add_argument("--show", default=None, help="comma-separated words to report only")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)
    show = set(args.show.split(",")) if args.show else None
    result = run_probe(args.presets, args.corpus, args.strict_corpus, show)
    if isinstance(result, int):  # strict-corpus fatal
        return result
    code, report = result
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        for row in report:
            mark = "ok " if row["pass"] else "FAIL"
            print(
                f"{mark} {row['preset']:20s} {row['word']:20s} "
                f"policy={'ok' if row['policy_ok'] else 'TOO-SHORT'} "
                f"accidental={len(row['accidental_hits'])} "
                f"{row['accidental_hits'][:8]}"
            )
    n_fail = sum(1 for r in report if not r["pass"])
    print(
        f"\n{len(report)} words probed, {n_fail} failing "
        f"(>= {MAX_ACCIDENTAL} accidental hits or <{MIN_LETTERS} letters unanchored)"
    )
    return code


if __name__ == "__main__":
    sys.exit(main())
