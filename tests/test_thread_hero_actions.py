"""THREAD-HERO-ACTIONS: the thread hero's repost/reply buttons must work.

Bug (fix/thread-hero-actions): PostWidget.__init__ wired btn_repost/btn_reply
only under `if not is_hero:`, but the hero renders the footer buttons
unconditionally and ThreadView has no repost/reply controls of its own (only
Refresh + Reactions) — so the hero's two buttons were visible and dead. Like
worked because it IS wired for the hero.

Tier-1 (mock-gi): PostWidget subclasses Gtk.Box, which conftest mocks, so the
class cannot be constructed under pytest — the real handlers are ast-extracted
from source and bound to a fake self (house pattern, test_scroll_gate_wiring).
The wiring itself is pinned at source level (same pattern as
test_thread_copy.test_longpress_gesture_is_outside_the_hero_guard).
"""

import ast
import os
import sys
import time
import types
from unittest.mock import MagicMock

SRC = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
)
if SRC not in sys.path:
    sys.path.insert(0, SRC)

POST_WIDGET_PATH = os.path.join(SRC, "gnostr", "ui", "post_widget.py")


def _parse():
    with open(POST_WIDGET_PATH, encoding="utf-8") as f:
        return ast.parse(f.read())


def _post_widget_init():
    for node in _parse().body:
        if isinstance(node, ast.ClassDef) and node.name == "PostWidget":
            for fn in node.body:
                if isinstance(fn, ast.FunctionDef) and fn.name == "__init__":
                    return fn
    raise AssertionError("PostWidget.__init__ not found in post_widget.py")


def _unbound(method_name):
    """Extract the real PostWidget.<method> from source without importing the
    (unconstructable under mock-gi) class."""
    tree = _parse()
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "PostWidget"
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    ns = {
        "Gtk": MagicMock(),
        "Adw": MagicMock(),
        "Gdk": MagicMock(),
        "Pango": MagicMock(),
        "GLib": MagicMock(),
    }
    exec(compile(ast.Module(body=[fn], type_ignores=[]), POST_WIDGET_PATH, "exec"), ns)
    return ns[method_name]


def _is_not_is_hero(stmt):
    return (
        isinstance(stmt, ast.If)
        and isinstance(stmt.test, ast.UnaryOp)
        and isinstance(stmt.test.op, ast.Not)
        and isinstance(stmt.test.operand, ast.Name)
        and stmt.test.operand.id == "is_hero"
    )


def _clicked_connects(node, btn):
    """`self.<btn>.connect("clicked", <handler>)` calls anywhere under node."""
    out = []
    for n in ast.walk(node):
        if (
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "connect"
            and n.args
            and isinstance(n.args[0], ast.Constant)
            and n.args[0].value == "clicked"
            and isinstance(n.func.value, ast.Attribute)
            and isinstance(n.func.value.value, ast.Name)
            and n.func.value.value.id == "self"
            and n.func.value.attr == btn
        ):
            out.append(n)
    return out


# ---------------------------------------------------------------------------
# source pin: the wiring is on the SHARED path (regression guard)
# ---------------------------------------------------------------------------


def test_repost_reply_wiring_is_not_hero_gated():
    """Regression guard: btn_repost/btn_reply must be wired on the SHARED path.

    They used to live inside `if not is_hero:`, which left the thread hero's
    repost/reply buttons visible but dead — the hero renders the footer
    unconditionally and ThreadView owns no repost/reply controls.
    """
    init = _post_widget_init()
    for btn, handler in (("btn_repost", "_on_repost"), ("btn_reply", "_on_reply")):
        connects = _clicked_connects(init, btn)
        assert connects, f"{btn}.connect('clicked', ...) missing from __init__"
        assert len(connects) == 1, f"{btn} clicked-connect must appear exactly once"
        # wired to the real handler, not a lambda/no-op
        h = connects[0].args[1]
        assert (
            isinstance(h, ast.Attribute) and h.attr == handler
        ), f"{btn} must connect to self.{handler}"
        for guard in [s for s in ast.walk(init) if _is_not_is_hero(s)]:
            assert not _clicked_connects(guard, btn), (
                f"{btn} must NOT be wired inside an `if not is_hero:` guard — "
                "the thread hero needs the repost/reply buttons too"
            )


# ---------------------------------------------------------------------------
# handler behaviour on a hero-shaped fake self
# ---------------------------------------------------------------------------


