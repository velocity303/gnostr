"""Article reader width contract (AW-G13, strategy article-width §4.1).

NIP-23 article bodies carry long unbreakable tokens (bare URLs, base64,
code-fence lines). The reader ScrolledWindow has hpolicy=NEVER by design —
the article must never push the page sideways — so any label whose natural
width exceeds the column clips instead of wrapping (Librem 5 field bug:
the article tail is unreachable). The house fix is the G13 wrap contract
(ui/AGENTS.md, test_relay_log_wrap.py precedent): wrap=True +
Pango.WrapMode.WORD_CHAR + max_width_chars=1 + hexpand=True. WORD_CHAR
breaks mid-word only when a single word exceeds the line; max_width_chars=1
keeps the label's natural width tiny so the clamp/viewport decides the real
wrap width (the old per-label 90/80 ch caps did the opposite).

Source-level AST check (the conftest gi mocks make real GTK construction
unintrospectable — same tier and pattern as tests/test_relay_log_wrap.py):
the four label constructions in articles_page.py must carry the contract,
the reader ScrolledWindow keeps NEVER hpolicy, no max_width_chars=90 cap
survives, and the reader cover call passes an explicit width_hint (the
clamp column) instead of relying on the loader's hardcoded 600 px fallback.
"""

import ast
import os

_HERE = os.path.dirname(os.path.abspath(__file__))
_ARTICLES_PATH = os.path.normpath(
    os.path.join(_HERE, "..", "src", "gnostr", "ui", "articles_page.py")
)
_RENDERER_PATH = os.path.normpath(
    os.path.join(_HERE, "..", "src", "gnostr", "renderer.py")
)


def _articles_source():
    with open(_ARTICLES_PATH, encoding="utf-8") as f:
        return f.read()


def _class_method(cls_name, fn_name):
    tree = ast.parse(_articles_source())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls_name
    )
    for n in cls.body:
        if isinstance(n, ast.FunctionDef) and n.name == fn_name:
            return n
    # S6: the block builder was extracted into the module-level shared
    # render_blocks helper (reader + compose preview) — the G13 label and
    # code-viewport contracts moved with the code; resolve module-level.
    return next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == fn_name
    )


def _label_call(cls_name, fn_name, var):
    """Return the ast.Call for `var = Gtk.Label(...)` in ClassDef.method."""
    fn = _class_method(cls_name, fn_name)
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if (
                    isinstance(tgt, ast.Name)
                    and tgt.id == var
                    and isinstance(node.value, ast.Call)
                ):
                    return node.value
    raise AssertionError(f"{var} assignment not found in {cls_name}.{fn_name}")


def _kwargs(call):
    return {kw.arg: kw.value for kw in call.keywords if kw.arg}


# The four labels strategy §4.1 puts under the G13 contract. AW-BLOCKS
# Phase B moved the reader body label into the block builder (one G13 label
# per prose run); S6 lifted the builder to the module-level render_blocks
# helper (_class_method resolves it); the contract itself is unchanged.
_G13_LABELS = [
    ("ArticleReaderPage", "render_blocks", "content"),  # reader body prose run
    ("ArticleReaderPage", "_render_comments", "text"),  # comment body
    ("ArticlesPage", "_render_card", "title"),  # list-row title
    ("ArticlesPage", "_render_card", "summ"),  # list-row summary
]


def test_g13_labels_are_constructed_with_wrap_contract():
    for cls_name, fn_name, var in _G13_LABELS:
        call = _label_call(cls_name, fn_name, var)
        assert isinstance(call.func, ast.Attribute) and call.func.attr == (
            "Label"
        ), f"{cls_name}.{fn_name}: {var} must be a Gtk.Label construction"
        kw = _kwargs(call)
        wrap = kw.get("wrap")
        assert (
            isinstance(wrap, ast.Constant) and wrap.value is True
        ), f"{cls_name}.{fn_name}.{var}: contract needs wrap=True"
        wm = kw.get("wrap_mode")
        rendered = ast.dump(wm) if wm is not None else ""
        assert "WORD_CHAR" in rendered and "Pango" in rendered, (
            f"{cls_name}.{fn_name}.{var}: contract needs "
            "wrap_mode=Pango.WrapMode.WORD_CHAR so a single over-long word "
            "(bare URL) breaks mid-word instead of clipping"
        )
        hx = kw.get("hexpand")
        assert isinstance(hx, ast.Constant) and hx.value is True, (
            f"{cls_name}.{fn_name}.{var}: contract needs hexpand=True to "
            "fill the row/clamp width"
        )


