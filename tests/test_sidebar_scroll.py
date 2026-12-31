"""GNOSTR-SIDEBAR-SCROLL tier-1 structural guard.

The sidebar's nav rows (12 + signer row once Articles/Goals reveal) exceed
the Librem 5's 1440-px height, and with no scroll container the pinned
bottom widgets — account button (the add-account affordance) and the status
footer — were clipped off-screen and unreachable by touch.

Fix contract (pinned here): `menu_list` lives inside a `Gtk.ScrolledWindow`
with hscroll NEVER / vscroll AUTOMATIC and vexpand, and the old bottom
spacer Box is gone (the scroll region's vexpand replaces it). The conftest
gi mocks make real GTK construction unintrospectable, so the contract is
read off the AST of sidebar.py (house pattern: test_relay_log_wrap.py).

Real-widget reachability is asserted tier-2 in test_sidebar_scroll_gtk_real.py.
"""

import ast
import os

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIDEBAR_PATH = os.path.normpath(
    os.path.join(_HERE, "..", "src", "gnostr", "ui", "sidebar.py")
)


def _init_body():
    tree = ast.parse(open(_SIDEBAR_PATH, encoding="utf-8").read())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Sidebar"
    )
    init = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "__init__"
    )
    return init


def _calls(body):
    return [n for n in ast.walk(body) if isinstance(n, ast.Call)]


def _scroll_attr():
    """Attribute name the Gtk.ScrolledWindow() is assigned to in __init__."""
    for node in _init_body().body:
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and ast.unparse(node.value.func) == "Gtk.ScrolledWindow"
        ):
            for tgt in node.targets:
                if isinstance(tgt, ast.Attribute):
                    return tgt.attr
    raise AssertionError(
        "sidebar __init__ must build a Gtk.ScrolledWindow for the nav rows"
    )


def test_nav_rows_live_in_a_scrolledwindow():
    attr = _scroll_attr()
    body = _init_body()
    # The scroll container must adopt menu_list as its child...
    set_child = [
        c
        for c in _calls(body)
        if isinstance(c.func, ast.Attribute)
        and c.func.attr == "set_child"
        and ast.unparse(c.func.value) == "self.%s" % attr
        and [ast.unparse(a) for a in c.args] == ["self.menu_list"]
    ]
    assert set_child, "the ScrolledWindow must set_child(self.menu_list)"
    # ...and be appended to the sidebar itself.
    appends = [
        c
        for c in _calls(body)
        if isinstance(c.func, ast.Attribute)
        and c.func.attr == "append"
        and ast.unparse(c.func.value) == "self"
        and [ast.unparse(a) for a in c.args] == ["self.%s" % attr]
    ]
    assert appends, "the ScrolledWindow must be appended to the Sidebar box"


def test_scroll_policy_never_horizontal_automatic_vertical():
    attr = _scroll_attr()
    body = _init_body()
    policies = [
        c
        for c in _calls(body)
        if isinstance(c.func, ast.Attribute)
        and c.func.attr == "set_policy"
        and ast.unparse(c.func.value) == "self.%s" % attr
    ]
    assert len(policies) == 1, "set_policy(h, v) is the only GTK4 policy setter"
    args = [ast.unparse(a) for a in policies[0].args]
    assert args == ["Gtk.PolicyType.NEVER", "Gtk.PolicyType.AUTOMATIC"], (
        "nav scroll must be hscroll NEVER / vscroll AUTOMATIC (no desktop "
        "scrollbar chrome until the list overflows); got %r" % args
    )


def test_scroll_region_expands_and_replaces_the_spacer():
    attr = _scroll_attr()
    body = _init_body()
    vexp = [
        c
        for c in _calls(body)
        if isinstance(c.func, ast.Attribute)
        and c.func.attr == "set_vexpand"
        and ast.unparse(c.func.value) == "self.%s" % attr
        and [ast.unparse(a) for a in c.args] == ["True"]
    ]
    assert vexp, "the ScrolledWindow needs vexpand to pin the footer at bottom"
    # The old spacer must be gone: nothing appends a bare Gtk.Box(vexpand=True).
    for c in _calls(body):
        if (
            isinstance(c.func, ast.Attribute)
            and c.func.attr == "append"
            and ast.unparse(c.func.value) == "self"
            and len(c.args) == 1
            and isinstance(c.args[0], ast.Call)
            and ast.unparse(c.args[0].func) == "Gtk.Box"
        ):
            raise AssertionError(
                "the Gtk.Box(vexpand=True) spacer must be removed — the "
                "scroll region's vexpand replaces it"
            )
    # menu_list must never be appended to the sidebar directly (only via scroll).
    direct = [
        c
        for c in _calls(body)
        if isinstance(c.func, ast.Attribute)
        and c.func.attr == "append"
        and ast.unparse(c.func.value) == "self"
        and [ast.unparse(a) for a in c.args] == ["self.menu_list"]
    ]
    assert not direct, "menu_list must live in the ScrolledWindow, not the box"
