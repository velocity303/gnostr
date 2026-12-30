"""Markdown-lite subset tests (rich editor phase 1).

Pure-function tests over gnostr.markup — no GTK needed (same contract as
test_nip_builders). Table-driven to mirror the reference-renderer rules in
miku's spec: emphasis hugs non-whitespace, never nests, never spans newlines,
never fires intra-word for underscores (snake_case stays literal).
"""

import os
import sys

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
)

from gnostr.markup import (
    SUPPORTED_FEATURES,
    apply_marker,
    emphasis_to_pango,
    insert_at,
    linkify_to_pango,
)

# -- emphasis_to_pango -------------------------------------------------------

PANGO_CASES = [
    # (input (already escaped), expected pango)
    ("**bold**", "<b>bold</b>"),
    ("_italic_", "<i>italic</i>"),
    ("`code`", "<tt>code</tt>"),
    ("a **bold** word", "a <b>bold</b> word"),
    ("**not bold **", "**not bold **"),  # must hug non-whitespace
    ("_not italic _", "_not italic _"),
    ("**a** and **b**", "<b>a</b> and <b>b</b>"),
    ("**multi word bold**", "<b>multi word bold</b>"),
    # no newlines inside emphasis
    ("**cross\nline**", "**cross\nline**"),
    # snake_case: intra-word underscores must NOT italicize
    ("my_var_name", "my_var_name"),
    ("snake_case_identifier stays", "snake_case_identifier stays"),
    # word-adjacent underscore still italic (punctuation boundary)
    ("(_emphasis_)", "(<i>emphasis</i>)"),
    # code span consumed atomically: markers inside stay literal
    ("`**not bold**`", "<tt>**not bold**</tt>"),
    # empty emphasis is not emphasis
    ("****", "****"),
    ("__", "__"),
    # unbalanced markers stay literal
    ("**open only", "**open only"),
    ("no *single* asterisk", "no *single* asterisk"),  # single asterisk: non-goal
    # already-escaped entities pass through untouched
    ("&lt;b&gt;**bold**&lt;/b&gt;", "&lt;b&gt;<b>bold</b>&lt;/b&gt;"),
    # combined
    ("**b** `_i_`", "<b>b</b> <tt>_i_</tt>"),
]


def test_emphasis_table():
    for src, want in PANGO_CASES:
        got = emphasis_to_pango(src)
        assert got == want, f"input {src!r}: want {want!r}, got {got!r}"


def test_no_markers_fast_path():
    assert emphasis_to_pango("plain text, nothing here") == "plain text, nothing here"


def test_supported_features_locked():
    # Spec non-goals must be impossible to offer: exactly these three markers.
    assert SUPPORTED_FEATURES == {
        "bold": ("**", "**"),
        "italic": ("_", "_"),
        "code": ("`", "`"),
    }


# -- apply_marker ------------------------------------------------------------


def test_wrap_selection():
    text = "hello world"
    new, s, e = apply_marker(text, 0, 5, "bold")
    assert new == "**hello** world"
    assert new[s:e] == "**hello**"


def test_empty_selection_caret_inside():
    new, s, e = apply_marker("hello", 5, 5, "bold")
    assert new == "hello****"
    assert s == e == 7  # caret between the markers (after the opening **)


def test_toggle_unwraps():
    new, s, e = apply_marker("**hello**", 2, 7, "bold")
    assert new == "hello"
    assert (s, e) == (0, 5)


def test_toggle_unwraps_marker_inclusive_selection():
    # The state right after a wrap: _apply re-selects the WHOLE **x** span,
    # so the second click sees a selection that INCLUDES the markers.
    new, s, e = apply_marker("**hello** world", 0, 9, "bold")
    assert new == "hello world"
    assert (s, e) == (0, 5)
    # italic/code use the same rule
    assert apply_marker("_hi_", 0, 4, "italic")[0] == "hi"
    assert apply_marker("`hi`", 0, 4, "code")[0] == "hi"


def test_italic_and_code_markers():
    assert apply_marker("hi", 0, 2, "italic")[0] == "_hi_"
    assert apply_marker("hi", 0, 2, "code")[0] == "`hi`"


# -- insert_at ---------------------------------------------------------------


def test_insert_at():
    new, caret = insert_at("ab", 1, "XY")
    assert new == "aXYb"
    assert caret == 3


# -- renderer wiring guard ----------------------------------------------------


