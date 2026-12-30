"""Tier-1 tests for the ArticleComposeWindow shell (spec lfcompose-v1 S3).

conftest mocks gi, so `class ArticleComposeWindow(Adw.Window)` evaluates to
a Mock and the class body never runs — the house ast-extract harness (same
pattern as test_longform_ui.py) compiles the pure logic out of the source
and binds it to fake rows. Real-widget behavior (dialog presentation,
chooser, focus) lives in tests/test_article_compose_gtk_real.py.
"""

import ast
import re
import time
from pathlib import Path
from types import SimpleNamespace

import gnostr.longform as longform
import gnostr.nostr_utils as nostr_utils

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ROOT / "src" / "gnostr" / "ui" / "article_compose.py"
ARTICLES = ROOT / "src" / "gnostr" / "ui" / "articles_page.py"
LONGFORM = ROOT / "src" / "gnostr" / "longform.py"


def _parse(path):
    return ast.parse(path.read_text(encoding="utf-8"))


def _extract(tree, name, cls=None):
    """One FunctionDef (module level, or inside class `cls`) with decorators
    dropped, compiled standalone."""
    scope = tree
    if cls is not None:
        scope = next(
            n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls
        )
    fn = next(
        n for n in scope.body if isinstance(n, ast.FunctionDef) and n.name == name
    )
    fn.decorator_list = []
    return fn


def _compile(fn, ns):
    ns = dict(ns)
    ns.setdefault("__package__", "gnostr.ui")
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "<extract>", "exec"), ns)
    return next(
        v
        for k, v in ns.items()
        if callable(v) and getattr(v, "__name__", "") == fn.name
    )


# --- pure module helpers -----------------------------------------------------

_SLUG_FN = _extract(_parse(LONGFORM), "slugify")


def _slugify(title):
    ns = {"re": re}
    exec(compile(ast.Module(body=[_SLUG_FN], type_ignores=[]), "<slug>", "exec"), ns)
    return ns["slugify"](title)


# --- S6 preview fakes ----------------------------------------------------------
# render_blocks (extracted from articles_page) only needs a handful of Gtk
# surface from tier-1: recording widgets so the block stream (prose label
# markup, code scroll) is assertable without a display.

import html as _html  # noqa: E402  (GLib.markup_escape_text stand-in)

import gnostr.markup as markup  # noqa: E402  (real markdown-lite converter)
from gnostr.util import bididir, blocks as blocks_util  # noqa: E402


class _RecWidget:
    """Child widget stand-in: knows its parent box so get_next_sibling
    (used by _render_preview's clear loop) walks the recording list."""

    _parent = None

    def set_hexpand(self, v):
        pass

    def get_next_sibling(self):
        p = self._parent
        if p is None or self not in p.children:
            return None
        i = p.children.index(self)
        return p.children[i + 1] if i + 1 < len(p.children) else None


class _RecLabel(_RecWidget):
    def __init__(self, label="", **kw):
        self.text = label
        self.markup = None
        self.classes = set()
        self.selectable = None
        self.direction = None

    def set_selectable(self, v):
        self.selectable = v

    def set_xalign(self, v):
        pass

    def set_yalign(self, v):
        pass

    def set_direction(self, d):
        self.direction = d

    def set_markup(self, m):
        self.markup = m

    def add_css_class(self, c):
        self.classes.add(c)


class _RecScroll(_RecWidget):
    def __init__(self, **kw):
        self.child = None

    def set_policy(self, *a):
        pass

    def set_max_content_height(self, h):
        self.max_h = h

    def set_hexpand(self, v):
        pass

    def set_child(self, c):
        self.child = c


class _RecBox(_RecWidget):
    def __init__(self, **kw):
        self.children = []
        self.direction = None

    def append(self, w):
        w._parent = self
        self.children.append(w)

    def remove(self, w):
        self.children.remove(w)

    def get_first_child(self):
        return self.children[0] if self.children else None

    def set_direction(self, d):
        self.direction = d

    def set_halign(self, a):
        pass

    def set_hexpand(self, v):
        pass


class FakeStack:
    """Gtk.Stack stand-in recording the visible page name."""

    def __init__(self):
        self.visible = "editor"

    def set_visible_child_name(self, name):
        self.visible = name

    def get_visible_child_name(self):
        return self.visible


FAKE_PREVIEW_GTK = SimpleNamespace(
    Label=_RecLabel,
    ScrolledWindow=_RecScroll,
    Box=_RecBox,
    PolicyType=SimpleNamespace(AUTOMATIC="auto", NEVER="never"),
    Orientation=SimpleNamespace(VERTICAL="vertical"),
    Align=SimpleNamespace(FILL="fill"),
    TextDirection=SimpleNamespace(LTR="ltr", RTL="rtl"),
)
FAKE_PREVIEW_GLIB = SimpleNamespace(markup_escape_text=lambda s: _html.escape(s or ""))
FAKE_PREVIEW_PANGO = SimpleNamespace(WrapMode=SimpleNamespace(WORD_CHAR="word-char"))


