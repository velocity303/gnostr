"""NIP-30 emoji-palette authoring (t_03708a62), headless tier-1.

Guards:
  * the REACTION_PALETTE constant: 8 entries, every emoji buckets as 'emoji'
    under the REAL EMOJI-TALLY bucketing (authoring and display stay
    coherent), shortcodes colon-wrapped and unique, no two entries collapse
    to the same normalized glyph;
  * client.publish_reaction passes emj through to the REAL build_reaction_event
    and labels +/-/emoji correctly;
  * PostWidget._publish_emoji_reaction publishes (event_id, pubkey, emoji,
    emj=shortcode), pops the palette down, toasts on failure, and NEVER
    touches the heart counter (lbl_likes) — EMOJI-TALLY decision;
  * PostWidget._open_emoji_palette lazily builds a 4x2 grid of emoji buttons
    anchored to btn_like and pops it up; each button's real click handler
    publishes its palette pair;
  * source pin: PostWidget.__init__ attaches a GestureLongPress to btn_like
    inside the `if my_pk:` block (logged-in only).

Under the conftest gi mocks the widget classes are Mocks, so the real methods
are extracted from source via ast and bound to lightweight fakes (same
pattern as test_scroll_gate_wiring.py).
"""

import ast
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

from gnostr import nostr_utils

_SRC = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "gnostr")
)


def _extract(rel_path, cls_name, method_name, extra_ns=None):
    """Extract the real <cls>.<method> function from source without importing
    the (Mock-based) class."""
    path = os.path.join(_SRC, rel_path)
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls_name
    )
    fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    mod = ast.Module(body=[fn], type_ignores=[])
    ns = {
        "Gtk": MagicMock(),
        "Adw": MagicMock(),
        "Gdk": MagicMock(),
        "Pango": MagicMock(),
        "GLib": MagicMock(),
    }
    if extra_ns:
        ns.update(extra_ns)
    exec(compile(mod, path, "exec"), ns)
    return ns[method_name]


def _palette():
    """Read the module-level REACTION_PALETTE assignment out of post_widget.py
    (importing the module under mock-gi is avoided — house pattern)."""
    path = os.path.join(_SRC, "ui", "post_widget.py")
    tree = ast.parse(open(path, encoding="utf-8").read())
    assign = next(
        n
        for n in tree.body
        if isinstance(n, ast.Assign)
        and any(getattr(t, "id", None) == "REACTION_PALETTE" for t in n.targets)
    )
    ns = {}
    exec(compile(ast.Module(body=[assign], type_ignores=[]), path, "exec"), ns)
    return ns["REACTION_PALETTE"]


# ---- palette constant ----------------------------------------------------------


def test_palette_shape_and_display_coherence():
    pal = _palette()
    assert len(pal) == 8
    glyphs, codes = [], []
    for emoji, code in pal:
        # Every authored emoji must bucket as 'emoji' under the display card's
        # own bucketing — an authored emoji that did not bucket would never
        # show on the card's tally chip (authoring/display coherence).
        assert nostr_utils.reaction_bucket(emoji) == "emoji", emoji
        assert code.startswith(":") and code.endswith(":") and len(code) > 2, code
        glyphs.append(nostr_utils.normalize_reaction_emoji(emoji))
        codes.append(code)
    assert len(set(codes)) == len(codes), "duplicate shortcode"
    assert len(set(glyphs)) == len(glyphs), "two entries collapse to one glyph"


# ---- client.publish_reaction passthrough ----------------------------------------


class _RecordingUtils:
    def __init__(self):
        self.calls = []

    def build_reaction_event(self, *a, **k):
        self.calls.append((a, k))
        return {"stub": True}


class _Recorder:
    def __init__(self, ret=True):
        self.calls = []
        self._ret = ret

    def __call__(self, *a, **k):
        self.calls.append((a, k))
        return self._ret


def _client_self(dispatch=None):
    return SimpleNamespace(
        my_pubkey="pk",
        _can_sign=lambda: True,
        _dispatch_signed=dispatch or (lambda ev, label: True),
    )


def test_publish_reaction_passes_emj_to_builder():
    pub = _RecordingUtils()
    fn = _extract(
        "client.py",
        "NostrClient",
        "publish_reaction",
        {"gnostr": SimpleNamespace(nostr_utils=pub)},
    )
    fn(_client_self(), "evt", "author", "🔥", emj=":fire:")
    args, kwargs = pub.calls[0]
    assert args == ("pk", "evt", "author", "🔥")
    assert kwargs == {"emj": ":fire:"}