def test_g13_labels_use_single_char_natural_width():
    """max_width_chars=1 (not the old 90/80 ch caps): the natural width must
    stay tiny so the clamp/viewport — not the label — decides the column."""
    for cls_name, fn_name, var in _G13_LABELS:
        kw = _kwargs(_label_call(cls_name, fn_name, var))
        mw = kw.get("max_width_chars")
        assert isinstance(mw, ast.Constant) and mw.value == 1, (
            f"{cls_name}.{fn_name}.{var}: max_width_chars must be 1 (G13), "
            "not a per-label ch cap"
        )


def test_no_max_width_chars_90_remains():
    """AST-level (comments may discuss the old cap): no set_max_width_chars(90)
    call and no max_width_chars=90 construction kwarg survives anywhere."""
    tree = ast.parse(_articles_source())
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "set_max_width_chars"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == 90
            ):
                raise AssertionError(
                    f"set_max_width_chars(90) call remains at line "
                    f"{node.lineno} (strategy §4.1)"
                )
            for kw in node.keywords:
                if (
                    kw.arg == "max_width_chars"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value == 90
                ):
                    raise AssertionError(
                        f"max_width_chars=90 kwarg remains at line "
                        f"{kw.lineno} (strategy §4.1)"
                    )


def test_reader_scrolled_window_keeps_never_hpolicy():
    """The reader owns vertical scroll only; NEVER hpolicy stays — the fix
    is wrap discipline, not a horizontal scrollbar (strategy §4.1)."""
    fn = _class_method("ArticleReaderPage", "_render_page")
    body_src = ast.get_source_segment(_articles_source(), fn) or ""
    assert body_src, "_render_page source segment missing"
    assert (
        "set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)" in body_src
    ), "reader ScrolledWindow must keep NEVER hpolicy / AUTOMATIC vpolicy"


def test_code_block_viewport_is_the_only_horizontal_scroll():
    """AW-BLOCKS §4.2: the horizontal scroll lives in the code viewport
    ONLY — render_blocks gives a fenced code block a ScrolledWindow with
    AUTOMATIC hpolicy / NEVER vpolicy; everywhere else stays vertical-only."""
    fn = _class_method("ArticleReaderPage", "render_blocks")
    body_src = ast.get_source_segment(_articles_source(), fn) or ""
    assert body_src, "render_blocks source segment missing"
    assert (
        "set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)" in body_src
    ), "code block viewport must be the horizontal scroll (AUTOMATIC, NEVER)"


def test_reader_cover_passes_explicit_width_hint():
    """The cover must not rely on the loader's hardcoded 600 px fallback:
    the reader call site passes width_hint (the clamp column)."""
    fn = _class_method("ArticleReaderPage", "_render_page")
    for node in ast.walk(fn):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "load_image_into_widget"
        ):
            kw = {k.arg for k in node.keywords}
            assert (
                "width_hint" in kw
            ), "reader cover call must pass width_hint (AW-G13 cover fix)"
            return
    raise AssertionError("load_image_into_widget call not found in _render_page")


def test_loader_accepts_width_hint():
    """renderer.load_image_into_widget gained an explicit width_hint kwarg.
    Default None keeps every other caller's behavior. (The MAX_WIDHT typo
    this test used to pin as "deliberately untouched" has since been fixed —
    the attribute is MAX_WIDTH app-wide now, guarded by
    tests/test_phone_window_maximize.py.)"""
    with open(_RENDERER_PATH, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ImageLoader"
    )
    fn = next(
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "load_image_into_widget"
    )
    args = fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs
    assert "width_hint" in [
        a.arg for a in args
    ], "load_image_into_widget must accept width_hint"
