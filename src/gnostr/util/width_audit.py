"""Minimum-width audit walker (article-width strategy §4.3, task item 3).

walk_min_widths(widget, limit) yields (path, min_width) for every descendant
whose minimum width — widget.measure(Gtk.Orientation.HORIZONTAL, -1)[0] —
exceeds limit. Those are exactly the widgets that would push an ancestor
column wider than a phone: the clipping bug class the width phases fixed.

Containment boundary: a Gtk.ScrolledWindow whose HORIZONTAL policy is not
NEVER absorbs its child's minimum width — the scrollbar IS the containment,
and the reader's code blocks live there by design (AW-BLOCKS §4.2: the
horizontal scroll lives in the code viewport ONLY). The walker does not
descend into such a viewport (auditing the label inside it would flag a
widget that cannot propagate its width); the scrolled window's own small
minimum is audited instead. A NEVER-hpolicy container propagates its
child's minimum — that IS the bug class — so the walker keeps descending
through it.

Used by the real-GTK width harness (tests/test_article_width_gtk_real.py)
and by debug builds' Gtk.main-idle warning — same function, one contract.
"""

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk


def walk_min_widths(widget, limit, path="root"):
    """Yield (path, min_width) for descendants of `widget` whose minimum
    horizontal width exceeds `limit`. `path` is a debug-friendly chain of
    widget type names from the root (e.g. root/AdwClamp[0]/.../Label[3])."""
    child = widget.get_first_child()
    index = 0
    while child is not None:
        child_path = "%s/%s[%d]" % (path, type(child).__name__, index)
        min_width = child.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        if min_width > limit:
            yield child_path, min_width
        horizontal_viewport = (
            isinstance(child, Gtk.ScrolledWindow)
            and child.get_policy()[0] != Gtk.PolicyType.NEVER
        )
        if not horizontal_viewport:
            yield from walk_min_widths(child, limit, child_path)
        child = child.get_next_sibling()
        index += 1
