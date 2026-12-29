"""Real-GTK RTL direction harness (MOBILE-ART-P1, mobile-articles-v1 §2.4).

Builds the REAL ArticleReaderPage from an Arabic fixture 30023 and a Latin
fixture 30023 and asserts the RESOLVED base direction on real widgets:

- Arabic reader: the content box (Clamp child) get_direction()==RTL;
- Latin reader: the content box get_direction()==LTR (set explicitly —
  GTK4 has no direction inheritance, so every document widget carries
  its direction itself);
- the title + byline labels FOLLOW the document direction (resolved RTL
  inside the Arabic reader; never pinned LTR), and the code-block label is
  pinned LTR even inside the RTL document;
- the card list matches the reader: ArticlesPage._render_card (real method
  on a minimal fake self — real Gtk.ListBoxRow/ListBox widgets) renders the
  Arabic card box RTL and the Latin card box LTR.

Standalone run (NOT under the pytest suite — conftest mocks gi):
    xvfb-run -a python3 tests/test_article_rtl_gtk_real.py
Skips cleanly with exit code 77 (meson "skip") when real GTK4/Adw or a
display is unavailable.
"""

import os
import sys
import types

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, GLib, Gtk
except Exception as e:
    print("SKIP: real GTK4/Adw unavailable (%s)" % e)
    sys.exit(77)

if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    print("SKIP: no display (run under xvfb-run)")
    sys.exit(77)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src", "gnostr")

criticals = []


def _log_handler(domain, level, message, user_data):
    criticals.append("%s: %s" % (domain, message.strip()))


GLib.log_set_handler(
    None,
    GLib.LogLevelFlags.LEVEL_ERROR | GLib.LogLevelFlags.LEVEL_CRITICAL,
    _log_handler,
    None,
)

# Stub the gnostr package so the REAL longform/articles_page modules load
# without running gnostr/__init__ (which needs a compiled GResource).
_gp = types.ModuleType("gnostr")
_gp.__path__ = [SRC]
sys.modules["gnostr"] = _gp
_ui = types.ModuleType("gnostr.ui")
_ui.__path__ = [os.path.join(SRC, "ui")]
sys.modules["gnostr.ui"] = _ui


# Cover/body loader stubbed at the module boundary (the reader lazy-imports
# gnostr.renderer): direction checks never touch the network.
class _NoopImageLoader:
    @staticmethod
    def load_image_into_widget(url, target, *args, **kwargs):
        target.set_size_request(-1, 40)


_r = types.ModuleType("gnostr.renderer")
_r.ImageLoader = _NoopImageLoader
sys.modules["gnostr.renderer"] = _r

import importlib.util  # noqa: E402

import gnostr.longform as longform  # noqa: E402  (real logic layer)


