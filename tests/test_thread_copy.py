"""Long-press copy parity between feed cards and the thread hero.

Bug (fix/thread-copy-longpress): the long-press gesture lived inside
PostWidget's `if not is_hero` interaction block, so the thread view's hero
post had NO long-press gesture at all and long-press-to-copy silently did
nothing in ThreadView. A second trap sat behind it: ThreadView constructs
the hero with the TRUNCATED display text, so a naive gesture fix would
have copied the truncated string instead of the full post (the feed
contract copies the full content).

Tier-1 source pins (CI runs pytest; the gtk_real harness is meson-only):
  1. Gtk.GestureLongPress is created at the TOP LEVEL of PostWidget.__init__
     — outside the `if not is_hero` guard — so every PostWidget gets it.
  2. The thread hero PostWidget call passes full_content.
  3. _copy_post (ast-extracted, fake self) writes _full_content to the
     clipboard — not the (possibly truncated) display content.
"""

import ast
import os
import sys
from unittest.mock import MagicMock

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

POST_WIDGET_PATH = os.path.join(SRC, "gnostr", "ui", "post_widget.py")
THREAD_VIEW_PATH = os.path.join(SRC, "gnostr", "ui", "thread_view.py")


def _parse(path):
    with open(path, encoding="utf-8") as f:
        return ast.parse(f.read())


def _post_widget_init(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "PostWidget":
            for fn in node.body:
                if isinstance(fn, ast.FunctionDef) and fn.name == "__init__":
                    return fn
    raise AssertionError("PostWidget.__init__ not found in post_widget.py")


def _longpress_calls(node):
    """Gtk.GestureLongPress(...) constructor calls anywhere inside `node`."""
    return [
        n
        for n in ast.walk(node)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "GestureLongPress"
    ]


def _is_not_is_hero(stmt):
    return (
        isinstance(stmt, ast.If)
        and isinstance(stmt.test, ast.UnaryOp)
        and isinstance(stmt.test.op, ast.Not)
        and isinstance(stmt.test.operand, ast.Name)
        and stmt.test.operand.id == "is_hero"
    )


def test_longpress_gesture_is_outside_the_hero_guard():
    """The long-press gesture must be attached on the SHARED widget path.

    Regression guard: it used to live inside `if not is_hero:`, which made
    the thread hero (is_hero=True) gesture-less — long-press copy did
    nothing on the only post the thread view shows by default.
    """
    init = _post_widget_init(_parse(POST_WIDGET_PATH))
    hero_guard = next((s for s in init.body if _is_not_is_hero(s)), None)
    assert hero_guard is not None, "expected an `if not is_hero:` guard in __init__"
    assert not _longpress_calls(hero_guard), (
        "Gtk.GestureLongPress must NOT live inside the `if not is_hero` guard — "
        "the thread hero needs the copy gesture too"
    )
    top_level = [s for s in init.body if s is not hero_guard]
    found = any(_longpress_calls(s) for s in top_level)
    assert found, "Gtk.GestureLongPress must be created at __init__ top level"


def test_thread_hero_keeps_full_content_for_copy():
    """The hero PostWidget call must pass full_content (THREAD-TRUNC renders
    a cut; copy must still yield the full post, feed parity)."""
    tree = _parse(THREAD_VIEW_PATH)
    hero_calls = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "PostWidget"
        ):
            kw = {k.arg: k.value for k in node.keywords}
            # Only the HERO (is_hero=True) needs full_content: replies/context
            # parents render full text already, so their copy is full by default.
            hero = kw.get("is_hero")
            if isinstance(hero, ast.Constant) and hero.value is True:
                hero_calls.append(kw)
    assert hero_calls, "no is_hero=True PostWidget call found in thread_view.py"
    for kw in hero_calls:
        assert "full_content" in kw, (
            "the thread hero PostWidget must pass full_content so long-press "
            "copy yields the full post, not the truncated hero display"
        )


def test_copy_post_writes_full_content_to_clipboard():
    """ast-extract _copy_post from the real class, bind to a fake self —
    the clipboard must receive _full_content (house pattern: no gi under
    pytest; fake Gdk/Adw in the exec namespace)."""
    tree = _parse(POST_WIDGET_PATH)
    fn = None
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "PostWidget":
            for f in node.body:
                if isinstance(f, ast.FunctionDef) and f.name == "_copy_post":
                    fn = f
    assert fn is not None, "_copy_post not found"
    fn.decorator_list = []

    ns = {"Gdk": MagicMock(), "Adw": MagicMock()}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), POST_WIDGET_PATH, "exec"), ns)

    clipboard = MagicMock()
    display = MagicMock()
    display.get_clipboard.return_value = clipboard
    ns["Gdk"].Display.get_default.return_value = display

    fake_self = MagicMock()
    fake_self._full_content = "FULL POST TEXT"
    fake_self.content = "FULL POST T…"  # truncated display must NOT be copied
    ns["_copy_post"](fake_self)

    # The content provider must be built from _full_content (not the
    # truncated display string) and handed to the clipboard exactly once.
    ns["Gdk"].ContentProvider.new_for_value.assert_called_once_with("FULL POST TEXT")
    clipboard.set_content.assert_called_once()
    fake_self.main_window.add_toast.assert_called_once()


if __name__ == "__main__":
    test_longpress_gesture_is_outside_the_hero_guard()
    test_thread_hero_keeps_full_content_for_copy()
    test_copy_post_writes_full_content_to_clipboard()
    print("OK: thread long-press copy source pins hold")
