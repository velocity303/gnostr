"""NLOG-BLOGPOST tier-1: nlog article references render as blog cards.

The user-visible bug: a note whose content is an nlog cross-reference
(``nlogpost:1798283274:[[[[winter-o upkeep debug stx backup finished]]]]``)
showed as raw text in the feed. The fix parses the reference (longform),
resolves the kind-30023 article by ``30023:<note-author>:<d-tag>`` (the
reference carries no author — nlog self-references), renders a rich card
that opens the existing long-form reader, and — when the article is not
local — keeps the raw text visible while a one-shot REQ fetches it, so an
unfetchable target degrades to exactly the old behavior.

House patterns: pure parsing imports the real GTK-free ``longform`` module;
widget-building methods are ast-extracted and exec'd against recording fake
widgets (mock gi gives no readable labels); the main.py fill loop is
ast-extracted onto a FakeWindow.
"""

import ast
import json
from pathlib import Path
from types import SimpleNamespace

from gnostr import longform
from gnostr import renderer as renderer_mod
from gnostr import main as main_mod
from gnostr.renderer import ContentRenderer

SRC = Path(__file__).resolve().parent.parent / "src/gnostr"

# The exact note from the user feedback (~/Briefcase/output.txt line 1638).
SAMPLE = "nlogpost:1798283274:[[[[winter-o upkeep debug stx backup finished]]]]"
AUTHOR = "f6408d34bc5dfb8e5f3e9ae7033450dc9d904f8359da2fae12f1fbdc96d5d812"


def _extract_method(module, cls_name, meth_name, extra_ns=None):
    """Exec one method's ClassDef body against a copy of the module globals.

    House pattern: methods that build Gtk widgets need fake widget classes
    injected via extra_ns; the mock-gi imports give no readable labels.
    """
    tree = ast.parse(Path(module.__file__).read_text())
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == cls_name:
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef) and sub.name == meth_name:
                    sub.decorator_list = []
                    ns = dict(vars(module))
                    if extra_ns:
                        ns.update(extra_ns)
                    exec(
                        compile(ast.Module(body=[sub], type_ignores=[]), "<x>", "exec"),
                        ns,
                    )
                    return ns[meth_name]
    raise AssertionError(f"{cls_name}.{meth_name} not found")


def _extract_function(module, fn_name, extra_ns=None):
    tree = ast.parse(Path(module.__file__).read_text())
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == fn_name:
            ns = dict(vars(module))
            if extra_ns:
                ns.update(extra_ns)
            exec(compile(ast.Module(body=[node], type_ignores=[]), "<x>", "exec"), ns)
            return ns[fn_name]
    raise AssertionError(f"{fn_name} not found")


# --- recording fake widget toolkit ------------------------------------------


class FLabel:
    def __init__(self, label=None, **kw):
        self.label = label
        self.kw = kw
        self.css = []

    def add_css_class(self, c):
        self.css.append(c)

    def set_ellipsize(self, m):
        self.ellipsize = m

    def set_wrap(self, b):
        self.wrap = b

    def set_lines(self, n):
        self.nlines = n


class FBox:
    def __init__(self, **kw):
        self.children = []
        self.kw = kw
        self.handlers = {}

    def append(self, w):
        self.children.append(w)

    def get_first_child(self):
        return self.children[0] if self.children else None

    def remove(self, w):
        self.children.remove(w)

    def set_child(self, w):
        self.child = w

    def connect(self, sig, cb):
        self.handlers[sig] = cb


class FFrame:
    def __init__(self, **kw):
        self.kw = kw
        self.child = None

    def set_child(self, w):
        self.child = w


class FButton(FBox):
    pass


class _Orient:
    VERTICAL = "vertical"


class FGtk:
    Box = FBox
    Label = FLabel
    Frame = FFrame
    Button = FButton
    Orientation = _Orient


class FAvatar:
    def __init__(self, **kw):
        self.kw = kw

    def set_custom_image(self, t):
        self.image = t


class FAdw:
    Avatar = FAvatar


class FPango:
    class EllipsizeMode:
        END = "end"


class FImageLoader:
    @staticmethod
    def load_avatars(url, cb):
        pass


FAKES = {
    "Gtk": FGtk,
    "Adw": FAdw,
    "Pango": FPango,
    "ImageLoader": FImageLoader,
}


def article_event(pk=AUTHOR, d="1798283274", title="Winter-o upkeep", summary=None):
    tags = [["d", d], ["title", title]]
    if summary:
        tags.append(["summary", summary])
    return {
        "id": "c" * 64,
        "pubkey": pk,
        "kind": 30023,
        "created_at": 1798283274,
        "content": "# Body\n\nthe long-form markdown body",
        "tags": tags,
    }