def _load_articles_page():
    spec = importlib.util.spec_from_file_location(
        "gnostr.ui.articles_page", os.path.join(SRC, "ui", "articles_page.py")
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["gnostr.ui.articles_page"] = mod
    spec.loader.exec_module(mod)
    return mod


articles_page = _load_articles_page()

PUB = "b" * 64

# -- fixtures ---------------------------------------------------------------
# The Arabic pair mirrors the spec's V2 vector: Arabic title AND Arabic
# body, with one fenced code block the pin must keep LTR. The Latin pair
# mirrors V2's 'x = 1; // code' case and also carries a code fence so the
# LTR pin is asserted in both documents.
AR_TITLE = "مرحبا بالعالم"
AR_MD = "\n\n".join(
    [
        "هذا اختبار للقراءة من اليمين إلى اليسار في قارئ المقالات.",
        "```python\nx = 1  # code stays LTR\n```",
        "فقرة ختامية قصيرة.",
    ]
)
LAT_TITLE = "Hello world"
LAT_MD = "\n\n".join(
    [
        "x = 1; // code stays LTR",
        "```python\nprint('hello')\n```",
        "Closing paragraph.",
    ]
)


def _article_fixture(d, title, md):
    return {
        "id": (d * 3)[:64],
        "pubkey": PUB,
        "kind": 30023,
        "created_at": 1763000000,
        "content": md,
        "tags": [
            ["d", d],
            ["title", title],
            ["published_at", "1763000000"],
        ],
    }


class FakeDb:
    def get_event_by_a(self, kind, pubkey, dtag):
        return None

    def get_article_comments(self, event_id, address):
        return []

    def get_profile(self, pubkey):
        return {"name": "Alice"}

    def zap_totals_for_events(self, ids):
        return {}


class FakeClient:
    def fetch_article_comments(self, card, done):
        done([], {})


failures = []
checks_run = 0


def check(name, ok, detail=""):
    global checks_run
    checks_run += 1
    print(
        ("PASS" if ok else "FAIL")
        + ": "
        + name
        + ((" — " + detail) if (detail and not ok) else "")
    )
    if not ok:
        failures.append(name)


def _walk(widget):
    child = widget.get_first_child()
    while child is not None:
        yield child
        yield from _walk(child)
        child = child.get_next_sibling()


def _collect(root, pred):
    return [n for n in _walk(root) if pred(n)]


def _resolved_direction(widget):
    """The direction a widget itself reports; GTK4 does NOT inherit (an
    unset widget returns the global default, never NONE), so this is the
    widget's own value — the parent walk is a harmless guard in case a
    future gi build exposes the computed direction instead."""
    while widget is not None:
        d = widget.get_direction()
        if d != Gtk.TextDirection.NONE:
            return d
        widget = widget.get_parent()
    return Gtk.TextDirection.LTR  # GTK's default root direction


def _content_box(root):
    """The reader's content box: the single AdwClamp's child (§2.4 site)."""
    clamps = _collect(root, lambda w: isinstance(w, Adw.Clamp))
    if len(clamps) != 1:
        return None
    return clamps[0].get_child()


def _build_reader(card):
    mw = types.SimpleNamespace(client=FakeClient(), db=FakeDb(), get_width=lambda: 360)
    page = articles_page.ArticleReaderPage(mw, card)
    page.set_size_request(360, 720)
    return page


def _card_row(card):
    """Real ArticlesPage._render_card bound to a minimal fake self — the
    tier-2 widget-realism pattern (real ListBoxRow + ListBox, no full-page
    client/feed plumbing needed for the direction one-liner)."""
    fake = types.SimpleNamespace(
        _cards={},
        _row_by_id={},
        _row_by_addr={},
        list_box=Gtk.ListBox(),
        _empty=Gtk.Label(),
        main_window=types.SimpleNamespace(get_width=lambda: 360),
        _on_row_activated=lambda lb, row: None,
        _zap_sats=lambda eid: 0,
        db=FakeDb(),
    )
    articles_page.ArticlesPage._render_card(fake, card)
    return fake.list_box.get_last_child()


def main():
    Adw.init()

    rtl = Gtk.TextDirection.RTL
    ltr = Gtk.TextDirection.LTR

    ar_card = longform.parse_article_event(_article_fixture("ar", AR_TITLE, AR_MD))
    lat_card = longform.parse_article_event(_article_fixture("la", LAT_TITLE, LAT_MD))
    check(
        "both fixtures parse into ArticleCards",
        ar_card is not None and lat_card is not None,
    )
    if ar_card is None or lat_card is None:
        for f in failures:
            print("FAIL: %s" % f)
        sys.exit(1)

    # -- Arabic reader: content box resolves RTL, title/byline follow -------
    page = _build_reader(ar_card)
    body = _content_box(page)
    check(
        "arabic reader content box get_direction()==RTL",
        body is not None and body.get_direction() == rtl,
        repr(None if body is None else body.get_direction()),
    )
    if body is not None:
        # GTK4 has NO direction inheritance (gtkwidget.c 4.20: get_direction
        # returns the widget's own value or the GLOBAL default — never the
        # parent's), so every document widget must carry the direction
        # explicitly; _resolved_direction() guards either mode, and
        # != LTR catches a child pinned the wrong way.
        title_labels = _collect(
            body,
            lambda w: isinstance(w, Gtk.Label) and (w.get_text() or "") == AR_TITLE,
        )
        check(
            "arabic reader title label follows the document (RTL)",
            len(title_labels) == 1
            and _resolved_direction(title_labels[0]) == rtl
            and title_labels[0].get_direction() != ltr,
            repr(len(title_labels)),
        )
        # The byline NAME is a flat Gtk.Button (house actionable-byline
        # pattern) — assert on the app-owned button, not GtkButton's
        # internal template label (an implementation detail no app code
        # can set). The byline box + button + rest label all carry the
        # document direction explicitly.
        byline_btns = _collect(
            body,
            lambda w: isinstance(w, Gtk.Button) and "Alice" in (w.get_label() or ""),
        )
        check(
            "arabic reader byline button follows the document (RTL)",
            len(byline_btns) == 1
            and _resolved_direction(byline_btns[0]) == rtl
            and byline_btns[0].get_direction() != ltr,
            repr(len(byline_btns)),
        )
        byline_rest = _collect(
            body,
            lambda w: isinstance(w, Gtk.Label)
            and (w.get_text() or "").startswith("· "),
        )
        check(
            "arabic reader byline rest label follows the document (RTL)",
            len(byline_rest) == 1
            and _resolved_direction(byline_rest[0]) == rtl
            and byline_rest[0].get_direction() != ltr,
            repr(len(byline_rest)),
        )
        prose = _collect(
            body,
            lambda w: isinstance(w, Gtk.Label) and "يمين" in (w.get_text() or ""),
        )
        check(
            "arabic prose block label follows the document direction (RTL)",
            len(prose) == 1
            and _resolved_direction(prose[0]) == rtl
            and prose[0].get_direction() != ltr,
            repr(len(prose)),
        )

    # -- code pinned LTR inside the RTL document ----------------------------
    code_labels = _collect(
        page, lambda w: isinstance(w, Gtk.Label) and w.has_css_class("monospace")
    )
    check(
        "arabic reader has its code label",
        len(code_labels) == 1,
        repr(len(code_labels)),
    )
    if code_labels:
        code = code_labels[0]
        check(
            "code label stays LTR inside the RTL document (explicit pin)",
            code.get_direction() == ltr and _resolved_direction(code) == ltr,
            repr((code.get_direction(), _resolved_direction(code))),
        )

    # -- Latin reader: explicit LTR ------------------------------------------
    page_lat = _build_reader(lat_card)
    body_lat = _content_box(page_lat)
    check(
        "latin reader content box get_direction()==LTR (explicit, not NONE)",
        body_lat is not None and body_lat.get_direction() == ltr,
        repr(None if body_lat is None else body_lat.get_direction()),
    )
    code_lat = _collect(
        page_lat, lambda w: isinstance(w, Gtk.Label) and w.has_css_class("monospace")
    )
    check(
        "latin reader code label get_direction()==LTR",
        len(code_lat) == 1 and code_lat[0].get_direction() == ltr,
        repr(len(code_lat)),
    )

    # -- cards match the reader (ArticlesPage._render_card) -----------------
    row_ar = _card_row(ar_card)
    box_ar = row_ar.get_child() if row_ar is not None else None
    check(
        "arabic card box get_direction()==RTL",
        box_ar is not None and box_ar.get_direction() == rtl,
        repr(None if box_ar is None else box_ar.get_direction()),
    )
    if box_ar is not None:
        card_title = _collect(
            box_ar,
            lambda w: isinstance(w, Gtk.Label) and (w.get_text() or "") == AR_TITLE,
        )
        check(
            "arabic card title label follows the document (RTL)",
            len(card_title) == 1
            and _resolved_direction(card_title[0]) == rtl
            and card_title[0].get_direction() != ltr,
            repr(len(card_title)),
        )
    row_lat = _card_row(lat_card)
    box_lat = row_lat.get_child() if row_lat is not None else None
    check(
        "latin card box get_direction()==LTR",
        box_lat is not None and box_lat.get_direction() == ltr,
        repr(None if box_lat is None else box_lat.get_direction()),
    )

    check("no GTK criticals during the run", not criticals, repr(criticals[:4]))

    print("%d checks, %d failures" % (checks_run, len(failures)))
    sys.exit(1 if failures else 0)


main()