def test_publish_reaction_plain_like_omits_emj():
    pub = _RecordingUtils()
    fn = _extract(
        "client.py",
        "NostrClient",
        "publish_reaction",
        {"gnostr": SimpleNamespace(nostr_utils=pub)},
    )
    fn(_client_self(), "evt", "author", "+")
    _args, kwargs = pub.calls[0]
    assert kwargs == {"emj": None}


def test_publish_reaction_label_mapping_end_to_end_real_builder():
    """Real build_reaction_event through publish_reaction: kind-7 with the
    emoji content + emj tag; labels Like/Unlike/Reaction for + / - / emoji."""
    signed = []
    fn = _extract(
        "client.py",
        "NostrClient",
        "publish_reaction",
        {"gnostr": SimpleNamespace(nostr_utils=nostr_utils)},
    )
    self_ = _client_self(lambda ev, label: signed.append((ev, label)))
    fn(self_, "evt", "author", "+")
    fn(self_, "evt", "author", "-")
    fn(self_, "evt", "author", "🔥", emj=":fire:")
    (ev_plus, lab_plus), (ev_minus, lab_minus), (ev_emj, lab_emj) = signed
    assert lab_plus == "Like" and ev_plus["content"] == "+"
    assert lab_minus == "Unlike" and ev_minus["content"] == "-"
    assert lab_emj == "Reaction"
    assert ev_emj["kind"] == 7 and ev_emj["content"] == "🔥"
    assert ["emj", ":fire:"] in ev_emj["tags"]


# ---- PostWidget._publish_emoji_reaction ------------------------------------------


class FakePop:
    def __init__(self):
        self.popdowns = 0

    def popdown(self):
        self.popdowns += 1


def _widget_self(publish_ret=True):
    pub = _Recorder(ret=publish_ret)
    toasts = _Recorder()
    adw = MagicMock()
    self_ = SimpleNamespace(
        main_window=SimpleNamespace(
            client=SimpleNamespace(publish_reaction=pub), add_toast=toasts
        ),
        event_id="evt",
        pubkey="author",
        _emoji_palette=FakePop(),
    )
    return self_, pub, toasts, adw


def test_publish_emoji_reaction_publishes_pair_and_popsdown():
    adw = MagicMock()
    fn = _extract(
        "ui/post_widget.py", "PostWidget", "_publish_emoji_reaction", {"Adw": adw}
    )
    self_, pub, toasts, _ = _widget_self()
    fn(self_, "🔥", ":fire:")
    assert pub.calls == [(("evt", "author", "🔥"), {"emj": ":fire:"})]
    assert self_._emoji_palette.popdowns == 1
    assert adw.Toast.call_args.kwargs["title"] == "Reacted 🔥"


def test_publish_emoji_reaction_failure_toasts_and_still_popsdown():
    adw = MagicMock()
    fn = _extract(
        "ui/post_widget.py", "PostWidget", "_publish_emoji_reaction", {"Adw": adw}
    )
    self_, pub, toasts, _ = _widget_self(publish_ret=False)
    fn(self_, "🎉", ":tada:")
    assert len(pub.calls) == 1
    assert self_._emoji_palette.popdowns == 1
    assert adw.Toast.call_args.kwargs["title"] == "Failed to react"


def test_publish_emoji_reaction_never_touches_heart_counter():
    """EMOJI-TALLY decision: emoji arrivals never touch the heart integer."""
    path = os.path.join(_SRC, "ui", "post_widget.py")
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "PostWidget"
    )
    fn = next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "_publish_emoji_reaction"
    )
    body_src = ast.get_source_segment(src, fn) or ""
    assert "lbl_likes" not in body_src
    assert "_update_like_icon" not in body_src


# ---- PostWidget._open_emoji_palette -----------------------------------------------


class FakeBtn:
    def __init__(self, label=None, css_classes=None):
        self.label = label
        self.css = css_classes
        self.tooltip = None
        self.handlers = {}

    def set_tooltip_text(self, t):
        self.tooltip = t

    def connect(self, sig, h):
        self.handlers[sig] = h


class FakeGrid:
    def __init__(self, **kwargs):
        self.attached = []

    def attach(self, child, x, y, w, h):
        self.attached.append((child, x, y))


class FakePopover:
    def __init__(self):
        self.parent = None
        self.child = None
        self.popups = 0
        self.popdowns = 0

    def set_parent(self, p):
        self.parent = p

    def set_child(self, c):
        self.child = c

    def popup(self):
        self.popups += 1

    def popdown(self):
        self.popdowns += 1