class FakePostWidget:
    """Hero-shaped by default: ThreadView builds the hero WITHOUT root_id/
    root_pk, so _root_id/_root_pk fall back to event_id/pubkey (root ==
    parent == event_id — the correct NIP-10 shape for replying to a root).

    scroll_gate=None models the ungated thread page; _activation_gated is
    time-based (cooldown), never press-origin-based, so a hero click passes
    exactly like the hero's working like/zap buttons.
    """

    def __init__(self, scroll_gate=None, root_id=None, root_pk=None):
        self.main_window = MagicMock()
        self.main_window.pub_key = "a" * 64
        self.main_window.client.publish_repost.return_value = True
        self.main_window.client.publish_post.return_value = True
        self.main_window.scroll_gate = scroll_gate
        self.event_id = "e" * 64
        self.pubkey = "b" * 64
        self._root_id = root_id or self.event_id
        self._root_pk = root_pk or self.pubkey

    def __getattr__(self, name):
        fn = _unbound(name)

        def bound(*a, _s=self, _f=fn):
            return _f(_s, *a)

        object.__setattr__(self, name, bound)
        return bound


def test_hero_repost_click_publishes_repost():
    w = FakePostWidget()
    _unbound("_on_repost")(w, MagicMock())
    w.main_window.client.publish_repost.assert_called_once_with(
        w.event_id, w.pubkey, target_kind=1, original_event=None
    )
    w.main_window.add_toast.assert_called_once()


def test_hero_repost_passes_idle_scroll_gate():
    """The scroll gate is time-based (scroll cooldown), not press-origin-based:
    a hero click with no recent scroll passes exactly like the hero's working
    like/zap buttons. Pins the task's 'do NOT change the gate' property."""
    from gnostr.util.scroll_gate import ScrollGate

    gate = ScrollGate(clock=time.monotonic, grace_ms=600)
    gate.mark_scroll(is_touch=True)
    gate.last_stamp = time.monotonic() - 1.0  # glide long over
    w = FakePostWidget(scroll_gate=gate)
    _unbound("_on_repost")(w, MagicMock())
    w.main_window.client.publish_repost.assert_called_once()


def _capture_compose(monkeypatch):
    """Replace gnostr.dialogs with a stub so _on_reply's runtime
    `from gnostr.dialogs import ComposeWindow` binds to a recorder."""
    stub = types.ModuleType("gnostr.dialogs")
    built = []

    class FakeComposeWindow:
        def __init__(self, win, handle_post):
            built.append(self)
            self.win = win
            self.handle_post = handle_post
            self.presented = False

        def present(self):
            self.presented = True

    stub.ComposeWindow = FakeComposeWindow
    monkeypatch.setitem(sys.modules, "gnostr.dialogs", stub)
    return built


def test_hero_reply_click_presents_compose_window(monkeypatch):
    built = _capture_compose(monkeypatch)
    w = FakePostWidget()
    _unbound("_on_reply")(w, MagicMock())
    assert len(built) == 1, "hero reply must present exactly one ComposeWindow"
    assert built[0].win is w.main_window
    assert built[0].presented is True


def test_hero_reply_publishes_root_eq_parent_nip10(monkeypatch):
    """For the hero, root == parent == event_id (reply to a thread root)."""
    built = _capture_compose(monkeypatch)
    w = FakePostWidget()
    _unbound("_on_reply")(w, MagicMock())
    built[0].handle_post("hello")
    w.main_window.client.publish_post.assert_called_once_with(
        "hello",
        reply_to={
            "root": w.event_id,
            "root_pk": w.pubkey,
            "parent": w.event_id,
            "parent_pk": w.pubkey,
        },
        extra_tags=None,
    )


def test_nonhero_reply_keeps_distinct_root_and_parent(monkeypatch):
    """Non-hero wiring unchanged: a reply card threads to its own root."""
    built = _capture_compose(monkeypatch)
    w = FakePostWidget(root_id="r" * 64, root_pk="c" * 64)
    _unbound("_on_reply")(w, MagicMock())
    built[0].handle_post("hello")
    _, kwargs = w.main_window.client.publish_post.call_args
    assert kwargs["reply_to"]["root"] == "r" * 64
    assert kwargs["reply_to"]["root_pk"] == "c" * 64
    assert kwargs["reply_to"]["parent"] == w.event_id
    assert kwargs["reply_to"]["parent_pk"] == w.pubkey


if __name__ == "__main__":
    raise SystemExit("run under pytest: pytest tests/test_thread_hero_actions.py")
