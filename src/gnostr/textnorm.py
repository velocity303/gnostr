# src/gnostr/textnorm.py
"""textnorm — shield text normalization (spec nipw2026-1210-spam-rungs-v1).

Pure stdlib (functools + unicodedata + hashlib only), NO GTK, no package
imports —
safe to import from anywhere in the package (listed early in
gnostr/__init__.py). Two consumers:

  * nip51 word mutes: normalize BOTH content and mute word before the
    substring test. This is an ADDITIVE second pass — the shipped
    lowercase-substring pass stays byte-for-byte intact (locked house
    decision, see nip51.py); the normalized pass is only reached when
    the plain pass missed.
  * trust_shield duplicate rung: content_digest is the cross-account
    duplicate key (sha256 of the normalized form), so the same blast
    text with per-account homoglyph casing counts as ONE digest.

Pipeline (fixed order, pinned by
tests/fixtures/nipw2026_1210_spam_rungs_vectors.json):
    NFKC -> NFD + strip combining marks -> casefold -> confusables-lite
    -> collapse whitespace
idempotent: normalize(normalize(x)) == normalize(x) for every pipeline
input (each stage is stable under the later stages; pinned by test).
"""

import functools
import hashlib
import unicodedata

# Confusables-lite: the ~15 Cyrillic/Greek codepoints that actually show up
# in scam-word disguises ("frеe" with Cyrillic ie U+0435 evading a "free"
# mute). Lowercase forms only — casefold() runs BEFORE the map, so uppercase
# homoglyphs fold onto these keys. Deliberately NOT the full Unicode
# confusables table (not in stdlib anyway): auditable, and aggressive
# mapping would mangle legitimate Cyrillic/Greek text the user wants to
# read. Punctuation and emoji are PRESERVED (open question (b): start
# punctuation-preserving, revisit only if emoji-spam evades).
_CONFUSABLES = {
    "\u0430": "a",  # Cyrillic a
    "\u0435": "e",  # Cyrillic ie  <- the spec test vector
    "\u043e": "o",  # Cyrillic o
    "\u0440": "p",  # Cyrillic er
    "\u0441": "c",  # Cyrillic es
    "\u0443": "y",  # Cyrillic u
    "\u0445": "x",  # Cyrillic ha
    "\u0456": "i",  # Cyrillic i (Ukrainian/Byelorussian)
    "\u0455": "s",  # Cyrillic dzelo
    "\u0458": "j",  # Cyrillic je
    "\u04cf": "l",  # Cyrillic palochka
    "\u0501": "d",  # Komi komi d
    "\u03b1": "a",  # Greek alpha
    "\u03bf": "o",  # Greek omicron
    "\u03b9": "i",  # Greek iota
}


def normalize_text(text):
    """Return the shield-normalized form of `text` (see module docstring).
    Non-str input normalizes to "" — the shield loops must never raise on a
    malformed event shape.

    GNOSTR-FLX3 B: results are LRU-cached (defense-in-depth for the
    remaining main-thread call sites: search match, settings preview —
    the feed path no longer normalizes at all, it reads the precomputed
    verdict). Bounded for the FLX1 low-RAM target; the cache holds
    references to strings that are already resident anyway."""
    if not isinstance(text, str):
        return ""
    return _normalize_cached(text)


@functools.lru_cache(maxsize=1024)
def _normalize_cached(text):
    s = unicodedata.normalize("NFKC", text)
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.casefold()
    s = "".join(_CONFUSABLES.get(ch, ch) for ch in s)
    return " ".join(s.split())


def content_digest(content):
    """sha256 hex of normalize_text(content) — the duplicate-rung key."""
    return hashlib.sha256(normalize_text(content).encode("utf-8")).hexdigest()
