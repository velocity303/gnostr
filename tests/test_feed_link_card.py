"""Tier-1 guards for the feed else-branch LinkCard (GNOSTR-LFLINKS-E,
link-enrichment-v1 §7) + the §7.4 perf verdict.

The real-GTK feed render lives in tests/test_feed_link_card_gtk_real.py
(meson-only); CI runs only pytest (tests/AGENTS.md), so THIS file is what
keeps the routing contract and the perf budget meaningful in CI:

  * a standalone KNOWN-service link renders a LinkCard (spec §7 slice E);
  * a generic-service link keeps the plain _add_link path (Q2 policy);
  * media promotion (image/video/YouTube) still WINS — the card branch is
    reached only after those checks (audio_file kind sits behind them);
  * the card's tap carries the ScrollGate predicate (_activation_gated
    reuse, issues #18/#22): cooldown + touch scroll swallows, wheel scroll
    and no-gate windows never swallow;
  * perf verdict (spec §7.4 "measure, don't assume"): rendering 200 mixed
    notes with the branch enabled costs < 10% more than with classify()
    stubbed to generic (branch off). Under the mock-gi conftest widget
    construction is Mock calls on BOTH sides, so this measures exactly the
    part that can regress invisibly: classify() + routing. The fixed
    widget-count delta (one box+3 labels vs one label) is pinned by the
    card itself and measured for real in the gtk_real harness.
"""

import ast
import html as _html
import os
import sys
import time

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
)

from gnostr import renderer as renderer_mod  # noqa: E402
from gnostr.renderer import ContentRenderer  # noqa: E402
from gnostr.util.linkmeta import LinkMeta  # noqa: E402
from gnostr.ui import link_card as link_card_mod  # noqa: E402

SRC_ROOT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src", "gnostr"
)


def _code(relpath):
    """File text minus the module docstring, whitespace collapsed — black's
    line wrapping must not defeat substring guards (test_link_card_ui.py
    precedent)."""
    with open(os.path.join(SRC_ROOT, relpath), encoding="utf-8") as fh:
        text = fh.read()
    doc = ast.get_docstring(ast.parse(text)) or ""
    return " ".join(text.replace(doc, "").split())


# --- fakes ----------------------------------------------------------------


class FakeWidget:
    """Stand-in for a constructed LinkCard (the real class is a Mock under
    the mock-gi conftest — construction returns one shared Mock)."""

    def __init__(self, url, title=None, main_window=None, activation_gate=None):
        self.url = url
        self.title = title
        self.main_window = main_window
        self.activation_gate = activation_gate


class CardRecorder:
    def __init__(self):
        self.cards = []

    def factory(self, url, title=None, main_window=None, activation_gate=None):
        card = FakeWidget(url, title, main_window, activation_gate)
        self.cards.append(card)
        return card


class LinkRecorder:
    def __init__(self):
        self.urls = []

    def __call__(self, box, url, label=None):
        self.urls.append(url)


class PromotionRecorder:
    def __init__(self):
        self.calls = []

    def __call__(self, box, url, *args, **kwargs):
        self.calls.append(url)


class FakeGate:
    def __init__(self, cooldown=False, touch=False):
        self._cooldown = cooldown
        self.last_scroll_was_touch = touch

    def in_cooldown(self):
        return self._cooldown


class FakeWindow:
    def __init__(self, gate=None):
        if gate is not None:
            self.scroll_gate = gate


def _patch_escape(monkeypatch):
    """GLib.markup_escape_text is a Mock under the conftest (nlogpost
    harness precedent) — give render() a real escaper."""
    monkeypatch.setattr(
        renderer_mod.GLib,
        "markup_escape_text",
        lambda s: _html.escape(s, quote=False),
        raising=False,
    )


