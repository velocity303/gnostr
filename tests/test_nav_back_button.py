"""Static guards for the NAV-BACKBUTTON navigation contract.

Desktop users were trapped on pushed pages: Adw.NavigationView only
injects its automatic back button + title into pages whose child is an
AdwToolbarView, so plain-box pages had no back affordance at all (phones
escape via the edge-swipe gesture; desktop has none). The contract:

(a) every content_nav.push in main.py routes through MainWindow._push_page
    (the only allowed push site, plus the root feed page push);
(b) no view constructs a manual go-previous back button — the automatic
    NavigationView back is the house contract (DM-2 two-backs discipline);
(c) on_menu_selected pops content_nav back to the feed root before
    switching feeds (sidebar escape hatch).

Source-scan tests per tests/AGENTS.md — no gi import needed. The runtime
behaviour is exercised by tests/test_nav_back_gtk_real.py (tier 2).
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAIN_PY = ROOT / "src" / "gnostr" / "main.py"
UI_DIR = ROOT / "src" / "gnostr" / "ui"


def test_all_content_nav_pushes_route_through_push_page():
    """Every pushed page must go through _push_page so it gets the toolbar
    the NavigationView needs to inject the automatic back button."""
    lines = MAIN_PY.read_text(encoding="utf-8").splitlines()
    start = next(
        i for i, line in enumerate(lines) if line.strip().startswith("def _push_page")
    )
    end = next(
        i for i in range(start + 1, len(lines)) if re.match(r"    def ", lines[i])
    )
    offenders = []
    for i, line in enumerate(lines, 1):
        if "self.content_nav.push(" not in line:
            continue
        if start <= i - 1 < end:
            continue  # the helper itself
        if "self.content_nav.push(self.feed_view)" in line:
            continue  # stack bottom: the root page needs no chrome
        offenders.append(f"main.py:{i}: {line.strip()}")
    assert not offenders, (
        "content_nav.push bypassing MainWindow._push_page (pushed page "
        "would have no back affordance on desktop): " + "; ".join(offenders)
    )


def test_no_manual_back_button_constructions():
    """DM-2 two-backs discipline: pushed views must not construct their own
    go-previous button — MainWindow._push_page guarantees the automatic one."""
    pattern = re.compile(r'Gtk\.Button\(\s*icon_name=["\']go-previous')
    hits = []
    for py in sorted(UI_DIR.glob("*.py")) + [MAIN_PY]:
        for i, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
            if pattern.search(line):
                hits.append(f"{py.name}:{i}")
    assert not hits, (
        "manual go-previous back button(s) found — the automatic "
        "NavigationView back (ui/nav.make_nav_page) is the only back: "
        + "; ".join(hits)
    )


def test_menu_feed_switch_pops_to_feed_root():
    """Selecting global/following in the sidebar must pop content_nav back
    to the feed root, never leave a stale pushed page on top of the feed."""
    src = MAIN_PY.read_text(encoding="utf-8")
    m = re.search(r"def on_menu_selected.*?(?=\n    def )", src, re.S)
    assert m is not None, "on_menu_selected not found in main.py"
    body = m.group(0)
    switch_idx = body.index("switch_feed")
    pop_idx = body.index("_pop_to_feed_root()")
    assert pop_idx < switch_idx, (
        "on_menu_selected must pop content_nav to the feed root BEFORE "
        "switch_feed, or the pushed page stays on top of the new feed"
    )
