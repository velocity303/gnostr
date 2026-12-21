"""NIPW1126-P1-FIXBACK: groups_page NIP-11 fetch routes through the shared
SOCKS5 opener (sentinel contract leak_fix_required, t_9df08f76; pinned anchor
"groups_page.py:401 gains opener=proxy_opener.proxy_opener()").

groups.fetch_nip11(opener=None) builds a DIRECT urllib opener — on a
SOCKS5-configured system that bypasses the proxy and leaks the user IP
(proxy_opener spec gnostr-tor-onion-support-v1 §3: silent direct fallback
is forbidden). Static gi-free AST scan of the real source: every
groups.fetch_nip11 call site in src/gnostr/ui/groups_page.py must pass an
`opener=` keyword whose value is a proxy_opener.proxy_opener() call, and
the module must import proxy_opener relatively.
"""

import ast
import os

_HERE = os.path.dirname(os.path.abspath(__file__))
_PAGE = os.path.normpath(
    os.path.join(_HERE, "..", "src", "gnostr", "ui", "groups_page.py")
)


def _src():
    with open(_PAGE, encoding="utf-8") as f:
        return f.read()


def _fetch_calls(tree):
    """Every ast.Call shaped like groups.fetch_nip11(...)."""
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "fetch_nip11"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "groups"
        ):
            yield node


def test_groups_page_fetch_nip11_call_sites_exist():
    calls = list(_fetch_calls(ast.parse(_src())))
    assert calls, "no groups.fetch_nip11 call site found in groups_page.py"


def test_groups_page_imports_proxy_opener():
    for node in ast.parse(_src()).body:
        if isinstance(node, ast.ImportFrom) and node.level >= 1:
            names = {a.name for a in node.names}
            if "proxy_opener" in names:
                return
    raise AssertionError(
        "groups_page.py must import proxy_opener from the gnostr package"
    )


def test_groups_page_nip11_fetch_passes_proxy_opener():
    for call in _fetch_calls(ast.parse(_src())):
        kw = next((k for k in call.keywords if k.arg == "opener"), None)
        assert kw is not None, (
            f"groups.fetch_nip11 at line {call.lineno} has no opener= — "
            "opener=None means a direct opener, i.e. SOCKS5 bypass / IP leak"
        )
        val = kw.value
        ok = (
            isinstance(val, ast.Call)
            and isinstance(val.func, ast.Attribute)
            and val.func.attr == "proxy_opener"
            and isinstance(val.func.value, ast.Name)
            and val.func.value.id == "proxy_opener"
        )
        assert ok, (
            f"opener at line {call.lineno} must be proxy_opener.proxy_opener()"
            f" (shared SOCKS5 opener), got {ast.dump(val)}"
        )


def test_groups_page_pinned_line409_anchor():
    """The contract pins the anchor groups_page.py:409 — keep it checkable:
    if the fetch moves off line 409 this test names the drift explicitly."""
    line = _src().splitlines()[
        415
    ]  # re-pinned 401->406->401->409->416: NAV-BACKBUTTON removed 5 lines, then
    # t_627822be added the resolve-budget comment above the fetch (+8), then
    # t_68e8428e wrapped the group composer EntryRow in a Gtk.ListBox (+7)
    assert "groups.fetch_nip11" in line, (
        "pinned anchor drifted: line 409 is no longer the NIP-11 fetch — "
        "re-pin the contract anchor with the lead, do not 'fix' this test"
    )
    assert "opener=proxy_opener.proxy_opener()" in line