def _compose_ns():
    """Namespace the extracted methods share: real slugify/slug_valid/
    parse_tags logic + a fake Adw that captures guard dialogs. S6 adds the
    preview render path: the REAL render_blocks from articles_page against
    a recording fake Gtk (the block stream reaching the box is tier-1
    provable; pixel rendering is the real-GTK harness's job)."""
    tree = _parse(COMPOSE)
    ns = {
        "re": re,
        "SLUG_RE": re.compile(r"^[a-z0-9-]+$"),
        "MAX_TAGS": 8,
        "slugify": _slugify,
        "KIND_ARTICLE": longform.KIND_ARTICLE,
        "Adw": FAKE_ADW,
        "build_draft_wrap": longform.build_draft_wrap,
        "build_article_template": longform.build_article_template,
        "tags_overflow": None,
        "bididir": bididir,
        "_PREVIEW_WIDTH": 600,
        "Gtk": FAKE_PREVIEW_GTK,
        "GLib": FAKE_PREVIEW_GLIB,
        "Pango": FAKE_PREVIEW_PANGO,
        "blocks_util": blocks_util,
        "markup": markup,
    }
    ns["slug_valid"] = _compile(_extract(tree, "slug_valid"), ns)
    ns["parse_tags"] = _compile(_extract(tree, "parse_tags"), ns)
    ns["tags_overflow"] = _compile(_extract(tree, "tags_overflow"), ns)
    ns["render_blocks"] = _compile(_extract(_parse(ARTICLES), "render_blocks"), ns)
    return ns


# --- fakes --------------------------------------------------------------------


class FakeRow:
    def __init__(self, text=""):
        self._text = text
        self.classes = set()
        self.subtitle = None

    def get_text(self):
        return self._text

    def set_text(self, text):
        self._text = text

    def add_css_class(self, c):
        self.classes.add(c)

    def remove_css_class(self, c):
        self.classes.discard(c)

    def add_suffix(self, w):
        self.suffixes = getattr(self, "suffixes", [])
        self.suffixes.append(w)


class FakeLbl:
    """Dim caption hint label stand-in (tags-cap inline hint)."""

    def __init__(self):
        self.text = ""
        self.visible = True

    def set_text(self, t):
        self.text = t

    def set_visible(self, v):
        self.visible = v


class FakeCompose:
    def __init__(self, text=""):
        self._text = text

    def get_text(self):
        return self._text

    def set_text(self, text):
        self._text = text


class FakeBtn:
    def __init__(self):
        self.sensitive = True
        self.tooltip = None

    def set_sensitive(self, s):
        self.sensitive = s

    def set_tooltip_text(self, t):
        self.tooltip = t


class FakeDialog:
    """Captures what _on_close_request builds (Adw.AlertDialog stand-in)."""

    made = []

    def __init__(self, heading="", body=""):
        self.heading = heading
        self.body = body
        self.responses = []
        self.appearances = {}
        self.default = None
        self.close_resp = None
        self.handler = None
        self.closed_handler = None
        self.presented_to = None
        FakeDialog.made.append(self)

    def add_response(self, response_id, label):
        self.responses.append((response_id, label))

    def set_response_appearance(self, response_id, appearance):
        self.appearances[response_id] = appearance

    def set_default_response(self, response_id):
        self.default = response_id

    def set_close_response(self, response_id):
        self.close_resp = response_id

    def connect(self, signal, handler):
        assert signal in ("response", "closed")
        if signal == "closed":
            self.closed_handler = handler
        else:
            self.handler = handler

    def respond(self, response):
        """Mimics a real AdwDialog button press: the response is emitted,
        then the dialog closes (the §5.4 publish rides the closed signal)."""
        self.handler(self, response)
        if self.closed_handler is not None:
            self.closed_handler(self)

    def present(self, parent):
        self.presented_to = parent


class FakeToast:
    def __init__(self, title=""):
        self.title = title


FAKE_ADW = SimpleNamespace(
    AlertDialog=FakeDialog,
    ResponseAppearance=SimpleNamespace(
        DESTRUCTIVE="destructive", SUGGESTED="suggested"
    ),
    Toast=FakeToast,
)

NS = _compose_ns()
parse_tags = NS["parse_tags"]
tags_overflow = NS["tags_overflow"]
slug_valid = NS["slug_valid"]


_METHODS = (
    "_field_state",
    "is_dirty",
    "mark_saved",
    "_apply_prefill",
    "_on_close_request",
    "_on_guard_response",
    "_on_title_changed",
    "_on_slug_changed",
    "_update_slug_error",
    "_on_body_changed",
    "_sync_action_sensitivity",
    "_toast",
    "_effective_slug",
    "_on_save_clicked",
    "_on_publish_clicked",
    "_existing_article",
    "_confirm_replace",
    "_on_replace_closed",
    "_publish_slug",
    "_on_preview_toggled",
    "_render_preview",
    "_update_tags_hint",
    "_on_cover_upload_done",
)


def make_window(initial=None, client=None, main_window=None):
    """Fake self carrying every attribute the extracted methods touch (a
    missing attr inside a worker would be a swallowed AttributeError — bind
    them all up front)."""
    tree = _parse(COMPOSE)
    s = SimpleNamespace(
        title_row=FakeRow(),
        slug_row=FakeRow(),
        tags_row=FakeRow(),
        cover_row=FakeRow(),
        compose=FakeCompose(),
        save_btn=FakeBtn(),
        publish_btn=FakeBtn(),
        cover_attach_btn=FakeBtn(),
        _tags_hint=FakeLbl(),
        _stack=FakeStack(),
        _preview_box=_RecBox(),
        _sign_fn=None,
        _cover_uploading=False,
        edited_wrap_id="",
        destroyed=False,
        closed=False,
        _initial_state=(),
        _slug_user_edited=False,
        _syncing_slug=False,
        client=client,
        on_saved=None,
        on_published=None,
        toasts=[],
        main_toasts=[],
    )
    s.destroy = lambda: setattr(s, "destroyed", True)
    s.close = lambda: setattr(s, "closed", True)
    s._toast_overlay = SimpleNamespace(add_toast=lambda t: s.toasts.append(t.title))
    # The publish-success toast rides the main window's overlay (the modal
    # is gone by then); default to a recorder so tests can assert on it.
    s.main_window = (
        main_window
        if main_window is not None
        else SimpleNamespace(add_toast=lambda t: s.main_toasts.append(t.title))
    )
    for name in _METHODS:
        fn = _compile(_extract(tree, name, cls="ArticleComposeWindow"), NS)
        setattr(s, name, fn.__get__(s))
    s._initial_state = s._field_state() if initial is None else initial
    return s