class FakeDb:
    def __init__(self, event=None, profile=None):
        self.event = event
        self.profile = profile
        self.by_a_calls = []

    def get_event_by_a(self, kind, pk, d):
        self.by_a_calls.append((kind, pk, d))
        return self.event

    def get_profile(self, pk):
        return self.profile


class FakeClient:
    def __init__(self):
        self.requests = []

    def request_once(self, sub_id, filters):
        self.requests.append((sub_id, filters))


class FakeWindow:
    def __init__(self, db=None, client=None):
        self.db = db if db is not None else FakeDb()
        self.client = client if client is not None else FakeClient()
        self.readers = []
        self.threads = []
        self.toasts = []

    def show_article_reader(self, card):
        self.readers.append(card)

    def show_thread(self, eid, pk, content):
        self.threads.append((eid, pk, content))

    def add_toast(self, t):
        self.toasts.append(t)


class FakePost:
    def __init__(self, pubkey=AUTHOR):
        if pubkey is not None:
            self.pubkey = pubkey
        self.quote_widgets = []


# --- parse_nlogpost (pure, real module) --------------------------------------


def test_parse_sample_note():
    hits = longform.parse_nlogpost(SAMPLE)
    assert len(hits) == 1
    start, end, d, title = hits[0]
    assert d == "1798283274"
    assert title == "winter-o upkeep debug stx backup finished"
    assert SAMPLE[start:end] == SAMPLE  # the whole note is the reference


def test_parse_unwrapped_title():
    text = "read this: nlogpost:1700000000:plain title here"
    hits = longform.parse_nlogpost(text)
    assert len(hits) == 1
    start, end, d, title = hits[0]
    assert d == "1700000000"
    assert title == "plain title here"
    assert text[:start] == "read this: "


def test_parse_mid_text_span():
    text = f"before {SAMPLE} after"
    start, end, d, title = longform.parse_nlogpost(text)[0]
    assert text[start:end] == SAMPLE
    assert text[:start] == "before "
    assert text[end:] == " after"


def test_parse_rejects_malformed():
    for bad in (
        "",
        "nlogpost:123:",  # empty title
        "nlogpost:123:   ",  # whitespace title
        "nlogpost:abc:title",  # non-numeric d-tag
        "nlogpost:123:[[[[ ]]]]",  # wrapper-only title
        "not a ref",
    ):
        assert longform.parse_nlogpost(bad) == [], bad


def test_parse_multiple_refs():
    text = "nlogpost:1:[[[[one]]]]\nnlogpost:2:two"
    hits = longform.parse_nlogpost(text)
    assert [(h[2], h[3]) for h in hits] == [("1", "one"), ("2", "two")]


# --- render() integration (mock gi, real ContentRenderer) --------------------
#
# render() escapes text through GLib.markup_escape_text, which is a Mock under
# the mock-gi conftest (emphasis_to_pango then raises and render swallows it).
# The bolt11 harness patches the same hole; do the same here.


def _patch_escape(monkeypatch):
    import html as _html

    monkeypatch.setattr(
        renderer_mod.GLib,
        "markup_escape_text",
        lambda s: _html.escape(s, quote=False),
        raising=False,
    )


def test_render_sample_registers_fetch(monkeypatch):
    _patch_escape(monkeypatch)
    win = FakeWindow(db=FakeDb(event=None), client=FakeClient())
    pw = FakePost()
    ContentRenderer.render(SAMPLE, win, pw)
    assert len(win.client.requests) == 1
    sub_id, filt = win.client.requests[0]
    assert sub_id.startswith("quote_a_")
    assert filt == {
        "kinds": [30023],
        "authors": [AUTHOR],
        "#d": ["1798283274"],
        "limit": 1,
    }
    coord = f"30023:{AUTHOR}:1798283274"
    assert ("article", coord) in [k for k, _box in pw.quote_widgets]


def test_render_no_author_degrades_to_raw(monkeypatch):
    _patch_escape(monkeypatch)
    win = FakeWindow()
    pw = FakePost(pubkey=None)  # no author on the widget
    ContentRenderer.render(SAMPLE, win, pw)
    assert win.client.requests == []
    assert pw.quote_widgets == []


