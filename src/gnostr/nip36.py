"""Content warnings (GNOSTR-CWFILTER): detection helpers for the global feed.

The cw convention this app honours (spec card GNOSTR-CWFILTER, NIP-36/cw
family): a kind-1 note carrying a "content-warning" or "spoiler" tag is
treated as warning-tagged. The tag's second element is the warning text
shown on the collapsed card; a tag without text gets the generic label.

Gi-free pure helpers: decision lives here so tier-1 tests exercise it
without GTK (the widget path is CWStubWidget in ui/post_widget.py plus
MainWindow.cw_reveal). Following-feed behaviour is deliberately NOT
touched here — should_collapse() only answers for the global feed.
"""

CW_TAG_TYPES = ("content-warning", "spoiler")
GENERIC_CW_LABEL = "Content warning"


def content_warning_text(tags):
    """Return the content-warning text for a kind-1 tag list, or None when
    the note carries no warning tag. Accepts a JSON-string tag column (the
    feed row shape, nip51.event_from_feed-row idiom) as well as a list.
    First matching tag wins."""
    if isinstance(tags, str):
        import json

        try:
            tags = json.loads(tags)
        except Exception:
            return None
    for tag in tags or []:
        if not isinstance(tag, (list, tuple)) or not tag:
            continue
        if tag[0] in CW_TAG_TYPES:
            text = tag[1].strip() if len(tag) > 1 and isinstance(tag[1], str) else ""
            return text or GENERIC_CW_LABEL
    return None


def should_collapse(event, feed_type, hide_toggle, revealed_ids):
    """Pure collapse decision for a feed row/event dict.

    Collapse ONLY when: the feed is 'global' (following-feed behaviour
    stays as-is), the hide-content-warnings toggle is on, the event is
    kind 1 (or kind unknown — feed render path is kind-1 only), the id is
    not in the session's revealed set, and a cw tag is present.
    """
    if feed_type != "global" or not hide_toggle:
        return False
    kind = event.get("kind")
    if kind is not None and kind != 1:
        return False
    if event.get("id") in revealed_ids:
        return False
    return content_warning_text(event.get("tags") or []) is not None