# --- S4 fakes: the client boundary (the UI hands UNSIGNED events) ---------

TEST_PRIV = "11" * 32
TEST_PUB = "4f355bdcb7cc0af728ef3cceb9615d90684bb5b2ca5f859ab0f0b704075871aa"


class FakeClient:
    """Stand-in for the client's sign+publish boundary (V7: the UI never
    signs). sign=True runs the REAL nostr_utils.sign_event so downstream
    parsers see a real signed event; otherwise the accepted id is a
    deterministic stand-in."""

    def __init__(
        self,
        privkey=TEST_PRIV,
        pubkey=TEST_PUB,
        save_ok=True,
        publish_ok=True,
        sign=False,
        db=None,
    ):
        self.my_privkey = privkey
        self.my_pubkey = pubkey
        self.save_ok = save_ok
        self.publish_ok = publish_ok
        self.sign = sign
        self.db = db  # §5.4 collision check reads client.db (None = no check)
        self.saved = []  # (event, old_wrap_id)
        self.published = []  # (event, wrap_id)

    def save_draft(self, event, old_wrap_id=""):
        self.saved.append((event, old_wrap_id))
        if self.save_ok:
            if self.sign:
                nostr_utils.sign_event(event, self.my_privkey)
            else:
                event["id"] = f"{len(self.saved):064x}"
        return self.save_ok

    def publish_draft_article(self, event, wrap_id=""):
        self.published.append((event, wrap_id))
        if self.publish_ok and self.sign:
            nostr_utils.sign_event(event, self.my_privkey)
        return self.publish_ok


class FakeDb:
    """§5.4: get_event_by_a stands for the point query — returns `article`
    (None = no collision), or raises when `raises` (a broken check must
    never block publishing)."""

    def __init__(self, article=None, raises=False):
        self.article = article
        self.raises = raises
        self.calls = []

    def get_event_by_a(self, kind, pubkey, d_tag):
        self.calls.append((kind, pubkey, d_tag))
        if self.raises:
            raise RuntimeError("db on fire")
        return self.article


# Real DraftsPage row builder (ast-extracted, same harness pattern) so the
# integration test asserts the real save -> row data path end to end.
_AGO_NS = {"time": time}
exec(
    compile(
        ast.Module(body=[_extract(_parse(ARTICLES), "_ago")], type_ignores=[]),
        "<ago>",
        "exec",
    ),
    _AGO_NS,
)
_DRAFT_ROWS = _compile(
    _extract(_parse(ARTICLES), "_draft_rows", cls="DraftsPage"),
    {"_ago": _AGO_NS["_ago"]},
)


# --- tag parsing (spec §5.1) ----------------------------------------------------


def test_parse_tags_strips_hashes_lowercases_dedupes():
    assert parse_tags("Nostr, #Linux,, nostr ,AI") == ["nostr", "linux", "ai"]


def test_parse_tags_empty():
    assert parse_tags("") == []
    assert parse_tags(None) == []
    assert parse_tags(" , ,, ") == []


def test_parse_tags_caps_at_eight():
    text = ", ".join(f"tag{i}" for i in range(12))
    out = parse_tags(text)
    assert len(out) == 8
    assert out[0] == "tag0" and out[-1] == "tag7"


# --- slug validation (spec §5.1) --------------------------------------------------


def test_slug_valid():
    assert slug_valid("hello-gnostr")
    assert slug_valid("a1-b2")
    assert not slug_valid("")
    assert not slug_valid(None)
    assert not slug_valid("Hello")  # uppercase
    assert not slug_valid("bad slug")  # space
    assert not slug_valid("ünïcode")


# --- dirty-state tracking (spec §5.3) ---------------------------------------------


def test_fresh_window_is_clean():
    w = make_window()
    assert w.is_dirty() is False


def test_title_edit_makes_dirty_and_revert_clears():
    w = make_window()
    w.title_row.set_text("Hello")
    assert w.is_dirty() is True
    w.title_row.set_text("")
    assert w.is_dirty() is False


def test_body_edit_makes_dirty():
    w = make_window()
    w.compose.set_text("# Draft body")
    assert w.is_dirty() is True


def test_prefill_snapshot_is_clean():
    # A prefill snapshot (S5 Edit path): state equal to the snapshot is
    # clean even when fields are non-empty.
    w = make_window()
    w.title_row.set_text("T")
    w._initial_state = w._field_state()
    assert w.is_dirty() is False


def test_mark_saved_resets_dirty_and_chains_wrap_id():
    w = make_window()
    w.compose.set_text("body")
    assert w.is_dirty()
    w.mark_saved("a" * 64)
    assert w.is_dirty() is False
    assert w.edited_wrap_id == "a" * 64
    # mark_saved without an id keeps the previous chain id
    w.title_row.set_text("more")
    w.mark_saved()
    assert w.edited_wrap_id == "a" * 64
    assert w.is_dirty() is False


# --- close guard (spec §5.3) --------------------------------------------------------


def test_clean_close_passes_through():
    FakeDialog.made.clear()
    w = make_window()
    assert w._on_close_request() is False
    assert FakeDialog.made == []


def test_dirty_close_blocks_and_shows_guard():
    FakeDialog.made.clear()
    w = make_window()
    w.title_row.set_text("dirty")
    assert w._on_close_request() is True
    dlg = FakeDialog.made[-1]
    assert dlg.heading == "Discard changes?"
    assert ("discard", "Discard") in dlg.responses
    assert ("keep", "Keep editing") in dlg.responses
    assert dlg.default == "discard"
    assert dlg.close_resp == "keep"  # Esc must NOT discard content
    assert dlg.appearances.get("discard") == "destructive"
    assert dlg.presented_to is w


