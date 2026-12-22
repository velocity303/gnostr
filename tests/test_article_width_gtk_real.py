"""Real-GTK article width audit harness (AW-BLOCKS, article-width §4.3).

Builds the REAL ArticleReaderPage from a fixture 30023 carrying EVERY
overflow vector from the strategy's audit list — a 120-char URL, a
200-char code-fence line, an ASCII table, an <img width=800 style=...>
line, nested blockquotes and a base64 blob — allocates it a phone size
(360x720), and asserts util/width_audit.walk_min_widths finds ZERO
min-width offenders at the phone limit (360) and at the desktop limit
(600), both collapsed and after a real 'Show more' click.

This is the exit-criteria harness for Phase B: the code vector must land
in its own horizontal viewport (absorbed minimum), the image vector must
reach the loader with the clamp-column width_hint (not the old hardcoded
600), and every prose vector must wrap inside the column (G13 WORD_CHAR).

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
ARTICLE_ID = "a" * 64

# -- the §4.3 vector fixture -------------------------------------------------

URL_120 = "https://example.org/" + "a" * 100  # exactly 120 chars, one token
CODE_200 = "x = " + "A" * 196  # exactly 200 chars on one fence line
B64 = base64.b64encode(b"livingonlinux width audit vector blob " * 40).decode()
IMG_URL = "https://cdn.example.org/media/opengraph-image-800.png"

FIXTURE_MD = "\n\n".join(
    [
        "Intro paragraph with a **bold** claim and a long URL " + URL_120,
        "```python\n" + CODE_200 + "\n```",
        "| id | name  | status  |\n"
        "|----|-------|---------|\n"
        "| 1  | alpha | ready   |\n"
        "| 2  | bravo | pending |",
        '<img src="%s" width="800" style="width:800px">' % IMG_URL,
        "> level one quote\n> > level two quote\n> > > level three quote",
        "Base64 blob inline: " + B64,
        "Closing paragraph so the tail stays reachable after Show more.",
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
            ["title", "Width Vectors Test"],
            ["published_at", "1763000000"],
            ["summary", "Every overflow vector in one article."],
            ["image", "https://img.example/cover.png"],
        ],
    }


class FakeDb:
    """Reader-side DB stub: no offline comments, no receipts, and a short
    author name (a real profile — the npub-fallback byline is a separate
    concern outside this phase's vector list)."""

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
        # _on_comments_done(events, meta) — settle immediately, no comments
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


def _click(button):
    button.emit("clicked")


def _label_texts(root):
    return [
        (n.get_text() or "") for n in _collect(root, lambda w: isinstance(w, Gtk.Label))
    ]


def main():
    Adw.init()

    card = longform.parse_article_event(_article_fixture())
    check(
        "fixture 30023 parses past the collapse cap",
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

    # -- collapsed build: the cut lands inside the fence/table region, so
    # the code viewport is already live in the collapsed tree.
    offenders = list(walk_min_widths(page, 360))
    check(
        "collapsed phone build audits ZERO min-width offenders at 360",
        not offenders,
        repr(offenders[:6]),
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

    # -- image vectors are checked AFTER Show more below: the 500-char cut
    # lands mid-<img>-tag (img starts at 492), so the collapsed build only
    # ever sees the cover; the expanded rebuild carries the full tag.
    # -- Show more: real click rebuilds the block stream with the FULL text.
    toggles = [
        n
        for n in _collect(page, lambda w: isinstance(w, Gtk.Button))
        if n.get_label() == "Show more"
    ]
    check(
        "collapsed body shows the flat 'Show more' toggle",
        len(toggles) == 1,
        repr(len(toggles)),
    )
    if toggles:
        _click(toggles[0])
    texts = "\n".join(_label_texts(page))
    check(
        "expanded body carries every vector",
        URL_120 in texts
        and CODE_200 in texts
        and B64 in texts
        and "| id | name  | status  |" in texts
        and "> > > level three quote" in texts,
        repr(
            [
                v
                for v, ok in [
                    ("url", URL_120 in texts),
                    ("code", CODE_200 in texts),
                    ("b64", B64 in texts),
                    ("table", "| id |" in texts),
                    ("quote", "> > > level three quote" in texts),
                ]
                if not ok
            ]
        ),
    )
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

    offenders = list(walk_min_widths(page, 360))
    check(
        "expanded phone build audits ZERO min-width offenders at 360",
        not offenders,
        repr(offenders[:6]),
    )

    # -- desktop allocation: same tree, wider limit.
    page.set_size_request(600, 720)
    offenders = list(walk_min_widths(page, 600))
    check(
        "desktop allocation audits ZERO min-width offenders at 600",
        not offenders,
        repr(offenders[:6]),
    )

    check("no GTK criticals during the run", not criticals, repr(criticals[:4]))

    print("%d checks, %d failures" % (checks_run, len(failures)))
    sys.exit(1 if failures else 0)


main()
