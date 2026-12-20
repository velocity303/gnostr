"""Toast title clamp (t_9776bfb7, FLX1 2026-12-12 evidence).

AdwToastOverlay warns when its measured min width exceeds the window
width ("requested 650 px, 540 px available" on the 540 px FLX1
viewport). libadwaita >= 1.6 ellipsizes the toast title so the MIN
width stays small, but a long title still inflates the overlay's
NATURAL width, and on any older stack a long unbreakable token (a
wss:// URL or a 64-char hex id) is a hard minimum the label cannot
shrink below. The clamp bounds both: whitespace is collapsed, any
single token longer than ``max_token`` chars is cut with an ellipsis,
and the total is capped at ``max_total`` chars.

Pure module (gi-free) so the pytest suite can import it directly.
"""


def clamp_toast_title(title, max_total=88, max_token=32):
    """Return ``title`` clamped for toast display (see module docstring).

    Short titles pass through byte-identical; only over-long text is
    rewritten, so the thousands of static toasts in the app are
    untouched.
    """
    if not title:
        return title
    text = " ".join(str(title).split())
    if len(text) <= max_total and all(len(tok) <= max_token for tok in text.split(" ")):
        return text
    parts = []
    total = 0
    truncated = False
    for tok in text.split(" "):
        if len(tok) > max_token:
            tok = tok[: max_token - 1] + "…"
            truncated = True
        if total + len(tok) + 1 > max_total:
            truncated = True
            break
        parts.append(tok)
        total += len(tok) + 1
    out = " ".join(parts)
    if truncated and not out.endswith("…"):
        out = out.rstrip("…,.:; ") + "…"
    return out