def test_guard_keep_keeps_window_alive():
    FakeDialog.made.clear()
    w = make_window()
    w.compose.set_text("work in progress")
    w._on_close_request()
    FakeDialog.made[-1].handler(None, "keep")
    assert w.destroyed is False


def test_guard_discard_destroys_window():
    FakeDialog.made.clear()
    w = make_window()
    w.compose.set_text("work in progress")
    w._on_close_request()
    FakeDialog.made[-1].handler(None, "discard")
    assert w.destroyed is True


def test_guard_after_mark_saved_passes_through():
    FakeDialog.made.clear()
    w = make_window()
    w.compose.set_text("saved content")
    w.mark_saved()
    assert w._on_close_request() is False
    assert FakeDialog.made == []


# --- slug auto-fill + decoupling (spec §5.1) -----------------------------------------


def test_title_autofills_slug_until_user_edits():
    w = make_window()
    w.title_row.set_text("Hello, World! Part 2")
    w._on_title_changed()
    assert w.slug_row.get_text() == "hello-world-part-2"
    # user edits the slug -> decoupled
    w.slug_row.set_text("my-own-slug")
    w._on_slug_changed()
    assert w._slug_user_edited is True
    w.title_row.set_text("Totally Different")
    w._on_title_changed()
    assert w.slug_row.get_text() == "my-own-slug"


def test_empty_title_clears_autoslug():
    w = make_window()
    w.title_row.set_text("Something")
    w._on_title_changed()
    assert w.slug_row.get_text() == "something"
    w.title_row.set_text("   ")
    w._on_title_changed()
    assert w.slug_row.get_text() == ""


def test_slug_error_class_tracks_validation():
    w = make_window()
    w.slug_row.set_text("Bad Slug!")
    w._on_slug_changed()
    assert "error" in w.slug_row.classes
    w.slug_row.set_text("good-slug")
    w._on_slug_changed()
    assert "error" not in w.slug_row.classes


def test_title_without_slug_flags_error():
    w = make_window()
    w.title_row.set_text("Title only")
    w._update_slug_error()
    assert "error" in w.slug_row.classes


# --- empty-body action gating (spec §6) ------------------------------------------------


def test_empty_body_disables_save_and_publish():
    w = make_window()
    w._sync_action_sensitivity()
    assert w.save_btn.sensitive is False
    assert w.publish_btn.sensitive is False
    w.compose.set_text("real content")
    w._on_body_changed()
    assert w.save_btn.sensitive is True
    assert w.publish_btn.sensitive is True
    w.compose.set_text("   ")
    w._on_body_changed()
    assert w.save_btn.sensitive is False


# --- S4 wiring: Save Draft (spec §5.5) --------------------------------------------


def _filled(client=None, **fields):
    w = make_window(client=client if client is not None else FakeClient())
    for name, text in fields.items():
        getattr(w, name).set_text(text)
    return w


def _seed(
    client,
    title="Hello gnostr",
    slug="hello-gnostr",
    body="# Hello\n\nFirst **long-form** draft.",
    tags="nostr, linux",
    cover="",
):
    """Window with representative content filled in."""
    return _filled(
        client=client,
        title_row=title,
        slug_row=slug,
        compose=body,
        tags_row=tags,
        cover_row=cover,
    )


def test_save_builds_unsigned_wrap_and_hands_it_to_client():
    c = FakeClient()
    w = _seed(c)
    w._on_save_clicked(None)
    assert len(c.saved) == 1
    wrap, old = c.saved[0]
    assert wrap["kind"] == 31234
    assert wrap["pubkey"] == TEST_PUB
    assert ["d", "hello-gnostr"] in wrap["tags"]
    assert ["p", TEST_PUB] in wrap["tags"]
    assert ["k", "30023"] in wrap["tags"]
    assert old == ""  # first save: no supersede chain yet (§2.3)
    # NIP-44 ciphertext — the raw body is never sent in the clear
    assert wrap["content"] != "# Hello\n\nFirst **long-form** draft."
    assert "sig" not in wrap  # V7: the UI handed an UNSIGNED event


def test_save_ok_toasts_stays_open_and_chains_wrap_id():
    c = FakeClient()
    w = _seed(c)
    w._on_save_clicked(None)
    assert w.toasts == ["Draft saved"]
    assert w.closed is False
    assert w.edited_wrap_id == w.client.saved[0][0]["id"]  # chain fires (§5.5)
    assert w.is_dirty() is False  # accepted content is no longer "unsaved"


def test_second_save_supersedes_the_previous_wrap():
    c = FakeClient()
    w = _seed(c)
    w._on_save_clicked(None)
    first_id = w.edited_wrap_id
    w.compose.set_text("edited body")
    w._on_save_clicked(None)
    assert c.saved[1][1] == first_id  # save_draft(old_wrap_id=...) chains
    assert w.edited_wrap_id == c.saved[1][0]["id"]
    assert w.edited_wrap_id != first_id


def test_save_failure_keeps_window_open_content_and_chain():
    c = FakeClient(save_ok=False)
    w = _seed(c)
    w._on_save_clicked(None)
    assert w.toasts == ["Could not save draft"]
    assert w.closed is False
    assert w.compose.get_text() == "# Hello\n\nFirst **long-form** draft."
    assert w.is_dirty() is True  # §2.5: content is never lost
    assert w.edited_wrap_id == ""


def test_save_without_local_key_toasts_and_saves_nothing():
    c = FakeClient(privkey="")  # Bunker session: no local key (§2.2)
    w = _seed(c)
    w._on_save_clicked(None)
    assert c.saved == []
    assert w.toasts == ["Cannot save draft — needs a local key"]
    assert w.closed is False


