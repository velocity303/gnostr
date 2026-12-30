"""Tier-1 LinkCard guards (GNOSTR-LFLINKS-C, link-enrichment-v1 §5).

The real-GTK behavior lives in tests/test_link_card_gtk_real.py — but CI
runs only pytest (tests/AGENTS.md: the meson-only gtk_real harnesses are
not collected), so THIS file is what keeps the card contract meaningful in
CI: the pure display helpers run for real, and the widget/wiring/CSS
contract is pinned by source guards (the house pattern for code the mock
gi cannot execute — see test_markup.py's renderer scan, test_relay_log_wrap.py).
"""

import os
import sys

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
)

from gnostr.ui.link_card import (
    THUMB_HEIGHT,
    THUMB_WIDTH,
    host_of,
    pretty_url,
)  # noqa: E402

SRC_ROOT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src", "gnostr"
)


def _collapsed(relpath):
    """File text with whitespace runs collapsed — black's line wrapping must
    not defeat substring guards (test_markup.py precedent)."""
    with open(os.path.join(SRC_ROOT, relpath), encoding="utf-8") as fh:
        return " ".join(fh.read().split())


def _code(relpath):
    """Same, minus the module docstring — prose in a docstring ('never a
    spawned xdg-open') must not trip a negative code guard."""
    import ast

    with open(os.path.join(SRC_ROOT, relpath), encoding="utf-8") as fh:
        text = fh.read()
    doc = ast.get_docstring(ast.parse(text)) or ""
    return " ".join(text.replace(doc, "").split())


# --- display helpers (pure, run for real under the mock-gi conftest) ------


def test_host_of_strips_scheme_port_and_www():
    assert host_of("https://youtu.be/dQw4w9WgXcQ") == "youtu.be"
    assert host_of("https://www.example.org:8443/a") == "example.org"
    assert host_of("https://user:pw@example.org/") == "example.org"
    assert host_of("not a url") == ""  # no host -> reader omits the line


def test_pretty_url_is_host_plus_first_two_path_segments():
    assert pretty_url("https://youtu.be/dQw4w9WgXcQ") == "youtu.be/dQw4w9WgXcQ"
    assert (
        pretty_url("https://example.org/watch?v=1&t=2") == "example.org/watch?v=1&t=2"
    )
    assert pretty_url("https://www.example.org/a/b/c/d") == "example.org/a/b"
    # A bare host has no path left — never an empty title line.
    assert pretty_url("https://example.org") == "example.org"


# --- widget contract (source-pinned; executed for real in gtk_real) --------


def test_card_is_a_card_button_with_the_fixed_slot_and_ellipsized_title():
    src = _collapsed("ui/link_card.py")
    assert "class LinkCard(Gtk.Button)" in src  # whole card = click target
    assert 'add_css_class("link-card")' in src
    assert 'add_css_class("card")' in src  # house card chrome
    assert "set_size_request(THUMB_WIDTH, THUMB_HEIGHT)" in src
    assert (THUMB_WIDTH, THUMB_HEIGHT) == (120, 68)  # spec §5.2
    assert "set_lines(2)" in src
    assert "Pango.EllipsizeMode.END" in src
    # G13: natural width must stay tiny so the clamp column decides.
    assert "set_max_width_chars(1)" in src


def test_card_opens_through_urilauncher_and_toasts_on_failure():
    src = _code("ui/link_card.py")
    assert "Gtk.UriLauncher(uri=self.url)" in src
    assert "launch_finish(res)" in src
    # Never a spawned browser (the Flatpak portal is the only egress).
    assert "subprocess" not in src and "xdg-open" not in src
    assert 'self._toast("Could not open link")' in src


def test_reader_wires_the_link_branch_with_the_generic_policy():
    src = _collapsed("ui/articles_page.py")
    assert "elif kind == blocks_util.LINK:" in src
    assert "blocks_util.split_link_payload(text)" in src
    # Q2 policy point: unknown service -> plain linkified label, not a card.
    assert 'if meta.service == "generic":' in src
    # S6 lifted the block builder to module-level render_blocks; the reader
    # passes its window through the main_window kwarg.
    assert "LinkCard(url, link_title, main_window)" in src
    assert "main_window=self.main_window" in src


def test_css_classes_the_card_uses_are_all_painted():
    """Every css class link_card.py adds must have a rule in the inline
    provider — the two files drift silently otherwise (a class with no rule
    renders an unstyled card, invisible to every mock)."""
    card = _collapsed("ui/link_card.py")
    css = _collapsed("main.py")
    used = [
        name
        for name in ("link-card", "link-card-thumb", "link-card-service")
        if 'add_css_class("%s")' % name in card
    ]
    assert used == ["link-card", "link-card-thumb", "link-card-service"]
    for name in used:
        assert ".%s {" % name in css, "no CSS rule for .%s" % name


def test_blocks_module_exports_the_link_kind():
    from gnostr.util import blocks

    assert blocks.LINK == "link"
    assert callable(blocks.split_link_payload)