def _harness(monkeypatch):
    """Patch escape + record the three routing sinks (card / plain link /
    media promotions) + neutralize the image loader (no threads/network)."""
    _patch_escape(monkeypatch)
    cards = CardRecorder()
    monkeypatch.setattr(link_card_mod, "LinkCard", cards.factory)
    links = LinkRecorder()
    monkeypatch.setattr(ContentRenderer, "_add_link", links)
    promo = PromotionRecorder()
    monkeypatch.setattr(ContentRenderer, "_add_image", promo)
    monkeypatch.setattr(ContentRenderer, "_add_video", promo)
    return cards, links, promo


# --- routing (spec §7 slice E) --------------------------------------------


def test_pocketcasts_link_renders_card(monkeypatch):
    """Done-when vector: a link-only pocketcasts note becomes a card."""
    cards, links, promo = _harness(monkeypatch)
    ContentRenderer.render("https://pocketcasts.com/podcast/ep1", FakeWindow(), None)
    assert [c.url for c in cards.cards] == ["https://pocketcasts.com/podcast/ep1"]
    assert links.urls == [] and promo.calls == []


def test_service_links_render_cards(monkeypatch):
    cards, links, _ = _harness(monkeypatch)
    for url in (
        "https://open.spotify.com/track/abc",
        "https://soundcloud.com/artist/set",
        "https://podcasts.apple.com/us/podcast/x",
        "https://example.org/episode.mp3",  # audio_file kind
        "https://bandcamp.com/artist/album",
    ):
        ContentRenderer.render(url, FakeWindow(), None)
    assert [c.url for c in cards.cards] == [
        "https://open.spotify.com/track/abc",
        "https://soundcloud.com/artist/set",
        "https://podcasts.apple.com/us/podcast/x",
        "https://example.org/episode.mp3",
        "https://bandcamp.com/artist/album",
    ]
    assert links.urls == []


def test_generic_link_keeps_plain_path(monkeypatch):
    """Q2 policy: unknown service -> unchanged _add_link, no card."""
    cards, links, _ = _harness(monkeypatch)
    ContentRenderer.render(
        "see https://example.com/blog/post for details", FakeWindow(), None
    )
    assert cards.cards == []
    assert links.urls == ["https://example.com/blog/post"]


def test_media_promotion_wins_over_card(monkeypatch):
    """The card branch sits AFTER image/video/YouTube promotion (spec §7:
    'audio_file kind checked AFTER is_image_url/is_video_url so existing
    promotion wins')."""
    cards, links, promo = _harness(monkeypatch)
    for url in (
        "https://example.com/pic.png",  # image branch
        "https://example.com/clip.mp4",  # video branch
        "https://youtu.be/dQw4w9WgXcQ",  # YouTube video branch
    ):
        ContentRenderer.render(url, FakeWindow(), None)
    assert cards.cards == []
    assert links.urls == []
    assert promo.calls == [
        "https://example.com/pic.png",
        "https://example.com/clip.mp4",
        "https://youtu.be/dQw4w9WgXcQ",
    ]


def test_trailing_punctuation_keeps_card_and_text(monkeypatch):
    cards, _, _ = _harness(monkeypatch)
    ContentRenderer.render("listen: https://pocketcasts.com/x.", FakeWindow(), None)
    assert [c.url for c in cards.cards] == ["https://pocketcasts.com/x"]


# --- tap gating (spec §7: reuse _activation_gated, issues #18/#22) --------


def test_gate_swallows_during_touch_cooldown(monkeypatch):
    cards, _, _ = _harness(monkeypatch)
    win = FakeWindow(gate=FakeGate(cooldown=True, touch=True))
    ContentRenderer.render("https://pocketcasts.com/x", win, None)
    gate = cards.cards[0].activation_gate
    assert gate is not None and gate() is True


def test_gate_open_for_wheel_scroll(monkeypatch):
    """Desktop wheel cooldown must NOT swallow a mouse click (issue #22
    rule): cooldown active but last scroll was not touch -> open."""
    cards, _, _ = _harness(monkeypatch)
    win = FakeWindow(gate=FakeGate(cooldown=True, touch=False))
    ContentRenderer.render("https://pocketcasts.com/x", win, None)
    assert cards.cards[0].activation_gate() is False


