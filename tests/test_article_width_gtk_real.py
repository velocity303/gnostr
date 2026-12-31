"""Real-GTK article width audit harness (AW-BLOCKS §4.3, ART-WIDTH 2026-12-31).

Builds the REAL ArticleReaderPage from a fixture 30023 carrying EVERY
overflow vector from the strategy's audit list — a 120-char URL token, a
200-char code-fence line, an ASCII table, an <img width=800 style=...>
line, nested blockquotes, a base64 blob, a standalone LinkCard URL, a
generic markdown link whose TITLE carries the long token — plus a TITLE
tag that itself contains the long token — allocates it a phone size
(360x720), and asserts util/width_audit.walk_min_widths finds ZERO
min-width offenders at the phone limit (360) and at the desktop limit
(600).

ART-WIDTH (2026-12-31): the reader renders the FULL body from the first
frame (no collapse cap, no 'Show more'), so the audit runs on the whole
article — the old 500-char cut hid every vector past it. A second page
exercises the two profile-less widgets: the npub-fallback byline BUTTON
(a 63-char token in a non-wrapping button) and a nasty kind-1111 comment
row (long URL token, npub name).

Regression cases per fixed widget class at the end: every flaggable text
widget carries the G13 contract (wrap + WORD_CHAR + max_width_chars=1 +
hexpand) — title, summary, generic link label, byline name button label,
comment name row, comment binding caption.

Standalone run (NOT under the pytest suite — conftest mocks gi):
    xvfb-run -a python3 tests/test_article_width_gtk_real.py
Skips cleanly with exit code 77 (meson "skip") when real GTK4/Adw or a
display is unavailable.
"""

import base64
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
# gnostr.renderer): the harness records (url, kwargs) and mimics the real
# on_ready wiring (height request + shrinkable CONTAIN picture) so the
# width contract around images stays real without touching the network.
loader_calls = []
loader_kwargs = []


class _RecordingImageLoader:
    @staticmethod
    def load_image_into_widget(url, target, *args, **kwargs):
        loader_calls.append(url)
        loader_kwargs.append(kwargs)
        target.set_size_request(-1, 100)
        pic = Gtk.Picture()
        pic.set_can_shrink(True)
        pic.set_content_fit(Gtk.ContentFit.CONTAIN)
        pic.set_halign(Gtk.Align.FILL)
        target.append(pic)


_r = types.ModuleType("gnostr.renderer")
_r.ImageLoader = _RecordingImageLoader
sys.modules["gnostr.renderer"] = _r

import importlib.util  # noqa: E402

import gnostr.longform as longform  # noqa: E402  (real logic layer)
from gnostr.util.width_audit import walk_min_widths  # noqa: E402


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
COMMENTER = "d" * 64
ARTICLE_ID = "a" * 64

# -- the §4.3 vector fixture -------------------------------------------------

URL_120 = "https://example.org/" + "a" * 100  # exactly 120 chars, one token
CODE_200 = "x = " + "A" * 196  # exactly 200 chars on one fence line
B64 = base64.b64encode(b"livingonlinux width audit vector blob " * 40).decode()
IMG_URL = "https://cdn.example.org/media/opengraph-image-800.png"
# Standalone known-service URL -> LinkCard (link-enrichment §5.1 rule).
YT_URL = "https://youtu.be/dQw4w9WgXcQ"
GENERIC_URL = "https://blog.example.org/2026/12/31/hello-world"
# Generic markdown link whose TITLE carries the long token: the link label
# paints the title, so a WORD-mode wrap would take its min width from the
# 120-char token.
LINK_LONG_TITLE = "[unbroken " + URL_120 + "](" + GENERIC_URL + ")"

FIXTURE_TITLE = "Audit title with an unbroken token " + URL_120

FIXTURE_SUMMARY = "Every overflow vector in one article — full notes at " + URL_120

FIXTURE_MD = "\n\n".join(
    [
        "Intro paragraph with a **bold** claim and a long URL " + URL_120,
        YT_URL,
        LINK_LONG_TITLE,
        "```python\n" + CODE_200 + "\n```",
        "| id | name  | status  |\n"
        "|----|-------|---------|\n"
        "| 1  | alpha | ready   |\n"
        "| 2  | bravo | pending |",
        '<img src="%s" width="800" style="width:800px">' % IMG_URL,
        "> level one quote\n> > level two quote\n> > > level three quote",
        "Base64 blob inline: " + B64,
        "Closing paragraph — the full article ends here.",
    ]
)


