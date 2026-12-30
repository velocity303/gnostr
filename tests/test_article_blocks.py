"""Block-splitting unit tests (AW-BLOCKS Phase B, article-width §4.2) plus
the RTL base-direction vectors (MOBILE-ART-P1, mobile-articles-v1 §2.4 V2).

Pure-function tests over gnostr.util.blocks — GTK-free, same tier and
pattern as test_markup.py. split_blocks must cut fenced code blocks and
standalone image lines out of the prose stream in source order, so the
reader can give each block its own width-safe widget; everything else
(including blank-line runs between paragraphs) stays ONE prose block,
which is what keeps the old single-label collapse behavior intact.

detect_base_direction is the first-strong Unicode Bidi Class rule the
reader/cards use to pick the document base direction (no GTK, no cache).
"""

import os
import sys

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
)

from gnostr.util.bididir import detect_base_direction  # noqa: E402
from gnostr.util.blocks import (  # noqa: E402
    CODE,
    IMAGE,
    LINK,
    PROSE,
    split_blocks,
    split_link_payload,
)

LONG_URL = "https://example.org/" + "a" * 100  # 120 chars, one token


def _kinds(blocks):
    return [kind for kind, _ in blocks]


def test_empty_input_yields_nothing():
    assert split_blocks("") == []
    assert split_blocks("   \n\n  ") == []


def test_plain_prose_is_one_block():
    md = "first para\n\nsecond para\n\nthird para"
    blocks = split_blocks(md)
    assert _kinds(blocks) == [PROSE]
    assert blocks[0][1] == md


def test_fenced_code_cut_out_of_prose():
    md = "intro line\n\n```python\nx = 1\ny = 2\n```\n\noutro line"
    blocks = split_blocks(md)
    assert _kinds(blocks) == [PROSE, CODE, PROSE]
    assert blocks[0][1] == "intro line"
    assert blocks[1][1] == "x = 1\ny = 2"  # fence + info string dropped
    assert blocks[2][1] == "outro line"


def test_tilde_fence_and_wide_line_survive_verbatim():
    wide = "x = " + "A" * 196  # 200-char line (the §4.3 audit vector)
    md = "before\n~~~\n" + wide + "\n~~~\nafter"
    blocks = split_blocks(md)
    assert _kinds(blocks) == [PROSE, CODE, PROSE]
    assert blocks[1][1] == wide


def test_unclosed_fence_renders_as_code_to_end():
    # safe_truncate can cut mid-fence; the kept tail must not leak raw ```
    md = "intro\n\n```python\nx = 1\ny = 2"
    blocks = split_blocks(md)
    assert _kinds(blocks) == [PROSE, CODE]
    assert blocks[1][1] == "x = 1\ny = 2"


def test_markdown_image_line_becomes_image_block():
    md = "para\n\n![cover](https://cdn.example.org/x.png)\n\nmore"
    blocks = split_blocks(md)
    assert _kinds(blocks) == [PROSE, IMAGE, PROSE]
    assert blocks[1][1] == "https://cdn.example.org/x.png"


def test_image_line_with_title_and_indent():
    md = '  ![alt](https://cdn.example.org/x.png "title text")'
    blocks = split_blocks(md)
    assert blocks == [(IMAGE, "https://cdn.example.org/x.png")]


def test_html_img_line_with_width_and_style_attrs():
    md = (
        '<img src="https://cdn.example.org/media/opengraph-image-800.png"'
        ' width="800" style="width:800px">'
    )
    blocks = split_blocks(md)
    assert blocks == [(IMAGE, "https://cdn.example.org/media/opengraph-image-800.png")]


def test_non_http_image_sources_stay_prose():
    for line in (
        "![x](data:image/png;base64,AAAA)",
        "![x](/relative/img.png)",
        "![x](//cdn.example.org/x.png)",
        '<img src="data:image/svg+xml,AAAA">',
    ):
        assert _kinds(split_blocks(line)) == [PROSE], line


def test_inline_image_mid_line_stays_prose():
    md = "see ![small](https://cdn.example.org/x.png) inline in the sentence"
    assert _kinds(split_blocks(md)) == [PROSE]


def test_block_order_and_multiple_cuts():
    md = "\n\n".join(
        [
            "prose one " + LONG_URL,
            "```\ncode line\n```",
            "![i](https://cdn.example.org/a.png)",
            "prose two",
            "~~~\nmore code\n~~~",
            "prose three",
        ]
    )
    blocks = split_blocks(md)
    assert _kinds(blocks) == [PROSE, CODE, IMAGE, PROSE, CODE, PROSE]
    assert LONG_URL in blocks[0][1]
    assert blocks[3][1] == "prose two"


def test_consecutive_prose_runs_merge_across_blank_lines():
    # one run between cuts = the old single-label text (collapse intact)
    md = "a\n\nb\n\nc\n\n```\ncode\n```\n\nd\n\ne"
    blocks = split_blocks(md)
    assert _kinds(blocks) == [PROSE, CODE, PROSE]
    assert blocks[0][1] == "a\n\nb\n\nc"
    assert blocks[2][1] == "d\n\ne"


def test_source_offsets_survive_the_collapse_pipeline():
    # The reader truncates the SOURCE first (collapse_util.safe_truncate),
    # then splits: a cut landing inside a fence must still yield the code
    # tail as CODE (unclosed-fence rule), never raw-backtick prose.
    from gnostr.util.collapse import safe_truncate

    md = "intro paragraph\n\n" + "x" * 400 + "\n\n```\n" + "code " * 40 + "\n```"
    cut = safe_truncate(md, 500)
    assert cut != md
    blocks = split_blocks(cut)
    assert blocks, "truncated text must still yield blocks"
    assert all("```" not in text for kind, text in blocks if kind == PROSE)


