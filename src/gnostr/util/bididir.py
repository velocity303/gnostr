"""Base text direction detection for article rendering (mobile-articles-v1 §2.4).

Pure Unicode Bidi Class rule — the UAX #9 first-strong heuristic, not the
full algorithm: the FIRST character with a STRONG bidi class decides the
document base direction (L -> 'ltr', R or AL -> 'rtl'). AN/EN (Arabic-Indic
and European digits) are WEAK and keep the scan going — an Arabic article
opening with "1979…" is still RTL; every other weak/neutral class
(punctuation, whitespace) keeps scanning too. No strong character at all
-> 'ltr' (the app's default direction; a wrong base-direction guess is a
re-render, never corruption — spec §7 risk row).

GTK-free by contract (util/AGENTS.md): stdlib unicodedata only, pure
function, no cache (the per-event cost is one scan of ≤ MAX_BLOB_CHARS).
"""

import unicodedata

_STRONG_RTL = frozenset({"R", "AL"})


def detect_base_direction(text: str | None) -> str:
    """Return 'rtl' or 'ltr' for `text` (None-safe, first-strong rule).

    V2 vectors (spec §2.4): 'مرحبا بالعالم' -> 'rtl'; 'Hello world' ->
    'ltr'; '   مرحبا' -> 'rtl' (leading whitespace skipped); '' -> 'ltr';
    'x = 1; // code' -> 'ltr'.
    """
    for ch in text or "":
        bidi_class = unicodedata.bidirectional(ch)
        if bidi_class == "L":
            return "ltr"
        if bidi_class in _STRONG_RTL:
            return "rtl"
    return "ltr"