def _fake_gtk():
    return SimpleNamespace(Popover=FakePopover, Grid=FakeGrid, Button=FakeBtn)


def _palette_self():
    self_ = SimpleNamespace(btn_like="BTN")
    pub_fn = _extract("ui/post_widget.py", "PostWidget", "_publish_emoji_reaction")
    self_._publish_emoji_reaction = lambda e, s: pub_fn(self_, e, s)
    return self_


def test_open_emoji_palette_builds_grid_and_popups():
    fn = _extract(
        "ui/post_widget.py",
        "PostWidget",
        "_open_emoji_palette",
        {"Gtk": _fake_gtk(), "REACTION_PALETTE": _palette()},
    )
    self_ = _palette_self()
    fn(self_)
    pop = self_._emoji_palette
    assert isinstance(pop, FakePopover)
    assert pop.parent == "BTN"
    assert pop.popups == 1
    grid = pop.child
    assert len(grid.attached) == 8
    # 4x2 grid layout
    assert {(x, y) for _w, x, y in grid.attached} == {
        (c, r) for r in (0, 1) for c in (0, 1, 2, 3)
    }
    # button labels are the palette emojis in order, tooltips the shortcodes
    pal = _palette()
    assert [w.label for w, _x, _y in grid.attached] == [e for e, _s in pal]
    assert [w.tooltip for w, _x, _y in grid.attached] == [s for _e, s in pal]


def test_open_emoji_palette_is_lazy_and_reuses_popover():
    fn = _extract(
        "ui/post_widget.py",
        "PostWidget",
        "_open_emoji_palette",
        {"Gtk": _fake_gtk(), "REACTION_PALETTE": _palette()},
    )
    self_ = _palette_self()
    fn(self_)
    first = self_._emoji_palette
    fn(self_)
    assert self_._emoji_palette is first
    assert first.popups == 2


def test_palette_button_click_publishes_its_pair():
    """The REAL click lambdas wired by _open_emoji_reaction route through the
    REAL _publish_emoji_reaction into client.publish_reaction."""
    fn = _extract(
        "ui/post_widget.py",
        "PostWidget",
        "_open_emoji_palette",
        {"Gtk": _fake_gtk(), "REACTION_PALETTE": _palette()},
    )
    self_, pub, toasts, _ = _widget_self()
    self_.btn_like = "BTN"
    self_._emoji_palette = None  # force the real lazy build through fake Gtk
    pub_fn = _extract("ui/post_widget.py", "PostWidget", "_publish_emoji_reaction")
    self_._publish_emoji_reaction = lambda e, s: pub_fn(self_, e, s)
    fn(self_)
    pop = self_._emoji_palette
    pal = _palette()
    for (btn, _x, _y), (emoji, code) in zip(pop.child.attached, pal):
        pub.calls.clear()
        btn.handlers["clicked"](btn)
        assert pub.calls == [(("evt", "author", emoji), {"emj": code})], emoji


# ---- source pin: long-press wired to btn_like, logged-in only ----------------------


def test_like_button_longpress_wired_when_logged_in():
    path = os.path.join(_SRC, "ui", "post_widget.py")
    tree = ast.parse(open(path, encoding="utf-8").read())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "PostWidget"
    )
    init = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "__init__"
    )
    lp_vars = set()
    for n in ast.walk(init):
        if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call):
            f = n.value.func
            if isinstance(f, ast.Attribute) and f.attr == "GestureLongPress":
                lp_vars.update(t.id for t in n.targets if isinstance(t, ast.Name))
    assert lp_vars, "no GestureLongPress constructed in __init__"

    def attached_calls(node):
        out = set()
        for n in ast.walk(node):
            if (
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr == "add_controller"
                and n.args
                and isinstance(n.args[0], ast.Name)
                and n.args[0].id in lp_vars
                and isinstance(n.func.value, ast.Attribute)
                and n.func.value.attr == "btn_like"
            ):
                out.add(n.args[0].id)
        return out

    wired = attached_calls(init)
    assert wired, "no GestureLongPress attached to btn_like"
    # The wiring must live inside the `if my_pk:` block (buttons are only
    # wired when logged in; a dead gesture on an unwired button is a trap).
    inside = False
    for n in ast.walk(init):
        if (
            isinstance(n, ast.If)
            and isinstance(n.test, ast.Name)
            and n.test.id == "my_pk"
        ):
            if attached_calls(n):
                inside = True
    assert inside, "like-button long-press must be wired only when logged in"
