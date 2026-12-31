"""Real-GTK LinkCard harness (link-enrichment-v1 Slice C).

Tier-1 blocks tests prove the string contract; mock-gi cannot prove the
WIDGET contract (the FLX1 bug class: a card that builds under mocks and
crashes on a real GObject). Under real Gtk4 this harness asserts:

  1. A standalone youtu.be line renders exactly one .link-card widget, and
     it IS a Gtk.Button — the whole card is the click target (spec §5.2).
  2. The card's three labels are the spec's three lines: service pill
     "YouTube", title-or-pretty-URL, dim host — in that order.
  3. The thumb slot is a FIXED 120x68 box (measure(), not a CSS wish).
  4. The title line ellipsizes at 2 lines (G13: it can never grow the card).
  5. Clicking the card asks Gtk.UriLauncher for the RAW url (spy — no
     browser on the host), and a failed launch surfaces a window toast.
  6. Q2 policy: a generic-service URL renders NO card, just a plain
     linkified label.
  7. G13 contract on the FULL build: the reader paints the whole body
     from the first frame (ART-WIDTH 2026-12-31 — no collapse toggle),
     and the phone build (360 px) audits ZERO min-width offenders.

Standalone run (NOT under the pytest suite — conftest mocks gi):
    xvfb-run -a python3 tests/test_link_card_gtk_real.py
Skips cleanly with exit code 77 (meson "skip") when real GTK4/Adw or a
display is unavailable.
"""

import importlib.util
import os
import sys
import types

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, GLib, Gtk, Pango
except Exception as e:
    print("SKIP: real GTK4/Adw unavailable (%s)" % e)
    sys.exit(77)

if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    print("SKIP: no display (run under xvfb-run)")
    sys.exit(77)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src", "gnostr")
sys.path.insert(0, os.path.join(ROOT, "src"))

criticals = []


def _log_handler(domain, level, message, user_data):
    criticals.append("%s: %s" % (domain, message.strip()))


GLib.log_set_handler(
    None,
    GLib.LogLevelFlags.LEVEL_ERROR | GLib.LogLevelFlags.LEVEL_CRITICAL,
    _log_handler,
    None,
)

# Stub the gnostr package so the REAL modules load without running
# gnostr/__init__ (which needs a compiled GResource).
_gp = types.ModuleType("gnostr")
_gp.__path__ = [SRC]
sys.modules["gnostr"] = _gp
_ui = types.ModuleType("gnostr.ui")
_ui.__path__ = [os.path.join(SRC, "ui")]
sys.modules["gnostr.ui"] = _ui


class _RecordingImageLoader:
    @staticmethod
    def load_image_into_widget(url, target, *args, **kwargs):
        target.append(Gtk.Picture())


_r = types.ModuleType("gnostr.renderer")
_r.ImageLoader = _RecordingImageLoader
sys.modules["gnostr.renderer"] = _r

import gnostr.longform as longform  # noqa: E402  (real logic layer)
from gnostr.util.width_audit import walk_min_widths  # noqa: E402

PUB = "b" * 64
YT = "https://youtu.be/dQw4w9WgXcQ"
GENERIC = "https://example.org/post"
FILLER = "Filler paragraph that keeps the article well past the old cap. " * 12

# Spy on the launcher BEFORE any card is clicked: the card must ask
# Gtk.UriLauncher for the RAW url (never a spawned xdg-open, never the
# display form). The real launch is never reached — no browser on the host.
_launches = []


def _spy_launch(self, window, cancellable, callback):
    _launches.append(self.get_uri())


Gtk.UriLauncher.launch = _spy_launch