def test_save_invalid_slug_toasts_without_calling_client():
    c = FakeClient()
    w = _seed(c, slug="Bad Slug!")
    w._on_save_clicked(None)
    assert c.saved == []
    assert w.toasts == ["Slug must be lowercase letters, numbers, or hyphens"]
    assert w.closed is False


def test_save_empty_title_falls_back_to_untitled_slug():
    c = FakeClient()
    w = _filled(client=c)
    w.compose.set_text("body")
    w._on_save_clicked(None)
    wrap, _ = c.saved[0]
    assert ["d", "untitled"] in wrap["tags"]  # §6: slug falls back to untitled


def test_save_without_client_toasts():
    w = make_window(client=None)
    w.compose.set_text("body")
    w._on_save_clicked(None)
    assert w.toasts == ["Cannot save draft — not signed in"]


def test_empty_body_handler_noop_belt_and_braces():
    # §6 disables the buttons; the handler is the belt.
    c = FakeClient()
    w = _filled(client=c, title_row="T", slug_row="t")
    w._on_save_clicked(None)
    w._on_publish_clicked(None)
    assert c.saved == [] and c.published == []
    assert w.toasts == []


def test_save_fires_on_saved_refresh_hook():
    c = FakeClient()
    w = _seed(c)
    hits = []
    w.on_saved = lambda: hits.append(1)
    w._on_save_clicked(None)
    assert hits == [1]  # DraftsPage passes _fetch: row appears (§5.5)
    w2 = _seed(FakeClient(save_ok=False))
    hits2 = []
    w2.on_saved = lambda: hits2.append(1)
    w2._on_save_clicked(None)
    assert hits2 == []  # failure does not refresh


# --- S4 wiring: Publish now (spec §5.5) -----------------------------------------


def test_publish_builds_template_closes_toasts_and_refreshes():
    c = FakeClient()
    w = _seed(c)
    hits = []
    w.on_published = lambda: hits.append(1)
    w._on_publish_clicked(None)
    assert len(c.published) == 1
    template, wrap_id = c.published[0]
    assert template["kind"] == 30023
    assert template["pubkey"] == TEST_PUB
    assert ["d", "hello-gnostr"] in template["tags"]
    assert ["title", "Hello gnostr"] in template["tags"]
    assert ["t", "nostr"] in template["tags"]
    assert any(t[0] == "published_at" for t in template["tags"])
    assert template["content"] == "# Hello\n\nFirst **long-form** draft."
    assert "sig" not in template  # V7: template handed UNSIGNED
    assert wrap_id == ""  # never saved: no wrap to supersede
    assert w.closed is True
    assert w.main_toasts == ["Published"]  # main-window overlay (§5.5)
    assert hits == [1]  # Drafts refresh fires (wrap is kind-5'd client-side)


def test_publish_supersedes_the_saved_wrap():
    c = FakeClient()
    w = _seed(c)
    w._on_save_clicked(None)
    saved_id = w.edited_wrap_id
    w._on_publish_clicked(None)
    assert c.published[0][1] == saved_id  # wrap_id=edited_wrap_id (§5.5)


def test_publish_carries_cover_image_tag():
    c = FakeClient()
    w = _seed(c, cover="https://cdn.example/cover.jpg")
    w._on_publish_clicked(None)
    assert ["image", "https://cdn.example/cover.jpg"] in c.published[0][0]["tags"]


def test_publish_failure_keeps_window_open_and_content():
    c = FakeClient(publish_ok=False)
    w = _seed(c)
    hits = []
    w.on_published = lambda: hits.append(1)
    w._on_publish_clicked(None)
    assert w.toasts == ["Could not publish"]
    assert w.closed is False
    assert w.is_dirty() is True
    assert w.main_toasts == []
    assert hits == []


def test_publish_invalid_slug_toasts_without_calling_client():
    c = FakeClient()
    w = _seed(c, slug="Bad Slug!")
    w._on_publish_clicked(None)
    assert c.published == []
    assert w.toasts == ["Slug must be lowercase letters, numbers, or hyphens"]
    assert w.closed is False


def test_publish_without_client_toasts():
    w = make_window(client=None)
    w.compose.set_text("body")
    w._on_publish_clicked(None)
    assert w.toasts == ["Cannot publish — not signed in"]
    assert w.closed is False


# --- S4 integration: Save -> a real row in the Drafts list (done-when) ----------


def test_integration_save_lands_a_drafts_row():
    """Click Save -> real NIP-44 wrap -> real client sign -> real
    parse_draft_event -> the real DraftsPage row builder emits a titled
    row. (The real-widget version runs in test_article_compose_gtk_real.)"""
    c = FakeClient(sign=True)
    w = _filled(
        client=c,
        title_row="Integration Draft",
        slug_row="integration-draft",
        compose="one two three four five",
    )
    w._on_save_clicked(None)
    assert w.toasts == ["Draft saved"]
    signed_wrap = c.saved[0][0]
    assert "sig" in signed_wrap and len(signed_wrap["id"]) == 64
    entry = longform.parse_draft_event(
        signed_wrap, privkey_hex=TEST_PRIV, self_pubkey_hex=TEST_PUB
    )
    assert entry is not None
    assert entry.title == "Integration Draft"
    assert entry.d == "integration-draft"
    assert entry.word_count == 5
    rows = _DRAFT_ROWS([entry])
    assert rows and rows[0][0] == "Integration Draft"
    assert "5 words" in rows[0][1]


# --- V7 ast guard (spec §7): the UI never signs ------------------------------------------


def test_v7_article_compose_never_signs():
    src = COMPOSE.read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "signer" not in alias.name and "key_manager" not in alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert "signer" not in mod and "key_manager" not in mod
            assert not any(a.name in ("signer", "key_manager") for a in node.names)
        elif isinstance(node, ast.Call):
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            assert name != "sign_event"