def test_long_url_stays_inside_its_prose_block_whole():
    md = "text " + LONG_URL + " tail"
    blocks = split_blocks(md)
    assert blocks == [(PROSE, md)]


# --- LINK blocks (GNOSTR-LFLINKS-C, link-enrichment-v1 §5.3) -------------
# A standalone line that is ONE bare http(s) URL or ONE markdown link is a
# link block; a link inside a paragraph stays prose (slice B linkifies it
# inline) and a link inside a fence stays code. The consecutive-prose-one-run
# doctrine is untouched: link blocks cut prose runs exactly like code/image
# blocks do, never split them further.

YOUTUBE = "https://youtu.be/dQw4w9WgXcQ"


def test_standalone_bare_url_is_a_link_block():
    blocks = split_blocks(YOUTUBE)
    assert blocks == [(LINK, YOUTUBE)]


def test_standalone_markdown_link_carries_title_in_payload():
    blocks = split_blocks("[Pretty Title](https://example.org/post)")
    assert blocks == [(LINK, "https://example.org/post\tPretty Title")]


def test_markdown_link_empty_title_collapses_to_bare_url():
    blocks = split_blocks("[](https://example.org/x)")
    assert blocks == [(LINK, "https://example.org/x")]


def test_markdown_link_title_attribute_is_not_the_title():
    # [t](url "hover") — the quoted part is the CommonMark TITLE attribute;
    # the link TEXT is 't' (same rule as the image rule's alt text).
    blocks = split_blocks('[t](https://example.org/x "hover")')
    assert blocks == [(LINK, "https://example.org/x\tt")]


def test_link_inside_paragraph_stays_prose():
    md = "see " + YOUTUBE + " for the talk"
    assert split_blocks(md) == [(PROSE, md)]


def test_link_inside_fence_stays_code():
    md = "```\n" + YOUTUBE + "\n```"
    assert split_blocks(md) == [(CODE, YOUTUBE)]


def test_bare_url_trailing_punctuation_is_cut_from_the_url():
    # A standalone line has no sentence to close, but a trailing '.' or '!'
    # is still typed punctuation, not part of the host.
    assert split_blocks("https://example.com/a.") == [(LINK, "https://example.com/a")]
    assert split_blocks("https://example.com/b!") == [(LINK, "https://example.com/b")]
    # ')' is NOT cut here: https://en.wikipedia.org/wiki/Foo_(bar) would 404.
    wiki = "https://en.wikipedia.org/wiki/Foo_(bar)"
    assert split_blocks(wiki) == [(LINK, wiki)]


def test_url_with_whitespace_or_other_scheme_stays_prose():
    assert split_blocks("https://example.org/a b") == [
        (PROSE, "https://example.org/a b")
    ]
    assert split_blocks("[mail](mailto:x@y.z)") == [(PROSE, "[mail](mailto:x@y.z)")]


def test_link_blocks_cut_prose_without_splitting_runs():
    md = "a\n\nb\n\n" + YOUTUBE + "\n\n[Title](https://ex.org/p)\n\nc\n\nd"
    blocks = split_blocks(md)
    assert _kinds(blocks) == [PROSE, LINK, LINK, PROSE]
    assert blocks[0][1] == "a\n\nb"  # blank-run merge intact across the cut
    assert blocks[3][1] == "c\n\nd"


def test_link_order_preserved_with_image_and_code():
    md = YOUTUBE + "\n\n![c](https://cdn.example.org/x.png)\n\n```\nx\n```\n\ntail"
    assert _kinds(split_blocks(md)) == [LINK, IMAGE, CODE, PROSE]


def test_split_link_payload_round_trips():
    assert split_link_payload(YOUTUBE) == (YOUTUBE, None)
    assert split_link_payload("https://ex.org/p\tTitle") == (
        "https://ex.org/p",
        "Title",
    )
    # A markdown title that is only whitespace must not survive as a title.
    assert split_link_payload("https://ex.org/p\t ") == ("https://ex.org/p", None)


# --- RTL base direction (MOBILE-ART-P1, mobile-articles-v1 §2.4) ----------
# V2 vectors verbatim, then the weak/neutral-class behavior the rule hinges
# on: AN/EN digits and neutral punctuation keep the scan going, and with no
# strong character anywhere the document falls back to the app default LTR.


def test_v2_spec_vectors():
    assert detect_base_direction("مرحبا بالعالم") == "rtl"
    assert detect_base_direction("Hello world") == "ltr"
    assert detect_base_direction("   مرحبا") == "rtl"  # leading whitespace skipped
    assert detect_base_direction("") == "ltr"
    assert detect_base_direction("x = 1; // code") == "ltr"


def test_hebrew_is_rtl():
    # R class (Hebrew) joins AL (Arabic) on the RTL side.
    assert detect_base_direction("שלום עולם") == "rtl"


def test_digits_are_weak_and_keep_scanning():
    assert detect_base_direction("1979 في بغداد") == "rtl"  # EN digits skipped
    assert detect_base_direction("١٢٣ مرحبا") == "rtl"  # AN digits skipped
    assert detect_base_direction("$123,456.78") == "ltr"  # no strong char at all


def test_neutral_punctuation_keeps_scanning():
    assert detect_base_direction('"مرحبا"') == "rtl"  # quotes are neutral
    assert detect_base_direction("...Hello") == "ltr"
    assert detect_base_direction("1. القائمة") == "rtl"  # EN + ES + CS then AL


def test_whitespace_only_and_none_fall_back_to_ltr():
    assert detect_base_direction("   \n\t ") == "ltr"
    assert detect_base_direction(None) == "ltr"
