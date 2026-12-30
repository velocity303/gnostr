"""Real-GTK prose-link harness (link-enrichment-v1 Slice B).

The tier-1 markup table proves the string contract; mock-gi cannot prove the
WIDGET contract (the FLX1 bug class). Under real Gtk4 this harness asserts:

  1. The reader's PROSE label carries real <a href=...> markup for a bare
     URL — the §0 vector on real widgets: href/display are the URL and the
     URL-internal '_b_' is NOT italicized (no <i> anywhere in that label).
  2. The prose label's activate-link wiring is real: the production handler
     (ArticleReaderPage._on_prose_activate_link) is connected and FIRES on a
     real 'activate-link' emission, and it returns False so GTK4's default
     handler opens the URI via Gtk.UriLauncher (spec §4 / open Q5). The test
     connects its own handler AFTER the page and returns True from it, so
     the default launcher never runs here (no browser on the CI host).

Standalone run (NOT under the pytest suite — conftest mocks gi):
    xvfb-run -a python3 tests/test_article_links_gtk_real.py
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
    from gi.repository import Adw, GLib, Gtk
except Exception as e:
    print("SKIP: real GTK4/Adw unavailable (%s)" % e)
    sys.exit(77)

if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    print("SKIP: no display (run under xvfb-run)")
    sys.exit(77)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src", "gnostr")

# GTK criticals/errors captured through the log handler (4-arg form — the
# 1-arg binding raises TypeError in PyGObject).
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


class _RecordingImageLoader:
    @staticmethod
    def load_image_into_widget(url, target, *args, **kwargs):
        target.append(Gtk.Picture())


_r = types.ModuleType("gnostr.renderer")
_r.ImageLoader = _RecordingImageLoader
sys.modules["gnostr.renderer"] = _r

import gnostr.longform as longform  # noqa: E402  (real logic layer)

PUB = "b" * 64
URL = "https://example.com/a_b_c"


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


def _article_fixture():
    return {
        "id": "a" * 64,
        "pubkey": PUB,
        "kind": 30023,
        "created_at": 1763000000,
        "content": "Deep dive.\n\nsee " + URL + " end.",
        "tags": [
            ["d", "post-1"],
            ["title", "Links Post"],
        ],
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


# These PyGObject bindings expose no Gtk.Label.get_markup (only get_label,
# which strips tags), so record every set_markup call to inspect the real
# markup a label was handed.
_markup_log = {}
_orig_set_markup = Gtk.Label.set_markup


def _record_markup(self, markup):
    _markup_log[self] = markup
    return _orig_set_markup(self, markup)


Gtk.Label.set_markup = _record_markup


def main():
    Adw.init()
    failed = 0

    def check(name, cond, detail=""):
        nonlocal failed
        if cond:
            print("PASS: %s" % name)
        else:
            failed += 1
            print("FAIL: %s%s" % (name, (" (%s)" % detail) if detail else ""))

    # Patch the production handler BEFORE the page is built so the connect
    # inside _build_blocks wires the recorder: proves the wiring exists (an
    # unconnected label would leave the recorder empty).
    orig_handler = articles_page.ArticleReaderPage._on_prose_activate_link
    production_fired = []

    def _spy(label, uri):
        production_fired.append(uri)
        return orig_handler(label, uri)

    articles_page.ArticleReaderPage._on_prose_activate_link = staticmethod(_spy)

    card = longform.parse_article_event(_article_fixture())
    if card is None:
        print("FAIL: fixture 30023 did not parse")
        return 1
    mw = types.SimpleNamespace(
        client=FakeClient(), db=FakeDb(), show_profile=lambda pk: None
    )
    page = articles_page.ArticleReaderPage(mw, card)

    # 1. The §0 vector on real widgets: exactly one prose label carries the
    #    <a href> and its '_b_' stayed literal (no <i> in that label).
    link_labels = [
        lbl
        for lbl in _collect(page, lambda n: isinstance(n, Gtk.Label))
        if "<a href=" in _markup_log.get(lbl, "")
    ]
    check(
        "exactly one prose label carries <a href= markup",
        len(link_labels) == 1,
        repr(len(link_labels)),
    )
    if link_labels:
        mk = _markup_log[link_labels[0]]
        check(
            "href and display are the raw URL (no double-escape)",
            '<a href="%s">%s</a>' % (URL, URL) in mk,
            mk,
        )
        check(
            "URL-internal _b_ is NOT italicized (no <i> in the label)",
            "<i>" not in mk,
            mk,
        )
        check(
            "trailing '.' sits OUTSIDE the anchor (spec §4)",
            mk.endswith("</a> end."),
            mk,
        )

        # 2. activate-link fires on the real signal. The test's own handler
        #    is connected AFTER the production one and returns True, so the
        #    default Gtk.UriLauncher never runs on the CI host.
        launcher_guard = []

        def _stop_default(_lbl, _uri):
            launcher_guard.append(_uri)
            return True

        link_labels[0].connect("activate-link", _stop_default)
        link_labels[0].emit("activate-link", URL)
        check(
            "production activate-link handler fired on the real signal",
            production_fired == [URL],
            repr(production_fired),
        )
        check(
            "signal chain reached the test handler (signal is live)",
            launcher_guard == [URL],
            repr(launcher_guard),
        )

    # 3. The production handler defers to GTK4's default (returns False) —
    #    that is what routes the URI to Gtk.UriLauncher / the Flatpak portal.
    check(
        "production handler returns False (GTK4 default opens the URI)",
        orig_handler(None, URL) is False,
    )

    # 4. No GTK criticals during the whole run (a broken <a> attribute would
    #    surface here as a markup parse critical).
    check("no GTK error/critical records", not criticals, repr(criticals))

    print(
        "SUMMARY: %s (%d failures)"
        % ("ALL CHECKS PASS" if not failed else "FAILURES", failed)
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