def test_render_local_hit_no_fetch(monkeypatch):
    _patch_escape(monkeypatch)
    ev = article_event()
    win = FakeWindow(db=FakeDb(event=ev), client=FakeClient())
    pw = FakePost()
    built = []
    orig = ContentRenderer._append_article_card
    ContentRenderer._append_article_card = staticmethod(
        lambda box, event, window: built.append(event)
    )
    try:
        ContentRenderer.render(SAMPLE, win, pw)
    finally:
        ContentRenderer._append_article_card = orig
    assert built == [ev]
    assert win.client.requests == []


# --- _add_nlogpost_card (ast-extracted, fake widgets) -------------------------


def test_nlogpost_card_pending_shows_raw_text():
    calls = {"cards": []}
    shim = SimpleNamespace(
        _add_text=staticmethod(lambda box, text: box.append(FLabel(label=text))),
        _append_article_card=staticmethod(
            lambda box, event, window: calls["cards"].append(event)
        ),
    )
    add = _extract_method(
        renderer_mod,
        "ContentRenderer",
        "_add_nlogpost_card",
        extra_ns={"Gtk": FGtk, "ContentRenderer": shim},
    )
    win = FakeWindow(db=FakeDb(event=None), client=FakeClient())
    pw = FakePost()
    box = FBox()
    add(box, SAMPLE, "1798283274", "winter-o upkeep", win, pw)
    # pending state: the raw reference text is what the user sees (graceful
    # degradation if the fetch never answers)
    holder = box.children[0]
    assert holder.children[0].label == SAMPLE
    # one-shot fetch by d-tag, registered for the arrival swap
    assert win.client.requests[0][1]["#d"] == ["1798283274"]
    assert pw.quote_widgets[0][0] == ("article", f"30023:{AUTHOR}:1798283274")
    assert calls["cards"] == []


def test_nlogpost_card_local_hit_builds_card():
    calls = {"cards": []}
    ev = article_event()
    shim = SimpleNamespace(
        _add_text=staticmethod(lambda box, text: box.append(FLabel(label=text))),
        _append_article_card=staticmethod(
            lambda box, event, window: calls["cards"].append(event)
        ),
    )
    add = _extract_method(
        renderer_mod,
        "ContentRenderer",
        "_add_nlogpost_card",
        extra_ns={"Gtk": FGtk, "ContentRenderer": shim},
    )
    win = FakeWindow(db=FakeDb(event=ev), client=FakeClient())
    pw = FakePost()
    box = FBox()
    add(box, SAMPLE, "1798283274", "winter-o upkeep", win, pw)
    assert calls["cards"] == [ev]
    assert win.client.requests == []  # local hit: no relay traffic


# --- _build_article_quote_content (rich card content) -------------------------


def test_article_quote_content_shows_title_author_summary():
    build = _extract_method(
        renderer_mod,
        "ContentRenderer",
        "_build_article_quote_content",
        extra_ns=FAKES,
    )
    ev = article_event(title="Winter-o upkeep", summary="debug stx backup finished")
    win = FakeWindow(db=FakeDb(profile={"display_name": "james"}))
    box = FBox()
    build(box, ev, win)
    labels = [c.label for c in box.children if isinstance(c, FLabel)]
    flat = []
    for c in box.children:
        if isinstance(c, FBox):
            flat.extend(x.label for x in c.children if isinstance(x, FLabel))
    texts = flat + labels
    assert "james" in texts  # author line
    assert "Winter-o upkeep" in texts  # title
    assert "debug stx backup finished" in texts  # summary preview


def test_article_quote_content_falls_back_to_markdown():
    build = _extract_method(
        renderer_mod,
        "ContentRenderer",
        "_build_article_quote_content",
        extra_ns=FAKES,
    )
    ev = article_event(summary=None)
    win = FakeWindow(db=FakeDb(profile=None))
    box = FBox()
    build(box, ev, win)
    texts = []
    for c in box.children:
        if isinstance(c, FLabel):
            texts.append(c.label)
        elif isinstance(c, FBox):
            texts.extend(x.label for x in c.children if isinstance(x, FLabel))
    assert any("long-form markdown body" in (t or "") for t in texts)
    assert AUTHOR[:8] in texts  # no profile -> hex prefix


# --- _append_article_card click -> reader --------------------------------------


def test_append_article_card_click_opens_reader():
    add = _extract_method(
        renderer_mod,
        "ContentRenderer",
        "_append_article_card",
        extra_ns=FAKES,
    )
    ev = article_event()
    win = FakeWindow()
    box = FBox()
    add(box, ev, win)
    btn = box.children[0]
    assert isinstance(btn, FButton)
    btn.handlers["clicked"](None)
    assert len(win.readers) == 1
    assert win.readers[0].d == "1798283274"
    assert win.readers[0].title == "Winter-o upkeep"