def test_renderer_applies_emphasis_to_plain_text():
    """Source scan: every plain-text fragment in renderer.render() must pass
    through emphasis_to_pango(escape(...)). The mocked suite can't execute the
    real render path, so a dropped call would silently ship raw ** markers."""
    import os

    path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "src", "gnostr", "renderer.py"
    )
    src = open(path, encoding="utf-8").read()
    assert "from .markup import emphasis_to_pango" in src
    # Every text_fragments plain-text append is emphasis-processed. Scan with
    # whitespace collapsed so black's line wrapping can't fool a naive match.
    flat = " ".join(src.split())
    assert "(None, GLib.markup_escape_text(" not in flat, (
        "a raw escaped fragment bypasses the emphasis pass"
    )
    import re

    assert len(re.findall(r"emphasis_to_pango\(\s*GLib\.markup_escape_text\(", flat)) >= 6


# -- linkify_to_pango (link-enrichment-v1 §0/§4) -----------------------------

LINKIFY_CASES = [
    # (escaped input, expected pango)
    # §0 vector: URL-internal underscores are NEVER emphasis tokens.
    (
        "see https://example.com/a_b_c end",
        'see <a href="https://example.com/a_b_c">https://example.com/a_b_c</a> end',
    ),
    # no URL: identical to emphasis_to_pango
    ("**bold** text", "<b>bold</b> text"),
    ("plain text", "plain text"),
    # emphasis OUTSIDE the URL still applies
    ("**bold** https://x.com", '<b>bold</b> <a href="https://x.com">https://x.com</a>'),
    # trailing sentence punctuation stripped from BOTH display and href
    # (spec §4 set: . , ; : ! ? ))
    (
        "see https://example.com/x.",
        'see <a href="https://example.com/x">https://example.com/x</a>.',
    ),
    (
        "https://a.example/c!!",
        '<a href="https://a.example/c">https://a.example/c</a>!!',
    ),
    ("https://a.example/c:", '<a href="https://a.example/c">https://a.example/c</a>:'),
    (
        "(https://a.example/c)",
        '(<a href="https://a.example/c">https://a.example/c</a>)',
    ),
    # interior punctuation is part of the URL, never stripped
    (
        "https://example.com/a.b?x=1#frag",
        '<a href="https://example.com/a.b?x=1#frag">'
        "https://example.com/a.b?x=1#frag</a>",
    ),
    # escaped input contract: & stays &amp; in href (no double-escape)
    (
        "https://e.com/?a=1&amp;b=2",
        '<a href="https://e.com/?a=1&amp;b=2">https://e.com/?a=1&amp;b=2</a>',
    ),
    # entity guard: a URL-final '&' sits as '&amp;' — its ';' is NOT
    # sentence punctuation (stripping it would break the whole label parse)
    (
        "https://e.com/?a=1&amp;",
        '<a href="https://e.com/?a=1&amp;">https://e.com/?a=1&amp;</a>',
    ),
    # markers inside URLs are never touched (ordering contract)
    ("https://e.com/a**b", '<a href="https://e.com/a**b">https://e.com/a**b</a>'),
    ("https://e.com/_x_", '<a href="https://e.com/_x_">https://e.com/_x_</a>'),
    # scheme required: bare domains are not links
    ("visit example.com/x", "visit example.com/x"),
    # word-char before the scheme is not a link boundary (renderer shape)
    ("athttps://example.com", "athttps://example.com"),
    # http:// works too
    ("http://e.com/p", '<a href="http://e.com/p">http://e.com/p</a>'),
    # multiple URLs in one run
    (
        "a https://x.com b https://y.org c",
        'a <a href="https://x.com">https://x.com</a> b'
        ' <a href="https://y.org">https://y.org</a> c',
    ),
    # escaped angle brackets: the URL-final '&gt;' is indistinguishable from
    # a URL-final '&amp;' after escaping — the entity guard keeps it (cutting
    # the ';' would leave a broken entity and Pango would reject the WHOLE
    # label). Slightly greedy link, always-parseable label: the safe trade.
    ("&lt;https://e.com&gt;", '&lt;<a href="https://e.com&gt;">https://e.com&gt;</a>'),
]


def test_linkify_table():
    for src, want in LINKIFY_CASES:
        got = linkify_to_pango(src)
        assert got == want, f"input {src!r}: want {want!r}, got {got!r}"


def test_linkify_no_double_escape():
    # input is already markup-escaped: '<' must never appear raw in output
    out = linkify_to_pango("a &lt;b&gt; https://e.com/?q=1&amp;2")
    assert "<b>" not in out.replace("<a ", "").replace("</a>", "")
    assert "&amp;" in out and "&amp;amp;" not in out


def test_linkify_empty():
    assert linkify_to_pango("") == ""