def _load_articles_page():
    spec = importlib.util.spec_from_file_location(
        "gnostr.ui.articles_page", os.path.join(SRC, "ui", "articles_page.py")
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["gnostr.ui.articles_page"] = mod
    spec.loader.exec_module(mod)
    return mod


articles_page = _load_articles_page()


class FakeDb:
    def get_profile(self, pk):
        return {"display_name": "Alice"} if pk == PUB else {}

    def zap_totals_for_events(self, ids):
        return {}

    def zaps_for_event(self, event_id):
        return []

    def get_event_by_a(self, kind, pk, d):
        return None

    def get_article_comments(self, article_id, address):
        return []


class FakeClient:
    def fetch_article_comments(self, card, cb):
        cb([], {"fallback_used": False})


def _article(content, slug):
    return {
        "id": "a" * 64,
        "pubkey": PUB,
        "kind": 30023,
        "created_at": 1763000000,
        "content": content,
        "tags": [["d", slug], ["title", "Links Post"]],
    }


def _collect(root, pred):
    out = []

    def walk(node):
        if pred(node):
            out.append(node)
        child = node.get_first_child()
        while child is not None:
            walk(child)
            child = child.get_next_sibling()

    walk(root)
    return out


def _cards(root):
    return _collect(root, lambda n: n.has_css_class("link-card"))


def _labels(node):
    return _collect(node, lambda n: isinstance(n, Gtk.Label))


def _texts(node):
    return [lbl.get_text() for lbl in _labels(node)]


def _page(content, slug, toasts):
    card = longform.parse_article_event(_article(content, slug))
    assert card is not None, "fixture 30023 did not parse"
    mw = types.SimpleNamespace(
        client=FakeClient(),
        db=FakeDb(),
        show_profile=lambda pk: None,
        add_toast=lambda toast: toasts.append(toast.get_title()),
    )
    page = articles_page.ArticleReaderPage(mw, card)
    page.set_size_request(360, 720)
    return page


def main():
    Adw.init()
    failed = []

    def check(name, cond, detail=""):
        if not cond:
            failed.append(name)
            print("FAIL: %s%s" % (name, (" (%s)" % detail) if detail else ""))
        else:
            print("PASS: %s" % name)

    toasts = []

    # -- 1-4, 7: the Done-when vector — a standalone youtu.be line in a
    # FULL build (content past the old 500-char cap), phone allocation.
    page = _page(
        "Intro paragraph.\n\n"
        + YT
        + "\n\n[Generic Post]("
        + GENERIC
        + ")\n\n"
        + FILLER,
        "post-1",
        toasts,
    )
    check(
        "full build: content really exceeds the old 500-char cap",
        len(page._full_markdown) > 500,
        repr(len(page._full_markdown)),
    )
    check(
        "full build renders the whole body — no collapse toggle",
        not [
            n
            for n in _collect(page, lambda n: isinstance(n, Gtk.Button))
            if n.get_label() == "Show more"
        ],
    )
    check(
        "phone build audits ZERO min-width offenders at 360",
        not list(walk_min_widths(page, 360)),
        repr(list(walk_min_widths(page, 360))[:4]),
    )

    cards = _cards(page)
    check(
        "standalone youtu.be line renders exactly one .link-card",
        len(cards) == 1,
        repr(len(cards)),
    )
    if not cards:
        print("SUMMARY: FAILURES (%d)" % len(failed))
        return 1
    card = cards[0]

    check(
        "the whole card is the click target (card IS a Gtk.Button)",
        isinstance(card, Gtk.Button),
        type(card).__name__,
    )

    texts = _texts(card)
    check(
        "card lines are service pill / title-or-pretty-URL / host",
        texts == ["YouTube", "youtu.be/dQw4w9WgXcQ", "youtu.be"],
        repr(texts),
    )

    slots = _collect(card, lambda n: n.has_css_class("link-card-thumb"))
    check("thumb slot exists", len(slots) == 1, repr(len(slots)))
    if slots:
        slot = slots[0]
        w = slot.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        h = slot.measure(Gtk.Orientation.VERTICAL, -1)[0]
        check("thumb slot is a FIXED 120x68 box", (w, h) == (120, 68), repr((w, h)))

    title = _labels(card)[1]
    check(
        "title line ellipsizes END at 2 lines (can never grow the card)",
        title.get_ellipsize() == Pango.EllipsizeMode.END and title.get_lines() == 2,
        repr((title.get_ellipsize(), title.get_lines())),
    )

    # -- 5. click -> Gtk.UriLauncher asked for the RAW url
    card.emit("clicked")
    check(
        "card click asks Gtk.UriLauncher for the raw url",
        _launches == [YT],
        repr(_launches),
    )

    # -- 5b. a failed launch surfaces a window toast (never silent)
    card._on_launch_done(None, None)
    check(
        "failed launch surfaces a window toast",
        toasts == ["Could not open link"],
        repr(toasts),
    )

    # -- 6. Q2 policy: generic service renders NO card, a plain link instead
    generic_labels = [
        lbl
        for lbl in _labels(page)
        if "<a href=" in (lbl.get_label() or "") or GENERIC in (lbl.get_label() or "")
    ]
    check(
        "generic-service URL renders no card (one card total)",
        len(_cards(page)) == 1,
    )
    check(
        "generic-service URL renders a plain linkified label",
        any(GENERIC in (lbl.get_label() or "") for lbl in generic_labels),
        repr([lbl.get_label() for lbl in generic_labels][:2]),
    )
    check(
        "generic-service label keeps the markdown title as link text",
        any(lbl.get_text() == "Generic Post" for lbl in generic_labels),
        repr([lbl.get_text() for lbl in generic_labels][:2]),
    )

    # -- 7. full build keeps the card and audits clean (G13 contract)
    check(
        "the full build keeps the .link-card",
        len(_cards(page)) == 1,
        repr(len(_cards(page))),
    )
    check(
        "full phone build audits ZERO min-width offenders at 360",
        not list(walk_min_widths(page, 360)),
        repr(list(walk_min_widths(page, 360))[:4]),
    )

    # -- a titled markdown link uses the title as the card title
    titled = _page("[Rick on video](%s)\n\n%s" % (YT, FILLER), "post-2", toasts)
    tcards = _cards(titled)
    check("titled markdown link renders a card", len(tcards) == 1, repr(len(tcards)))
    if tcards:
        check(
            "markdown title becomes the card title line",
            _texts(tcards[0]) == ["YouTube", "Rick on video", "youtu.be"],
            repr(_texts(tcards[0])),
        )

    check("no GTK error/critical records", not criticals, repr(criticals[:3]))

    print(
        "SUMMARY: %s (%d failures)"
        % ("ALL CHECKS PASS" if not failed else "FAILURES", len(failed))
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
