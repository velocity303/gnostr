"""Real-GTK NAV-BACKBUTTON harness (tier 2).

Desktop users were trapped on pushed pages: Adw.NavigationView only
injects its automatic back button + title into pages whose child is an
AdwToolbarView, so pages pushed as plain boxes had ZERO chrome (phones
escape via the edge-swipe gesture; desktop has none). The fix routes every
push through MainWindow._push_page -> gnostr.ui.nav.make_nav_page and pops
content_nav back to the feed root when a sidebar feed is selected ->
gnostr.ui.nav.pop_to_root.

This harness loads the REAL production helper (ui/nav.py is gi-only, so it
loads without the client stack) and drives a real Adw.NavigationView:

- a toolbar-less view pushed via make_nav_page exposes exactly one visible
  back button (in the injected header), and clicking it pops;
- a view that already embeds an AdwToolbarView as its first child
  (DMThreadView shape) is NOT double-wrapped: still exactly one back;
- a view that IS an AdwToolbarView is not wrapped either;
- the root page shows no back button (NavigationView hides it at the root);
- pop_to_root with pushed pages on top lands on the feed root and is a
  safe no-op when already at the root (this is exactly what
  MainWindow.on_menu_selected('global'/'following') calls before
  switch_feed — the sidebar escape hatch).

Runs standalone (NOT under the pytest suite: conftest mocks gi).
Skips cleanly with exit code 77 (meson "skip") when real GTK4/Adw or a
display is unavailable, so it is safe to register in meson unconditionally.

Usage:  xvfb-run -a python3 tests/test_nav_back_gtk_real.py
"""

import importlib.util
import os
import sys
import tempfile

_TMPDIR = tempfile.mkdtemp(prefix="gnostr-navback-test-")
os.environ["XDG_DATA_HOME"] = os.path.join(_TMPDIR, "data")

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gtk
except Exception as e:  # no PyGObject / GTK4 / Adw on this interpreter
    print("SKIP: real GTK4/Adw unavailable (%s)" % e)
    sys.exit(77)

if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    print("SKIP: no display (run under xvfb-run)")
    sys.exit(77)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src", "gnostr")

# ui/nav.py imports only gi — load it directly by path, no package stubs.
_spec = importlib.util.spec_from_file_location(
    "nav_under_test", os.path.join(SRC, "ui", "nav.py")
)
nav_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(nav_mod)


def _walk(root):
    stack = [root]
    while stack:
        node = stack.pop()
        yield node
        child = node.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()


def _visible_back_controls(root):
    """Visible buttons that read as a back control (go-previous icon). The
    automatic NavigationView back button is hidden when the page cannot
    pop, so visibility is the real user-facing assertion."""
    out = []
    for node in _walk(root):
        if not isinstance(node, Gtk.Button) or not node.get_visible():
            continue
        icon = ""
        child = node.get_child()
        if isinstance(child, Gtk.Image):
            icon = child.get_icon_name() or ""
        if "go-previous" in icon:
            out.append(node)
    return out


def main():
    Adw.init()
    failures = []

    def expect_backs(scope, root, want):
        got = _visible_back_controls(root)
        if len(got) != want:
            failures.append(
                "%s: expected %d visible back control(s), found %d"
                % (scope, want, len(got))
            )
        return got

    # Real navigation stack mirroring MainWindow.content_nav (root = feed).
    nav = Adw.NavigationView()
    feed = Gtk.Box()
    feed.append(Gtk.Label(label="feed root"))
    root_page = Adw.NavigationPage(title="Feed", child=feed)
    nav.push(root_page)

    top = Gtk.Window()
    top.set_child(nav)
    top.present()

    # --- root page: no back affordance at the stack bottom (correct) ---
    expect_backs("root feed page", root_page, 0)

    # --- toolbar-less view (the reported trap): helper injects a back ---
    article = Gtk.Box()
    article.append(Gtk.Label(label="article body"))
    article_page = nav_mod.make_nav_page("Article", article)
    nav.push(article_page)
    backs = expect_backs("pushed toolbar-less page", article_page, 1)

    # clicking the automatic back pops the real nav
    if backs:
        backs[0].emit("clicked")
        if nav.get_visible_page() is not root_page:
            failures.append("automatic back click did not pop to the root")
    else:
        failures.append("no automatic back button to click")

    # --- view embedding an AdwToolbarView (DMThreadView shape): no
    # double-wrap, exactly one back ---
    inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    tb = Adw.ToolbarView()
    tb.add_top_bar(Adw.HeaderBar())
    tb.set_content(Gtk.Label(label="thread body"))
    inner.append(tb)
    thread_page = nav_mod.make_nav_page("DM", inner)
    if thread_page.get_child() is not inner:
        failures.append("view with embedded toolbar was double-wrapped")
    nav.push(thread_page)
    expect_backs("pushed embedded-toolbar page", thread_page, 1)

    # --- view that IS an AdwToolbarView: not wrapped, one back ---
    plain_tb = Adw.ToolbarView()
    plain_tb.add_top_bar(Adw.HeaderBar())
    plain_tb.set_content(Gtk.Label(label="dm thread"))
    dm_page = nav_mod.make_nav_page("DM", plain_tb)
    if dm_page.get_child() is not plain_tb:
        failures.append("AdwToolbarView view was wrapped")
    nav.push(dm_page)
    expect_backs("pushed AdwToolbarView page", dm_page, 1)

    # --- sidebar escape hatch: pop_to_root from a deep stack ---
    # (MainWindow.on_menu_selected('global'/'following') runs exactly this
    # before switch_feed; the article must not stay on top.)
    nav.push(nav_mod.make_nav_page("Thread", Gtk.Box()))
    nav_mod.pop_to_root(nav, root_page)
    if nav.get_visible_page() is not root_page:
        failures.append(
            "pop_to_root did not land on the feed root (visible=%r)"
            % nav.get_visible_page()
        )

    # --- pop_to_root at the root is a safe no-op (loop guard) ---
    nav_mod.pop_to_root(nav, root_page)
    if nav.get_visible_page() is not root_page:
        failures.append("pop_to_root at root moved away from the root")

    top.destroy()

    if failures:
        print("FAIL:")
        for f in failures:
            print("  -", f)
        return 1
    print(
        "OK: make_nav_page guarantees one automatic back per pushed page "
        "(wrap / embedded toolbar / bare toolbar), back click pops, "
        "pop_to_root lands on the feed root and no-ops there"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
