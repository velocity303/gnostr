"""content_nav navigation contract helpers (NAV-BACKBUTTON).

Adw.NavigationView only injects its automatic back button (and the page
title) into a page whose child is an AdwToolbarView — it populates that
toolbar's top AdwHeaderBar. A page pushed with a plain Gtk.Box child gets
ZERO chrome: no title, no back button. Phones escape such pages via the
NavigationView edge-swipe gesture; desktop has no gesture and no visible
back, so users were trapped on pushed pages. The contract here: every
pushed page carries a toolbar — toolbar-less views are wrapped — and the
automatic back is the ONLY back (DM-2 two-backs discipline: a view pushed
through these helpers must never construct its own go-previous button).

Kept gi-only (no client/db imports) so the real-GTK harness
(tests/test_nav_back_gtk_real.py) exercises this exact production code
without dragging in the client stack.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw  # noqa: E402


def page_has_chrome(view):
    """True if NavigationView can inject its automatic back button into view.

    That requires an AdwToolbarView as the page child; a view that embeds an
    AdwToolbarView as its first child (DMThreadView) also qualifies —
    NavigationView finds the nested toolbar (verified against real Adw).
    """
    if isinstance(view, Adw.ToolbarView):
        return True
    return isinstance(view.get_first_child(), Adw.ToolbarView)


def make_nav_page(title, view):
    """Build the Adw.NavigationPage for title/view, wrapping toolbar-less
    views in an AdwToolbarView + top AdwHeaderBar so the NavigationView
    injects the automatic back button + title into that header."""
    if not page_has_chrome(view):
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        toolbar.set_content(view)
        view = toolbar
    return Adw.NavigationPage(title=title, child=view)


def pop_to_root(nav, root_page):
    """Pop nav back to root_page (the sidebar escape hatch: selecting a feed
    must land the user on the feed, never leave a pushed page on top).

    Stops on the root, on an empty stack, or when pop() is a no-op — with
    real Adw, pop() at the root returns False — so the loop can never spin
    even if the root page is ever replaced.
    """
    while True:
        page = nav.get_visible_page()
        if page is None or page is root_page:
            return
        if not nav.pop():
            return