def _article_fixture():
    return {
        "id": ARTICLE_ID,
        "pubkey": PUB,
        "kind": 30023,
        "created_at": 1763000000,
        "content": FIXTURE_MD,
        "tags": [
            ["d", "width-vectors"],
            ["title", FIXTURE_TITLE],
            ["published_at", "1763000000"],
            ["summary", FIXTURE_SUMMARY],
            ["image", "https://img.example/cover.png"],
        ],
    }


# Nasty kind-1111 comment: long URL token in the body, author with no
# cached profile (npub-fallback name row).
COMMENT_EV = {
    "id": "c" * 64,
    "pubkey": COMMENTER,
    "kind": 1111,
    "created_at": 1763000100,
    "content": "Great post — full notes at " + URL_120 + " (no truncation).",
    "tags": [["a", "30023:" + PUB + ":width-vectors"]],
}


class FakeDb:
    """Reader-side DB stub. With profile=False every get_profile misses,
    so the byline and the comment row both fall back to the 63-char npub
    form — the profile-less widget vectors."""

    def __init__(self, profile=True):
        self._profile = profile

    def get_event_by_a(self, kind, pubkey, dtag):
        return None

    def get_article_comments(self, event_id, address):
        return []

    def get_profile(self, pubkey):
        return {"name": "Alice"} if self._profile else {}

    def zap_totals_for_events(self, ids):
        return {}


class FakeClient:
    def __init__(self, comments=None):
        self._comments = comments or []

    def fetch_article_comments(self, card, done):
        # _on_comments_done(events, meta) — settle immediately
        done(list(self._comments), {})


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


def _is_label(widget):
    return isinstance(widget, Gtk.Label)


def _label_texts(root):
    return [(n.get_text() or "") for n in _collect(root, _is_label)]


def _g13(label):
    """The G13 wrap contract (G13 §4.1): character-wrapping, one-char
    minimum, hexpand so the column (not the label) owns the width."""
    return (
        label.get_wrap()
        and label.get_wrap_mode() == Pango.WrapMode.WORD_CHAR
        and label.get_max_width_chars() == 1
        and label.get_hexpand()
    )


def _byline_label(page):
    child = page.byline_btn.get_child()
    return child if isinstance(child, Gtk.Label) else None