# --- DraftsPage entry point (spec §5.2) ---------------------------------------------------


def test_draftspage_new_draft_button_wired_and_gated():
    src = ARTICLES.read_text(encoding="utf-8")
    assert 'Gtk.Button(label="New Draft")' in src
    assert 'btn_new.connect("clicked", self._on_new_draft)' in src
    # §2.2 local-key gate via the client predicate (the UI never names key
    # material — test_no_composer_anywhere keeps "privkey" out of this file)
    assert "has_local_key()" in src
    assert "btn_new.set_visible(" in src


def test_draftspage_on_new_draft_opens_window():
    tree = _parse(ARTICLES)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "DraftsPage"
    )
    fn = next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "_on_new_draft"
    )
    body_src = ast.unparse(fn)
    assert "ArticleComposeWindow" in body_src
    assert ".present()" in body_src
    # lazy import keeps the module import surface unchanged (harness rule)
    assert "from .article_compose import" in body_src
    # S4 (§5.5): the window re-fetches the list on accepted save/publish
    assert "on_saved=self._fetch" in body_src
    assert "on_published=self._fetch" in body_src


def test_article_compose_is_installed_by_meson():
    mb = (ROOT / "src" / "gnostr" / "ui" / "meson.build").read_text()
    assert "'article_compose.py'," in mb


# --- S5: Edit prefill + d-tag continuity + supersede chaining -----------------


def test_init_routes_prefill_through_apply_prefill():
    src = COMPOSE.read_text(encoding="utf-8")
    assert "self._apply_prefill(title, slug, body, tags, cover)" in src
    # signals must connect AFTER prefill so prefill never reads as an edit
    assert src.index("self._apply_prefill(") < src.index(
        'self.title_row.connect("changed"'
    )


def test_prefill_fills_fields_and_pins_slug():
    """§5.2 prefill lands in every field; §2.3 d continuity: a prefilled
    slug is the draft's identity — title edits must not silently re-key it
    (manual Slug edits still take effect)."""
    w = make_window()
    w._apply_prefill("Chain Draft", "chain-draft", "body words", ["nostr", "linux"], "")
    assert w.title_row.get_text() == "Chain Draft"
    assert w.slug_row.get_text() == "chain-draft"
    assert w.compose.get_text() == "body words"
    assert w.tags_row.get_text() == "nostr, linux"
    assert w._slug_user_edited is True
    w.title_row.set_text("Renamed Title")
    w._on_title_changed()
    assert w.slug_row.get_text() == "chain-draft"


def test_prefill_without_slug_keeps_title_autoslug():
    """A draft with no d (foreign wrap) keeps the S3 auto-slug behavior."""
    w = make_window()
    w._apply_prefill("Draft", "", "body words", [], "")
    assert w._slug_user_edited is False
    w.title_row.set_text("Fresh Title")
    w._on_title_changed()
    assert w.slug_row.get_text() == "fresh-title"


def test_draft_t_tags_extracts_t_values_only():
    entry = longform.DraftEntry(
        wrap_id="a" * 64,
        nevent_id=None,
        target_kind=30023,
        d="x",
        created_at=1,
        title="X",
        content="body words",
        extra_tags=[["t", "nostr"], ["t", "linux"], ["image", "u"], ["t"]],
    )
    assert longform.draft_t_tags(entry) == ["nostr", "linux"]
    bare = longform.DraftEntry(
        wrap_id="b" * 64,
        nevent_id=None,
        target_kind=30023,
        d="y",
        created_at=1,
        title="",
        content="c",
    )
    assert longform.draft_t_tags(bare) == []


class FakeRelayClient(FakeClient):
    """FakeClient + a minimal relay model for the S5 done-when E2E:
    addressable kinds replace by (kind, d) (NIP-33) and kind-5 deletes its
    target (NIP-01) — the two real mechanisms that make 'exactly one Drafts
    row per d' true on relays. fetch_drafts delivers parsed DraftEntry rows
    exactly like the real client's settle path does."""

    def __init__(self):
        super().__init__(sign=True)
        self.relay = {}  # (kind, d) -> signed event
        self.dead = set()  # ids kind-5'd (supersede or publish cleanup)

    def save_draft(self, event, old_wrap_id=""):
        ok = super().save_draft(event, old_wrap_id)
        if ok:
            d = next((t[1] for t in event["tags"] if t[0] == "d"), "")
            self.relay[(event["kind"], d)] = event
            if old_wrap_id:
                self.dead.add(old_wrap_id)
        return ok

    def publish_draft_article(self, event, wrap_id=""):
        ok = super().publish_draft_article(event, wrap_id)
        if ok and wrap_id:
            self.dead.add(wrap_id)
        return ok

    def fetch_drafts(self, callback):
        rows = []
        for ev in self.relay.values():
            if ev.get("id") in self.dead:
                continue
            row = longform.parse_draft_event(
                ev, privkey_hex=TEST_PRIV, self_pubkey_hex=TEST_PUB
            )
            if row is not None:
                rows.append(row)
        callback(rows, {})


def _draft_entries(client):
    out = []
    client.fetch_drafts(lambda rows, meta: out.extend(rows))
    return out


