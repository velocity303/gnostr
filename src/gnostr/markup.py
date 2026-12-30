# src/gnostr/markup.py
"""Markdown-lite subset shared by the composer and the renderer.

Single source of truth for the emphasis subset gnostr emits and renders
(spec: editor-scope-spec (rich editor spec), miku's
gnostr-editor-markup-media-v1). The compose bar and the renderer both read
SUPPORTED_FEATURES, so the bar literally cannot offer what the spec forbids.

Constraints (reference-renderer regex rules, verified against the noteToHtml
lineage so posts render identically in Damus/Amethyst):
- bold ``**x**``, italic ``_x_`` (ecosystem-primary marker; never ``__x__``),
  inline code ``` `x` ```
- emphasis must hug non-whitespace, never nest, never span newlines
- markers inside URLs / nostr: refs are never touched: callers tokenize
  links FIRST and only pass plain-text runs through emphasis_to_pango
- escape FIRST (GLib.markup_escape_text), then apply markers, so user text
  containing ``<`` can never inject markup

Pure stdlib: no GTK imports, unit-testable without a display (same contract
as nostr_utils.py / nip49.py).
"""

import re

# The one place the feature set is written down. Keys are bar button ids;
# values are (open_marker, close_marker). Anything not here is a spec
# non-goal and must not appear in the compose bar.
SUPPORTED_FEATURES = {
    "bold": ("**", "**"),
    "italic": ("_", "_"),
    "code": ("`", "`"),
}

# Emphasis runs: hug non-whitespace on both sides, no newlines inside, no
# nesting (the character classes exclude the marker itself). Applied in a
# single alternation pass so code spans are consumed atomically (markers
# inside `code` stay literal). Underscore emphasis must NOT be intra-word
# (CommonMark rule): snake_case identifiers stay literal — lookarounds on
# word characters, which also covers the string edges.
_EMPHASIS_RE = re.compile(
    r"`(?P<code>[^`\n]+)`"
    r"|\*\*(?P<bold>\S(?:[^*\n]*\S)?)\*\*"
    r"|(?<!\w)_(?P<italic>\S(?:[^_\n]*\S)?)_(?!\w)"
)

# GTK-free copy of the renderer's LINK_REGEX shape (renderer.py:277). The
# spec keeps the copies separate on purpose: a shared constant is a refactor
# outside this slice's blast radius. http(s) only — nostr: refs stay out of
# reader prose (link-enrichment-v1 §4).
_LINK_RE = re.compile(r"(?<!\w)((?:https?://)[^\s]+)")

# Spec §4: trailing sentence punctuation is rstripped from BOTH display and
# href (renderer.py:612 behavior).
_TRAILING_PUNCT = ".,;:!?)"


def _rstrip_link_punct(url):
    """Strip trailing sentence punctuation from a matched URL (spec §4).

    Entity guard: the input is markup-escaped, so a URL-final '&' sits as
    '&amp;' — cutting its ';' would leave a broken entity and Pango would
    reject the WHOLE label markup. Never strip into &amp;/&lt;/&gt;.
    """
    end = len(url)
    while end > 0 and url[end - 1] in _TRAILING_PUNCT:
        candidate = url[: end - 1]
        if candidate.endswith(("&amp", "&lt", "&gt")):
            break
        end -= 1
    return url[:end]


def emphasis_to_pango(escaped_text):
    """Convert the markdown-lite subset to Pango markup.

    Input MUST already be markup-escaped (GLib.markup_escape_text). Returns
    the input unchanged when it contains no markers (fast path). Unknown or
    malformed markers (empty emphasis, unbalanced, spanning newlines) are
    left as literal text — never guessed at.
    """
    if not any(m in escaped_text for pair in SUPPORTED_FEATURES.values() for m in pair):
        return escaped_text

    def repl(m):
        if m.group("code") is not None:
            return f"<tt>{m.group('code')}</tt>"
        if m.group("bold") is not None:
            return f"<b>{m.group('bold')}</b>"
        return f"<i>{m.group('italic')}</i>"

    return _EMPHASIS_RE.sub(repl, escaped_text)


def strip_emphasis(text):
    """Plain-text render of the subset: emphasis markers removed, their body
    kept (``**node**`` -> ``node``). Inverse of emphasis_to_pango's marker
    handling — used by the search preview (§3.3) which renders plain text and
    adds its own <b> highlight. Same never-guess rule: malformed markers stay
    literal."""
    if not any(m in text for pair in SUPPORTED_FEATURES.values() for m in pair):
        return text
    return _EMPHASIS_RE.sub(
        lambda m: m.group("code") or m.group("bold") or m.group("italic"),
        text,
    )


def linkify_to_pango(escaped_text):
    """Markdown-lite PROSE -> Pango with bare http(s) URLs as <a href> links.

    Input MUST already be markup-escaped (GLib.markup_escape_text); this
    never re-escapes. ORDERING CONTRACT (module docstring): links are
    tokenized FIRST and only the non-URL runs pass through
    emphasis_to_pango — markers inside URLs (a_b_c, **x**) are never
    touched. Trailing sentence punctuation is stripped from BOTH display
    and href (link-enrichment-v1 §4, renderer.py:612 behavior).
    """
    if "://" not in escaped_text:
        return emphasis_to_pango(escaped_text)
    parts = []
    pos = 0
    for m in _LINK_RE.finditer(escaped_text):
        parts.append(emphasis_to_pango(escaped_text[pos : m.start()]))
        url = m.group(1)
        clean = _rstrip_link_punct(url)
        # href is attribute context: markup_escape_text leaves '"' raw and
        # one stray quote would break the attribute and the whole parse.
        href = clean.replace('"', "&quot;")
        parts.append('<a href="%s">%s</a>' % (href, clean))
        parts.append(emphasis_to_pango(url[len(clean) :]))
        pos = m.end()
    parts.append(emphasis_to_pango(escaped_text[pos:]))
    return "".join(parts)


def apply_marker(text, start, end, feature):
    """Wrap [start,end) in the feature's markers; caret lands inside when empty.

    Returns (new_text, new_start, new_end) as buffer offsets. Toggling: if the
    selection is already wrapped exactly, the markers are stripped instead —
    the bar button reads as a toggle, matching every rich editor users know.
    """
    open_m, close_m = SUPPORTED_FEATURES[feature]
    # already wrapped exactly -> unwrap
    if (
        start >= len(open_m)
        and text[start - len(open_m) : start] == open_m
        and text[end : end + len(close_m)] == close_m
    ):
        new = text[: start - len(open_m)] + text[start:end] + text[end + len(close_m) :]
        return new, start - len(open_m), end - len(open_m)
    # selection INCLUDES the markers (the state right after a wrap re-selects
    # the whole `**x**` span) -> unwrap the outer pair too, so a second click
    # always toggles off regardless of which side of the marker the caret is on
    if (
        end - start >= len(open_m) + len(close_m)
        and text[start : start + len(open_m)] == open_m
        and text[end - len(close_m) : end] == close_m
    ):
        inner = text[start + len(open_m) : end - len(close_m)]
        return text[:start] + inner + text[end:], start, start + len(inner)
    inner = text[start:end]
    new = text[:start] + open_m + inner + close_m + text[end:]
    if inner:
        return new, start, start + len(open_m) + len(inner) + len(close_m)
    # empty selection: caret between the markers
    return new, start + len(open_m), start + len(open_m)


def insert_at(text, pos, snippet):
    """Insert snippet at pos. Returns (new_text, caret_pos_after)."""
    new = text[:pos] + snippet + text[pos:]
    return new, pos + len(snippet)