def test_append_article_card_unparseable_degrades():
    add = _extract_method(
        renderer_mod,
        "ContentRenderer",
        "_append_article_card",
        extra_ns=FAKES,
    )
    ev = article_event()
    ev["tags"] = [t for t in ev["tags"] if t[0] != "d"]  # not addressable
    win = FakeWindow()
    box = FBox()
    orig = ContentRenderer._build_quote_content
    generic = []
    ContentRenderer._build_quote_content = staticmethod(
        lambda c, e, w: generic.append(e)
    )
    try:
        add(box, ev, win)
    finally:
        ContentRenderer._build_quote_content = orig
    assert generic == [ev]
    assert win.readers == []


# --- _on_quote_clicked: naddr 30023 opens the reader ---------------------------


def test_on_quote_clicked_30023_opens_reader():
    ev = article_event()
    win = FakeWindow(db=FakeDb(event=ev))
    coord = f"30023:{AUTHOR}:1798283274"
    ContentRenderer._on_quote_clicked(win, ("a", coord), coord)
    assert len(win.readers) == 1
    assert win.threads == []


def test_on_quote_clicked_other_kind_still_thread():
    ev = article_event()
    ev["kind"] = 30024
    win = FakeWindow(db=FakeDb(event=ev))
    coord = f"30024:{AUTHOR}:1798283274"
    ContentRenderer._on_quote_clicked(win, ("a", coord), coord)
    assert win.readers == []
    assert win.threads == [(ev["id"], ev["pubkey"], ev["content"])]


# --- main.py fill loop (ast-extracted onto FakeWindow) --------------------------


class FillWindow:
    def __init__(self, post):
        self.event_widgets = {1: post}
        self.cards = []
        self.article_fills = []
        self.generic_fills = []

    def _reveal_articles_for_author(self, pk):
        pass


def _fill_handler():
    shim = SimpleNamespace(
        _append_article_card=staticmethod(
            lambda box, ev, win: win.cards.append((box, ev))
        ),
        _build_article_quote_content=staticmethod(
            lambda box, ev, win: win.article_fills.append((box, ev))
        ),
        _build_quote_content=staticmethod(
            lambda box, ev, win: win.generic_fills.append((box, ev))
        ),
    )
    return _extract_method(
        main_mod,
        "MainWindow",
        "on_quote_event_received",
        extra_ns={"ContentRenderer": shim},
    )


def test_fill_article_swap_drains_raw_text():
    handler = _fill_handler()
    ev = article_event()
    holder = FBox()
    holder.append(FLabel(label=SAMPLE))  # the raw text pending state
    pw = FakePost()
    pw.quote_widgets = [(("article", f"30023:{AUTHOR}:1798283274"), holder)]
    win = FillWindow(pw)
    handler(win, None, json.dumps(ev))
    assert win.cards == [(holder, ev)]
    assert holder.children == []  # raw text drained before the card


def test_fill_naddr_30023_gets_article_content():
    handler = _fill_handler()
    ev = article_event()
    qbox = FBox()
    qbox.append(FLabel(label="Loading Quoted Event..."))
    pw = FakePost()
    pw.quote_widgets = [(("a", f"30023:{AUTHOR}:1798283274"), qbox)]
    win = FillWindow(pw)
    handler(win, None, json.dumps(ev))
    assert win.article_fills == [(qbox, ev)]
    assert win.generic_fills == []


def test_fill_kind1_still_generic():
    handler = _fill_handler()
    ev = {"id": "a" * 64, "kind": 1, "pubkey": AUTHOR, "content": "hi", "tags": []}
    qbox = FBox()
    qbox.append(FLabel(label="Loading Quoted Event..."))
    pw = FakePost()
    pw.quote_widgets = [(("id", "a" * 64), qbox)]
    win = FillWindow(pw)
    handler(win, None, json.dumps(ev))
    assert win.generic_fills == [(qbox, ev)]
    assert win.article_fills == []


def test_fill_foreign_event_untouched():
    handler = _fill_handler()
    ev = article_event(d="9999999999")  # different d-tag than registered
    holder = FBox()
    holder.append(FLabel(label=SAMPLE))
    pw = FakePost()
    pw.quote_widgets = [(("article", f"30023:{AUTHOR}:1798283274"), holder)]
    win = FillWindow(pw)
    handler(win, None, json.dumps(ev))
    assert win.cards == []
    assert len(holder.children) == 1  # raw text stays


# --- source guards --------------------------------------------------------------


def test_render_hook_present():
    src = (SRC / "renderer.py").read_text()
    assert "parse_nlogpost" in src
    assert "_add_nlogpost_card" in src