def test_e2e_edit_save_publish_one_row_per_d():
    """S5 done-when: edit -> save -> exactly one Drafts row per d -> publish
    -> wrap gone. Real wrap builders + real NIP-44 + real parse_draft_event
    + the real DraftsPage row builder over the relay model."""
    c = FakeRelayClient()
    # 1. first save (S4 path): wrap A, d = chain-draft
    w = _filled(
        client=c,
        title_row="Chain Draft",
        slug_row="chain-draft",
        compose="first body words",
        tags_row="nostr, linux",
    )
    w._on_save_clicked(None)
    entries = _draft_entries(c)
    assert len(entries) == 1
    entry_a = entries[0]
    assert entry_a.d == "chain-draft"

    # 2. Edit: prefill exactly as DraftsPage._on_edit maps the entry
    #    (source test test_draftspage_on_edit_prefills_window pins the map)
    w2 = make_window(client=c)
    w2._apply_prefill(
        entry_a.title,
        entry_a.d,
        entry_a.content,
        longform.draft_t_tags(entry_a),
        "",
    )
    w2._initial_state = w2._field_state()  # the real window's contract
    w2.edited_wrap_id = entry_a.wrap_id
    assert w2.is_dirty() is False
    assert w2.tags_row.get_text() == "nostr, linux"

    # 3. re-save: same d, chains the old wrap for supersede (§2.3)
    w2.compose.set_text("edited body words now")
    w2._on_save_clicked(None)
    assert c.saved[1][1] == entry_a.wrap_id
    entries = _draft_entries(c)
    rows = _DRAFT_ROWS(entries)
    assert len(rows) == 1  # exactly one row per d
    assert rows[0][0] == "Chain Draft"
    entry_b = entries[0]
    assert entry_b.d == "chain-draft"  # d continuity
    assert entry_b.content == "edited body words now"

    # 4. publish the surviving draft: wrap gone from Drafts
    tmpl = longform.build_article_from_draft(entry_b, TEST_PUB)
    assert tmpl is not None and tmpl["kind"] == 30023
    assert c.publish_draft_article(tmpl, entry_b.wrap_id)
    assert _draft_entries(c) == []


def test_e2e_legacy_30024_edit_upgrades_to_wrap():
    """§6: legacy 30024 draft — Edit works (parse handles it); re-save
    writes a 31234 wrap and kind-5's the old plaintext draft; publish emits
    30023 (silent upgrade)."""
    c = FakeRelayClient()
    legacy = {
        "kind": 30024,
        "created_at": 1766000000,
        "pubkey": TEST_PUB,
        "tags": [["d", "old-post"], ["title", "Old Post"], ["t", "linux"]],
        "content": "plaintext legacy body words",
        "id": "e" * 64,
    }
    entry_l = longform.parse_draft_event(
        legacy, privkey_hex=TEST_PRIV, self_pubkey_hex=TEST_PUB
    )
    assert entry_l is not None and entry_l.legacy
    # Edit prefill (the _on_edit mapping)
    w = make_window(client=c)
    w._apply_prefill(
        entry_l.title,
        entry_l.d,
        entry_l.content,
        longform.draft_t_tags(entry_l),
        "",
    )
    w._initial_state = w._field_state()
    w.edited_wrap_id = entry_l.wrap_id
    assert w.tags_row.get_text() == "linux"
    # re-save -> real 31234 wrap, same d, chains the legacy event id
    # (FakeRelayClient already stored it + kind-5'd the legacy event)
    w._on_save_clicked(None)
    wrap, old_id = c.saved[0]
    assert wrap["kind"] == 31234 and old_id == entry_l.wrap_id
    entries = _draft_entries(c)
    assert len(entries) == 1 and entries[0].d == "old-post"
    # publish emits 30023 (silent upgrade), wrap cleaned up
    tmpl = longform.build_article_from_draft(entries[0], TEST_PUB)
    assert tmpl["kind"] == 30023
    assert c.publish_draft_article(tmpl, entries[0].wrap_id)
    assert _draft_entries(c) == []


# --- S6: tags-cap inline hint (spec §5.1) --------------------------------------


def test_tags_overflow_table():
    # (field text, unique tags kept, dropped) — the inline-hint source table
    cases = [
        ("", 0),
        ("one,two", 0),
        (", ".join(f"t{i}" for i in range(8)), 0),
        (", ".join(f"t{i}" for i in range(12)), 4),
        ("a,b,c,d,e,f,g,h,a,b", 0),  # dupes never count as dropped
        ("#A, #b, C, d, e, f, g, h, i", 1),  # shared normalization
        (" a , A ,a, ", 0),  # case/space folds to one tag
    ]
    for text, want_dropped in cases:
        assert tags_overflow(text) == want_dropped, text


def test_tags_hint_shows_only_on_truncation():
    s = make_window()
    s.tags_row.set_text(", ".join(f"t{i}" for i in range(10)))
    s._update_tags_hint()
    assert s._tags_hint.visible is True
    assert s._tags_hint.text == "2 dropped (8 max)"
    s.tags_row.set_text("one, two")
    s._update_tags_hint()
    assert s._tags_hint.visible is False


# --- S6: Preview toggle (spec §5.1; §6 save-from-preview pin) -------------------

# V2 body sample (spec §7) extended with a fenced block so the CODE branch
# is exercised too: heading + bold + code.
V2_BODY = "# Hello\n\nFirst **long-form** draft.\n\n```py\nprint('hi')\n```\n"


def _toggle(s, on):
    s._on_preview_toggled(SimpleNamespace(get_active=lambda: on))


def test_preview_renders_heading_bold_code_from_buffer():
    s = _seed(FakeClient(), body=V2_BODY)
    _toggle(s, True)
    assert s._stack.visible == "preview"
    labels = [w for w in s._preview_box.children if isinstance(w, _RecLabel)]
    markups = " ".join(lbl.markup or "" for lbl in labels)
    # markdown-as-plaintext policy: the heading TEXT reaches the render
    # (reader shows the source markers; preview == reader, structurally)
    assert "# Hello" in markups
    assert "<b>long-form</b>" in markups  # bold -> Pango via emphasis_to_pango
    scrolls = [w for w in s._preview_box.children if isinstance(w, _RecScroll)]
    assert scrolls and scrolls[0].child.text == "print('hi')"
    assert "monospace" in scrolls[0].child.classes


