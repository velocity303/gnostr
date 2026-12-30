"""Tier-1 tests for the ArticleComposeWindow shell (spec lfcompose-v1 S3).

conftest mocks gi, so `class ArticleComposeWindow(Adw.Window)` evaluates to
a Mock and the class body never runs — the house ast-extract harness (same
pattern as test_longform_ui.py) compiles the pure logic out of the source
and binds it to fake rows. Real-widget behavior (dialog presentation,
chooser, focus) lives in tests/test_article_compose_gtk_real.py.
"""

import ast
import re
from pathlib import Path
from types import SimpleNamespace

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


def _compose_ns():
    """Namespace the extracted methods share: real slugify/slug_valid/
    parse_tags logic + a fake Adw that captures guard dialogs."""
    tree = _parse(COMPOSE)
    ns = {
        "re": re,
        "SLUG_RE": re.compile(r"^[a-z0-9-]+$"),
        "MAX_TAGS": 8,
        "slugify": _slugify,
        "Adw": FAKE_ADW,
    }
    ns["slug_valid"] = _compile(_extract(tree, "slug_valid"), ns)
    ns["parse_tags"] = _compile(_extract(tree, "parse_tags"), ns)
    return ns


# --- fakes --------------------------------------------------------------------


class FakeRow:
    def __init__(self, text=""):
        self._text = text
        self.classes = set()

    def get_text(self):
        return self._text

    def set_text(self, text):
        self._text = text

    def add_css_class(self, c):
        self.classes.add(c)

    def remove_css_class(self, c):
        self.classes.discard(c)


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

    def set_sensitive(self, s):
        self.sensitive = s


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
        assert signal == "response"
        self.handler = handler

    def present(self, parent):
        self.presented_to = parent


FAKE_ADW = SimpleNamespace(
    AlertDialog=FakeDialog,
    ResponseAppearance=SimpleNamespace(DESTRUCTIVE="destructive"),
)

NS = _compose_ns()
parse_tags = NS["parse_tags"]
slug_valid = NS["slug_valid"]


_METHODS = (
    "_field_state",
    "is_dirty",
    "mark_saved",
    "_on_close_request",
    "_on_guard_response",
    "_on_title_changed",
    "_on_slug_changed",
    "_update_slug_error",
    "_on_body_changed",
    "_sync_action_sensitivity",
)


def make_window(initial=None):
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
        edited_wrap_id="",
        destroyed=False,
        _initial_state=(),
        _slug_user_edited=False,
        _syncing_slug=False,
    )
    s.destroy = lambda: setattr(s, "destroyed", True)
    for name in _METHODS:
        fn = _compile(_extract(tree, name, cls="ArticleComposeWindow"), NS)
        setattr(s, name, fn.__get__(s))
    s._initial_state = s._field_state() if initial is None else initial
    return s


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


def test_article_compose_is_installed_by_meson():
    mb = (ROOT / "src" / "gnostr" / "ui" / "meson.build").read_text()
    assert "'article_compose.py'," in mb
