"""Block splitting for the article reader (AW-BLOCKS Phase B, article-width
strategy §4.2).

The reader paints a 30023 body as plain text; one fenced code line or one
inline image wider than the phone column used to push the whole body label
past the NEVER-hpolicy reader viewport (article tail unreachable — Librem 5
field bug). Phase B cuts the markdown into a block stream first:

    split_blocks(md) -> [('prose'|'code'|'image', text), ...] in source order

- fenced ``` / ~~~ code blocks become 'code' blocks (content only, fence
  lines dropped); an UNCLOSED fence — safe_truncate can cut mid-fence —
  renders as code through end of source instead of leaking raw ``` text;
- a standalone line that is a markdown image ![alt](url) or an <img> tag
  with an http(s) src becomes an 'image' block carrying the URL. Any other
  scheme (data:, relative, protocol-relative) stays in the prose stream —
  only http(s) is loadable, same policy as the https-only cover;
- consecutive prose lines (including the blank lines between paragraphs)
  stay ONE 'prose' run between code/image cuts — the reader paints one G13
  label per run, so an article without code/images paints exactly the one
  label the old reader painted (no regression in the collapse checks).

Operates on the SOURCE markdown string: the collapse stays upstream
(collapse_util.safe_truncate cuts first, split_blocks runs on the truncated
text), so token offsets and the 500-char cap behavior are unchanged.

GTK-free and unit-testable like markup.py (tests/test_article_blocks.py);
the reader (ui/articles_page.py) is the only caller today.
"""

import re

PROSE = "prose"
CODE = "code"
IMAGE = "image"

# Opening fence line: ``` or ~~~ (3+), optional info string after it.
_FENCE_RE = re.compile(r"^(`{3,}|~{3,})")

# Standalone markdown image line: ![alt](url) with an optional quoted
# title. The URL itself must not contain whitespace/paren (CommonMark).
_MD_IMG_RE = re.compile(r"^!\[[^\]]*\]\(\s*([^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\s*\)$")

# Standalone HTML <img> line (NIP-23 allows inline HTML; width/style attrs
# are inert as text and only meaningful once loaded as a real picture).
_HTML_IMG_RE = re.compile(
    r"^<img\b[^>]*?\bsrc\s*=\s*[\"']([^\"']+)[\"'][^>]*/?>$", re.IGNORECASE
)

_HTTP_RE = re.compile(r"https?://", re.IGNORECASE)


def _image_url(line):
    """Return the URL when `line` (already stripped) is a standalone image
    line with an http(s) source, else None."""
    m = _MD_IMG_RE.match(line) or _HTML_IMG_RE.match(line)
    if not m:
        return None
    url = m.group(1)
    if not _HTTP_RE.match(url):
        return None  # data:/relative/protocol-relative stay prose
    return url


def split_blocks(md):
    """Split source markdown into ('prose'|'code'|'image', text) blocks in
    source order. Empty or whitespace-only input yields []."""
    if not md:
        return []
    blocks = []
    prose = []
    code_lines = None
    fence_char = ""
    fence_len = 0

    def flush_prose():
        if prose:
            text = "\n".join(prose).strip("\n")
            if text.strip():
                blocks.append((PROSE, text))
            prose.clear()

    for raw in md.split("\n"):
        if code_lines is not None:
            stripped = raw.strip()
            if (
                stripped
                and set(stripped) == {fence_char}
                and len(stripped) >= fence_len
            ):
                if code_lines:
                    blocks.append((CODE, "\n".join(code_lines)))
                code_lines = None
            else:
                code_lines.append(raw)
            continue
        stripped = raw.strip()
        m = _FENCE_RE.match(stripped)
        if m:
            flush_prose()
            fence_char = m.group(1)[0]
            fence_len = len(m.group(1))
            code_lines = []
            continue
        url = _image_url(stripped)
        if url:
            flush_prose()
            blocks.append((IMAGE, url))
            continue
        prose.append(raw)

    if code_lines is not None:  # unclosed fence (mid-fence collapse cut)
        if code_lines:
            blocks.append((CODE, "\n".join(code_lines)))
    flush_prose()
    return blocks