def test_preview_toggles_back_to_editor():
    s = _seed(FakeClient(), body=V2_BODY)
    _toggle(s, True)
    _toggle(s, False)
    assert s._stack.visible == "editor"


def test_preview_rerenders_from_current_buffer_each_activation():
    s = _seed(FakeClient(), body=V2_BODY)
    _toggle(s, True)
    s.compose.set_text("Later **edits** only.")
    _toggle(s, False)
    _toggle(s, True)
    markups = " ".join(
        w.markup or "" for w in s._preview_box.children if isinstance(w, _RecLabel)
    )
    assert "<b>edits</b>" in markups
    assert "long-form" not in markups  # box was cleared and re-painted


def test_save_while_preview_visible_reads_buffer():
    # §6 row: "save reads RichComposeBox buffer regardless of visible stack
    # page" — structurally true (Save reads the buffer, not the stack),
    # pinned here so a future refactor cannot quietly break it.
    c = FakeClient(sign=True)
    s = _seed(c, tags="nostr", body=V2_BODY)
    _toggle(s, True)
    assert s._stack.visible == "preview"
    s._on_save_clicked(None)
    assert len(c.saved) == 1
    # the 31234 wrap carries the buffer NIP-44-encrypted to self — decrypt
    # back to prove the PREVIEWED body is what was saved.
    entry = longform.parse_draft_event(
        c.saved[0][0], privkey_hex=TEST_PRIV, self_pubkey_hex=TEST_PUB
    )
    assert entry.content == V2_BODY


# --- S6: cover upload result handling (spec §5.1 https rule) --------------------


def test_cover_upload_done_fills_row_and_reenables():
    s = make_window()
    s.cover_attach_btn.sensitive = False
    assert s._on_cover_upload_done("https://cdn.example/x.png", "") is False
    assert s.cover_row.get_text() == "https://cdn.example/x.png"
    assert s.cover_attach_btn.sensitive is True
    assert s.toasts == []


def test_cover_upload_error_toasts_and_keeps_row():
    s = make_window()
    s._on_cover_upload_done("", "network down")
    assert s.toasts == ["Cover upload failed: network down"]
    assert s.cover_row.get_text() == ""
    assert s.cover_attach_btn.sensitive is True


def test_cover_upload_non_https_rejected():
    # parse_article_event drops non-https images -> refuse to fill the row
    s = make_window()
    s._on_cover_upload_done("http://cdn.example/x.png", "")
    assert s.cover_row.get_text() == ""
    assert s.toasts == ["Upload server returned a non-https URL"]


def test_publish_rejects_non_https_cover():
    c = FakeClient()
    s = _seed(c, title="T", slug="t", body="b", cover="http://insecure/x.png")
    s._on_publish_clicked(None)
    assert c.published == []
    assert s.toasts == ["Cover image must be an https:// URL"]
    assert s.destroyed is False


def test_publish_accepts_https_cover():
    c = FakeClient()
    s = _seed(c, title="T", slug="t", body="b", cover="https://cdn.example/x.png")
    s._on_publish_clicked(None)
    assert len(c.published) == 1


# --- S7: §5.4 d-collision confirm ------------------------------------------


def test_publish_collision_confirms_before_publishing():
    FakeDialog.made.clear()
    c = FakeClient(db=FakeDb(article={"id": "e" * 64, "kind": 30023}))
    w = _seed(c)
    w._on_publish_clicked(None)
    assert c.published == []  # gated until the confirm
    assert len(FakeDialog.made) == 1
    dlg = FakeDialog.made[-1]
    assert dlg.body == "This replaces your existing article — continue?"
    assert ("replace", "Replace") in dlg.responses
    assert ("cancel", "Cancel") in dlg.responses
    assert dlg.default == "cancel" and dlg.close_resp == "cancel"
    assert dlg.appearances.get("replace") == "suggested"
    assert dlg.presented_to is w
    # the point query addressed the right NIP-33 triple
    assert c.db.calls == [(30023, TEST_PUB, "hello-gnostr")]
    dlg.respond("replace")
    assert len(c.published) == 1
    assert ["d", "hello-gnostr"] in c.published[0][0]["tags"]
    assert w.closed is True
    assert w.main_toasts == ["Published"]


def test_publish_collision_cancel_keeps_window_and_draft():
    FakeDialog.made.clear()
    c = FakeClient(db=FakeDb(article={"id": "e" * 64}))
    w = _seed(c)
    w._on_publish_clicked(None)
    FakeDialog.made[-1].respond("cancel")
    assert c.published == []
    assert w.closed is False
    assert w.compose.get_text() == "# Hello\n\nFirst **long-form** draft."


def test_publish_no_collision_publishes_directly():
    FakeDialog.made.clear()
    c = FakeClient(db=FakeDb(article=None))
    w = _seed(c)
    w._on_publish_clicked(None)
    assert FakeDialog.made == []
    assert len(c.published) == 1


def test_publish_collision_check_failure_does_not_block():
    # A broken check must never block the publish path (§5.4 belt).
    FakeDialog.made.clear()
    c = FakeClient(db=FakeDb(raises=True))
    w = _seed(c)
    w._on_publish_clicked(None)
    assert FakeDialog.made == []
    assert len(c.published) == 1


def test_save_never_confirms_collision():
    # §5.4: same-d draft replacement is the feature — Save is exempt.
    FakeDialog.made.clear()
    c = FakeClient(db=FakeDb(article={"id": "e" * 64}))
    w = _seed(c)
    w._on_save_clicked(None)
    assert FakeDialog.made == []
    assert len(c.saved) == 1