def test_gate_open_without_gate(monkeypatch):
    cards, _, _ = _harness(monkeypatch)
    ContentRenderer.render("https://pocketcasts.com/x", FakeWindow(), None)
    assert cards.cards[0].activation_gate() is False


def test_card_click_checks_the_gate_before_launching():
    """Source guard: _on_clicked consults the injected predicate BEFORE
    building the UriLauncher (mock-gi cannot execute the click path)."""
    code = _code("ui/link_card.py")
    assert "if self._activation_gate is not None and self._activation_gate():" in code
    body = code.split("def _on_clicked")[1]
    assert body.index("self._activation_gate") < body.index("Gtk.UriLauncher")


def test_feed_wires_the_activation_gate():
    """Source guard: the renderer injects _activation_gated (the reuse the
    spec names) — not a copy of its logic."""
    code = _code("renderer.py")
    assert (
        "activation_gate=lambda: ContentRenderer._activation_gated(window_ref)" in code
    )


# --- perf verdict (spec §7.4: measure, don't assume) ----------------------


def _mixed_notes():
    """200 notes mixing the branch's inputs: service links (card path),
    generic links (plain path), audio-file enclosures (card path), and
    plain text (no URL at all)."""
    notes = []
    for i in range(200):
        m = i % 5
        if m == 0:
            notes.append(f"plain thought number {i} about nothing at all")
        elif m == 1:
            notes.append(f"listen: https://pocketcasts.com/podcast/ep-{i}")
        elif m == 2:
            notes.append(f"track: https://open.spotify.com/track/{i}")
        elif m == 3:
            notes.append(f"page https://example.com/page-{i} worth a read")
        else:
            notes.append(f"enclosure https://cdn.example.org/ep{i}.mp3 notes")
    return notes


_GENERIC = LinkMeta(service="generic", kind="web", label="Link", icon_candidates=())


def _render_all(notes):
    win = FakeWindow()
    for note in notes:
        ContentRenderer.render(note, win, None)


def test_branch_perf_delta_under_10_percent(monkeypatch):
    """Assert the else-branch costs < 10% of the branch-off baseline (spec
    §7.4 budget) on desktop CI. Both sides run the REAL render() code path
    including the conftest's mock widgets — the only difference is the
    branch itself: classify() + card construction vs the plain _add_link
    label. (Symmetry matters: recording sinks on one side only measures
    the recorder, not the code.) Branch-off = classify stubbed to generic,
    i.e. every link takes the old _add_link path. min-of-N rounds absorbs
    scheduler noise on shared runners; the real-widget delta is measured
    in test_feed_link_card_gtk_real.py."""
    _patch_escape(monkeypatch)  # keep render() out of its exception fallback
    notes = _mixed_notes()
    real_classify = renderer_mod.classify

    def _measure():
        rounds = 7
        with_on, with_off = [], []
        for _ in range(rounds):
            monkeypatch.setattr(renderer_mod, "classify", real_classify)
            t0 = time.perf_counter()
            _render_all(notes)
            with_on.append(time.perf_counter() - t0)
            monkeypatch.setattr(renderer_mod, "classify", lambda u: _GENERIC)
            t0 = time.perf_counter()
            _render_all(notes)
            with_off.append(time.perf_counter() - t0)
        return min(with_on), min(with_off)

    # warm-up (icon-lookup mocks, allocator) outside the timing
    _render_all(notes[:20])
    # Two independent attempts: wall-time ratios flake under transient
    # machine load on shared runners. The gate fails only when BOTH
    # attempts exceed the budget — a real regression trips both.
    last = None
    for _attempt in range(2):
        on, off = _measure()
        last = (on, off)
        if on < off * 1.10:
            return
    on, off = last
    assert False, (
        "feed LinkCard branch costs %.1f%% over branch-off baseline "
        "(on=%.3fs off=%.3fs, budget 10%%, two attempts)"
        % ((on / off - 1) * 100, on, off)
    )


if __name__ == "__main__":
    import pytest

    sys.exit(pytest.main([__file__, "-v"]))