def main():
    Adw.init()

    card = longform.parse_article_event(_article_fixture())
    check(
        "fixture 30023 parses (full body, past the old 500-char cap)",
        card is not None and len(card.markdown) > 500,
        repr(len(card.markdown) if card else None),
    )
    if card is None:
        for f in failures:
            print("FAIL: %s" % f)
        sys.exit(1)

    mw = types.SimpleNamespace(client=FakeClient(), db=FakeDb(), get_width=lambda: 360)
    page = articles_page.ArticleReaderPage(mw, card)
    page.set_size_request(360, 720)

    # -- ART-WIDTH: FULL render from the first frame — no collapse, no
    # 'Show more' (the old 500-char cut hid every vector past it).
    toggles = [
        n
        for n in _collect(page, lambda w: isinstance(w, Gtk.Button))
        if n.get_label() == "Show more"
    ]
    check(
        "no 'Show more' toggle anywhere in the reader",
        toggles == [],
        repr(len(toggles)),
    )

    texts = "\n".join(_label_texts(page))
    check(
        "full body carries every vector from the first frame",
        URL_120 in texts
        and CODE_200 in texts
        and B64 in texts
        and "| id | name  | status  |" in texts
        and "> > > level three quote" in texts
        and "Closing paragraph" in texts,
        repr(
            [
                v
                for v, ok in [
                    ("url", URL_120 in texts),
                    ("code", CODE_200 in texts),
                    ("b64", B64 in texts),
                    ("table", "| id |" in texts),
                    ("quote", "> > > level three quote" in texts),
                    ("tail", "Closing paragraph" in texts),
                ]
                if not ok
            ]
        ),
    )

    # -- the code vector is REAL: its label's own minimum blows the column,
    # and only the code viewport (AUTOMATIC, NEVER) absorbs it.
    code_sws = [
        n
        for n in _collect(page, lambda w: isinstance(w, Gtk.ScrolledWindow))
        if n.get_policy() == (Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
    ]
    check(
        "code fence renders in an AUTOMATIC/NEVER viewport",
        len(code_sws) == 1,
        repr(len(code_sws)),
    )
    if code_sws:
        inner = code_sws[0].get_child()
        while inner is not None and not isinstance(inner, Gtk.Label):
            inner = (
                inner.get_first_child() if hasattr(inner, "get_first_child") else None
            )
        check(
            "code viewport wraps a non-wrapping monospace label",
            inner is not None
            and not inner.get_wrap()
            and inner.has_css_class("monospace"),
        )
        if inner is not None:
            code_min = inner.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
            check(
                "the 200-char code line really exceeds the phone column "
                "(the viewport is what contains it)",
                CODE_200 in (inner.get_text() or "") and code_min > 360,
                repr(code_min),
            )
        check(
            "code viewport caps its height at 300 px",
            code_sws[0].get_max_content_height() == 300,
        )

    # -- image vectors: cover + body <img> line, both from the first frame.
    check(
        "cover and body image both reach the loader",
        loader_calls == ["https://img.example/cover.png", IMG_URL],
        repr(loader_calls),
    )
    check(
        "every image load passes the clamp-column width_hint (336)",
        bool(loader_kwargs) and all(k.get("width_hint") == 336 for k in loader_kwargs),
        repr([k.get("width_hint") for k in loader_kwargs]),
    )
    check(
        "the inert <img> tag text is gone (real picture instead)",
        'width="800"' not in texts,
    )

    # -- LinkCard vector: the standalone youtu.be line became a real card.
    cards = _collect(page, lambda w: "link-card" in (w.get_css_classes() or []))
    check(
        "standalone LinkCard URL renders a .link-card",
        len(cards) == 1,
        repr(len(cards)),
    )

    # -- THE audit: zero min-width offenders, phone and desktop.
    offenders = list(walk_min_widths(page, 360))
    check(
        "full phone build audits ZERO min-width offenders at 360",
        not offenders,
        repr(offenders[:6]),
    )
    page.set_size_request(600, 720)
    offenders = list(walk_min_widths(page, 600))
    check(
        "desktop allocation audits ZERO min-width offenders at 600",
        not offenders,
        repr(offenders[:6]),
    )

    # -- profile-less page: npub-fallback byline BUTTON + nasty comment row.
    mw2 = types.SimpleNamespace(
        client=FakeClient([COMMENT_EV]),
        db=FakeDb(profile=False),
        get_width=lambda: 360,
    )
    page2 = articles_page.ArticleReaderPage(mw2, card)
    page2.set_size_request(360, 720)
    bl = _byline_label(page2)
    check(
        "npub-fallback byline is a real button carrying the npub form",
        page2.byline_btn.get_label() is not None
        and "npub1" in page2.byline_btn.get_label(),
        repr(page2.byline_btn.get_label()),
    )
    check(
        "npub-fallback byline label wraps (G13)",
        bl is not None and _g13(bl),
        repr(bl.get_css_classes() if bl else None),
    )
    comment_texts = _label_texts(page2)
    check(
        "nasty comment row renders (npub name + long-token body)",
        any("npub1" in t and "·" in t for t in comment_texts)
        and any(URL_120 in t for t in comment_texts),
        repr(comment_texts[:4]),
    )
    offenders = list(walk_min_widths(page2, 360))
    check(
        "profile-less phone build audits ZERO min-width offenders at 360",
        not offenders,
        repr(offenders[:6]),
    )

    # -- regression cases per fixed widget class: every flaggable text
    # widget carries the G13 wrap contract.
    title_labels = [
        n
        for n in _collect(page, _is_label)
        if n.has_css_class("title-1") and (n.get_text() or "") == FIXTURE_TITLE
    ]
    check(
        "REGRESSION title label: G13 wrap contract",
        len(title_labels) == 1 and _g13(title_labels[0]),
        repr(len(title_labels)),
    )
    summ_labels = [
        n for n in _collect(page, _is_label) if (n.get_text() or "") == FIXTURE_SUMMARY
    ]
    check(
        "REGRESSION summary label: G13 wrap contract",
        len(summ_labels) == 1 and _g13(summ_labels[0]),
        repr(len(summ_labels)),
    )
    link_labels = [
        n
        for n in _collect(page, _is_label)
        if (n.get_text() or "").startswith("unbroken ")
    ]
    check(
        "REGRESSION generic link label: G13 wrap contract",
        len(link_labels) == 1 and _g13(link_labels[0]),
        repr(len(link_labels)),
    )
    name_rows = [
        n
        for n in _collect(page2, _is_label)
        if "npub1" in (n.get_text() or "") and "·" in (n.get_text() or "")
    ]
    check(
        "REGRESSION comment name row: G13 wrap contract",
        len(name_rows) == 1 and _g13(name_rows[0]),
        repr(len(name_rows)),
    )

    check("no GTK criticals during the run", not criticals, repr(criticals[:4]))

    print("%d checks, %d failures" % (checks_run, len(failures)))
    sys.exit(1 if failures else 0)


main()
