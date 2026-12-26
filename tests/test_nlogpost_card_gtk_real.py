"""Real-GTK nlog blog-card harness (NLOG-BLOGPOST).

Builds the REAL renderer widgets for an nlog article reference
(``nlogpost:1798283274:[[[[winter-o upkeep debug stx backup finished]]]]``):

  1. pending state  — article not local: the raw reference text renders as a
     real label (graceful-degradation contract) and a one-shot REQ by d-tag
     is recorded;
  2. local hit      — article in db: a real card (frame + button) shows the
     title/author/summary labels, and a real ``clicked`` emit hands the
     ArticleCard to the reader (NIPW1123-P1-C1 reader, reused);
  3. arrival swap   — the main.py fill contract: drain the pending holder and
     append the card; the raw text is gone.

Zero GTK criticals is itself an assertion (real Gtk.Label/Frame/Button
construction, real Pango ellipsize).

Standalone run (NOT under the pytest suite — conftest mocks gi):
    xvfb-run -a python3 tests/test_nlogpost_card_gtk_real.py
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

# Stub the gnostr package so the REAL renderer/longform modules load without
# running gnostr/__init__ (which needs a compiled GResource).
_gp = types.ModuleType("gnostr")
_gp.__path__ = [SRC]
sys.modules["gnostr"] = _gp
_ui = types.ModuleType("gnostr.ui")
_ui.__path__ = [os.path.join(SRC, "ui")]
sys.modules["gnostr.ui"] = _ui

try:
    from gnostr import renderer as renderer_mod
    from gnostr import longform
except Exception as e:  # Gst or another heavy dep missing
    print("SKIP: renderer import failed (%s)" % e)
    sys.exit(77)

SAMPLE = "nlogpost:1798283274:[[[[winter-o upkeep debug stx backup finished]]]]"
AUTHOR = "f6408d34bc5dfb8e5f3e9ae7033450dc9d904f8359da2fae12f1fbdc96d5d812"


def article_event():
    return {
        "id": "c" * 64,
        "pubkey": AUTHOR,
        "kind": 30023,
        "created_at": 1798283274,
        "content": "# Body\n\nthe long-form markdown body",
        "tags": [
            ["d", "1798283274"],
            ["title", "Winter-o upkeep"],
            ["summary", "debug stx backup finished"],
        ],
    }


class FakeDb:
    def __init__(self, event=None):
        self.event = event
        self.profile = {"display_name": "james"}

    def get_event_by_a(self, kind, pk, d):
        return self.event

    def get_profile(self, pk):
        return self.profile


class FakeClient:
    def __init__(self):
        self.requests = []

    def request_once(self, sub_id, filters):
        self.requests.append((sub_id, filters))


class FakeWindow:
    def __init__(self, db):
        self.db = db
        self.client = FakeClient()
        self.readers = []

    def show_article_reader(self, card):
        self.readers.append(card)


class FakePost:
    def __init__(self):
        self.pubkey = AUTHOR
        self.quote_widgets = []


def walk(w):
    yield w
    child = w.get_first_child()
    while child is not None:
        yield from walk(child)
        child = child.get_next_sibling()


def labels(root):
    return [w.get_label() for w in walk(root) if isinstance(w, Gtk.Label)]


failures = []


def check(cond, msg):
    if cond:
        print("PASS:", msg)
    else:
        print("FAIL:", msg)
        failures.append(msg)


def main():
    # 1. pending: raw text visible, one-shot REQ registered
    win = FakeWindow(FakeDb(event=None))
    pw = FakePost()
    box = renderer_mod.ContentRenderer.render(SAMPLE, win, pw)
    check(SAMPLE in labels(box), "pending card shows the raw reference text")
    check(
        len(win.client.requests) == 1
        and win.client.requests[0][1]
        == {"kinds": [30023], "authors": [AUTHOR], "#d": ["1798283274"], "limit": 1},
        "one-shot REQ by d-tag recorded",
    )
    coord = f"30023:{AUTHOR}:1798283274"
    check(
        pw.quote_widgets and pw.quote_widgets[0][0] == ("article", coord),
        "arrival swap registered under ('article', coordinate)",
    )

    # 2. local hit: rich card, click -> reader
    ev = article_event()
    win2 = FakeWindow(FakeDb(event=ev))
    pw2 = FakePost()
    box2 = renderer_mod.ContentRenderer.render(SAMPLE, win2, pw2)
    texts = labels(box2)
    check("Winter-o upkeep" in texts, "card shows the article title")
    check("james" in texts, "card shows the author name")
    check("debug stx backup finished" in texts, "card shows the summary preview")
    check(win2.client.requests == [], "local hit: no relay traffic")
    btn = next((w for w in walk(box2) if isinstance(w, Gtk.Button)), None)
    check(btn is not None, "card is wrapped in a clickable button")
    if btn is not None:
        btn.emit("clicked")
        check(
            len(win2.readers) == 1
            and win2.readers[0].d == "1798283274"
            and win2.readers[0].title == "Winter-o upkeep",
            "click hands the ArticleCard to the reader",
        )

    # 3. arrival swap contract (mirrors main.on_quote_event_received):
    #    drain the pending holder, append the card.
    holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    holder.append(Gtk.Label(label=SAMPLE, xalign=0))
    child = holder.get_first_child()
    while child is not None:
        holder.remove(child)
        child = holder.get_first_child()
    renderer_mod.ContentRenderer._append_article_card(holder, ev, win2)
    check(SAMPLE not in labels(holder), "swap drains the raw reference text")
    check("Winter-o upkeep" in labels(holder), "swap renders the card in its place")

    check(not criticals, "no GTK criticals (%s)" % (criticals[:2] or "clean"))

    print("%d failure(s)" % len(failures))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
