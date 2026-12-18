"""GNOSTR-BOLT11 tier-1: lnbc detection, decode guard, payable card, hard rule.

HARD RULE (James standing policy): a payment is NEVER auto-initiated. The
card only PRESENTS the invoice; the wallet call happens only after an
explicit confirm tap, only inside ui/invoice_card.py::_do_pay. These tests
pin the rule three ways: source scan (single call site), behavior (no
wallet call until the confirm callback fires), and fake-self behavior (the
card handlers hold no wallet object at all).

Decode expectations are byte-exact against the BOLT-11 spec test vectors
(same set as docs/specs/bolt11-vectors.json).
"""

import ast
import html
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gnostr import renderer as renderer_mod
from gnostr.renderer import ContentRenderer
from gnostr.ui import invoice_card as ic
from gnostr.zaps.bolt11 import (
    BOLT11_RE,
    Bolt11Error,
    decode_invoice,
    expiry_deadline,
    is_expired,
)

SRC = Path(__file__).resolve().parent.parent / "src/gnostr"

# --- BOLT-11 spec test vectors (byte-exact) --------------------------------
V10M = (
    "lnbc10m1pvjluezpp5qqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqypq"
    "dp9wpshjmt9de6zqmt9w3skgct5vysxjmnnd9jx2mq8q8a04uqsp5zyg3zyg3zyg3zyg3"
    "zyg3zyg3zyg3zyg3zyg3zyg3zyg3zygs9q2gqqqqqqsgq7hf8he7ecf7n4ffphs6awl9t"
    "6676rrclv9ckg3d3ncn7fct63p6s365duk5wrk202cfy3aj5xnnp5gs3vrdvruverwwq"
    "7yzhkf5a3xqpd05wjc"
)
COFFEE_U = (
    "lnbc2500u1pvjluezpp5qqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfq"
    "ypqdq5xysxxatsyp3k7enxv4jsxqzpusp5zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zy"
    "g3zyg3zyg3zygs9qrsgqwgt7mcn5yqw3yx0w94pswkpq6j9uh6xfqqqtsk4tnarugeek"
    "td4hg5975x9am52rz4qskukxdmjemg92vvqz8nvmsye63r5ykel43pgz7zq0g2"
)
FUTURE25M = (
    "lnbc25m1p70xwfzpp5qqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqyp"
    "qdpl2pkx2ctnv5sxxmmwwd5kgetjypeh2ursdae8g6twvus8g6rfwvs8qun0dfjkxaqn"
    "p4q0n326hr8v9zprg8gsvezcch06gfaqqhde2aj730yg0durunfhv66sp5zyg3zyg3zy"
    "g3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zygs9qrsgqsp5zyg3zyg3zyg3zyg3z"
    "yg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zygsp5cfzp9ugllvk03rltd6hvndxj26ux6gc"
    "xc5azyxk060rj9tzghct5zvjlps76gx8wpq5yuu79688k8gnm2c0al6v608s96l0xzrr"
    "lqqwnzxmu"
)
NOAMT = (
    "lnbc1pvjluezpp5qqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqypqdp"
    "l2pkx2ctnv5sxxmmwwd5kgetjypeh2ursdae8g6na6hlh"
)
PICO_BAD = (
    "lnbc2500000001p1pvjluezpp5qqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqqqsyqcyq5r"
    "qwzqfqypqdq5xysxxatsyp3k7enxv4jsxqzpusp5zyg3zyg3zyg3zyg3zyg3zyg3zyg3"
    "zyg3zyg3zyg3zyg3zygs9qrsgq0lzc236j96a95uv0m3umg28gclm5lqxtqqwk32uuk4"
    "k6673k6n5kfvx3d2h8s295fad45fdhmusm8sjudfhlf6dcsxmfvkeywmjdkxcp99202x"
)


def _extract_method(module, cls_name, meth_name, extra_ns=None):
    """Exec one method's ClassDef body against a copy of the module globals.

    House pattern: classes whose base is a mocked gi type come out as Mocks
    under conftest, so behavior tests re-extract the real function object.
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


class FakeWindow:
    def __init__(self, backend=None, db=None, logged_in=True):
        self.pub_key = "a" * 64 if logged_in else None
        self.db = db
        self._zap_backend = backend
        self.toasts = []

    def add_toast(self, toast):
        self.toasts.append(toast)


class FakeBackend:
    def __init__(self, result=None, error=None):
        self.calls = []
        self.result = result if result is not None else {"fees_paid_msat": 0}
        self.error = error

    def pay_invoice(self, bolt11, amount_msat=None):
        self.calls.append((bolt11, amount_msat))
        if self.error:
            raise self.error
        return self.result


class SyncThread:
    """threading.Thread stand-in: run(target) inline (house pattern)."""

    def __init__(self, target=None, daemon=None):
        self._target = target

    def start(self):
        self._target()


class SpyDialog:
    """InvoiceConfirmDialog stand-in: records ctor + present, exposes on_answer."""

    built = None

    def __init__(self, window_ref, invoice_str, decoded, on_answer):
        self.window_ref = window_ref
        self.invoice_str = invoice_str
        self.decoded = decoded
        self.on_answer = on_answer
        self.presented = False
        self.confirmed_amount_msat = decoded["amount_msat"]
        SpyDialog.built = self

    def present(self):
        self.presented = True


@pytest.fixture
def toast_recorder(monkeypatch):
    titles = []
    monkeypatch.setattr(ic, "_toast", lambda win, title: titles.append(title))
    return titles


@pytest.fixture
def sync_pay_env(monkeypatch, toast_recorder):
    """start_pay_invoice runs end-to-end synchronously: sync thread,
    immediate GLib.idle_add, recorded toasts."""
    SpyDialog.built = None  # no leak from a previous test
    monkeypatch.setattr(ic, "threading", SimpleNamespace(Thread=SyncThread))
    monkeypatch.setattr(ic, "GLib", SimpleNamespace(idle_add=lambda cb, *a: cb()))
    monkeypatch.setattr(ic, "InvoiceConfirmDialog", SpyDialog)
    return toast_recorder


# --- detection: regex -------------------------------------------------------


def test_regex_matches_official_vectors():
    for v in (V10M, COFFEE_U, FUTURE25M, NOAMT, PICO_BAD):
        m = BOLT11_RE.search(v)
        assert m and m.group(1) == v, v[:24]


def test_regex_finds_invoice_inside_sentence():
    m = BOLT11_RE.search(f"please pay {V10M} today")
    assert m and m.group(1) == V10M


def test_regex_stops_at_trailing_punctuation():
    m = BOLT11_RE.search(f"invoice: {V10M}. thanks")
    assert m and m.group(1) == V10M


@pytest.mark.parametrize(
    "lookalike",
    [
        "lnbc",
        "lnbc1",
        "lnbc1a",
        "lnbc2500u1short",
        "lnbc5x1pvjluezpp5qqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqypq",
        "lnbc0u1pvjluezpp5qqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqypq",
        "xx" + COFFEE_U,  # left boundary: glued alnum disqualifies
    ],
)
def test_regex_rejects_lookalikes(lookalike):
    assert BOLT11_RE.search(lookalike) is None


def test_regex_absorbs_trailing_alnum_but_decode_guard_rejects():
    m = BOLT11_RE.search(V10M + "abc")
    assert m  # regex takes the longer run; the decode guard is the backstop
    with pytest.raises(Bolt11Error):
        decode_invoice(m.group(1))


# --- detection: decode guard -------------------------------------------------


def test_decode_fields_official_vector():
    d = decode_invoice(V10M)
    assert d["amount_msat"] == 1_000_000_000
    assert d["description"] == "payment metadata inside"
    assert d["timestamp"] == 1496314658
    assert d["expiry_s"] == 3600  # BOLT-11 default
    assert d["network"] == "mainnet"


def test_decode_expiry_x_tag_override():
    d = decode_invoice(COFFEE_U)
    assert d["amount_msat"] == 250_000_000
    assert d["description"] == "1 cup coffee"
    assert d["expiry_s"] == 60


def test_decode_zero_amount_vector():
    d = decode_invoice(NOAMT)
    assert d["amount_msat"] == 0
    assert ic.format_sats(d["amount_msat"]) == "Any amount"


def test_decode_rejects_pico_fraction():
    with pytest.raises(Bolt11Error):
        decode_invoice(PICO_BAD)


def test_decode_rejects_invalid_charset():
    bad = V10M[:-6] + "!" + V10M[-5:]
    with pytest.raises(Bolt11Error):
        decode_invoice(bad)


def test_decode_rejects_mixed_case():
    mixed = "L" + V10M[1:]
    assert BOLT11_RE.search(mixed)  # regex is case-insensitive...
    with pytest.raises(Bolt11Error):  # ...the decoder is not
        decode_invoice(mixed)


# --- expiry helpers -----------------------------------------------------------


def test_is_expired_future_vector():
    d = decode_invoice(FUTURE25M)
    assert d["timestamp"] == 2096314658
    assert is_expired(d) is False
    assert expiry_deadline(d) == 2096314658 + 3600


def test_is_expired_old_vector():
    assert is_expired(decode_invoice(V10M)) is True


def test_format_expiry_strings():
    d = decode_invoice(FUTURE25M)
    deadline = 2096314658 + 3600
    assert ic.format_expiry(d, now=deadline - 3600) == "expires in 1h 00m"
    assert ic.format_expiry(d, now=deadline - 90) == "expires in 1m"
    assert ic.format_expiry(d, now=deadline - 30) == "expires in 30s"
    assert ic.format_expiry(d, now=deadline + 1) == "Expired"
    assert ic.format_expiry({"timestamp": 0}) == "no expiry info"


def test_format_sats_strings():
    assert ic.format_sats(0) == "Any amount"
    assert ic.format_sats(1_000_000_000) == "1,000,000 sats"
    assert ic.format_sats(250_000_000) == "250,000 sats"
    assert ic.format_sats(1500) == "1,500 msat"


# --- renderer hook -------------------------------------------------------------


class _FakeBox:
    def __init__(self, **kw):
        self.children = []

    def append(self, w):
        self.children.append(w)


@pytest.fixture
def render_env(monkeypatch):
    """Isolate render()'s text path: fake Gtk/GLib module globals, record
    text labels and invoice cards."""
    labels, cards = [], []

    def fake_text_label(markup, window_ref):
        labels.append(markup)
        return Mock()

    def fake_add_card(box, invoice_str, decoded, window_ref, post_widget_ref=None):
        cards.append((invoice_str, decoded))
        box.append(Mock())  # marker: the card widget would be appended here

    monkeypatch.setattr(ContentRenderer, "_text_label", staticmethod(fake_text_label))
    monkeypatch.setattr(
        ContentRenderer, "_add_invoice_card", staticmethod(fake_add_card)
    )
    monkeypatch.setattr(
        renderer_mod,
        "Gtk",
        SimpleNamespace(Box=_FakeBox, Label=lambda **kw: Mock(), Orientation=Mock()),
    )
    monkeypatch.setattr(
        renderer_mod,
        "GLib",
        SimpleNamespace(markup_escape_text=lambda s: html.escape(s, quote=False)),
    )
    return SimpleNamespace(labels=labels, cards=cards)


def test_renderer_replaces_invoice_with_card(render_env):
    box = ContentRenderer.render(f"please pay {V10M} today", None, None)
    assert [c[0] for c in render_env.cards] == [V10M]
    assert render_env.cards[0][1]["amount_msat"] == 1_000_000_000
    # the raw lnbc blob never renders as text
    assert render_env.labels == ["please pay ", " today"]
    assert not any("lnbc" in lbl for lbl in render_env.labels)
    assert not any("[Render error" in lbl for lbl in render_env.labels)
    assert len(box.children) == 3  # text, card, text


def test_renderer_keeps_undecodable_lookalike_as_text(render_env):
    ContentRenderer.render(f"send to {PICO_BAD} now", None, None)
    assert render_env.cards == []
    assert render_env.labels == [f"send to {PICO_BAD} now"]


def test_renderer_bare_invoice_renders_card_only(render_env):
    ContentRenderer.render(V10M, None, None)
    assert [c[0] for c in render_env.cards] == [V10M]
    assert all("lnbc" not in lbl for lbl in render_env.labels)


# --- card handlers: no wallet access at all ------------------------------------


def test_on_pay_only_opens_confirm_gate(toast_recorder, monkeypatch):
    calls = []

    def spy_start(mw, invoice_str, decoded, on_confirmed=None, on_done=None):
        calls.append((mw, invoice_str, on_confirmed, on_done))

    on_pay = _extract_method(
        ic, "InvoiceCard", "_on_pay", {"start_pay_invoice": spy_start}
    )
    count = _extract_method(ic, "InvoiceCard", "_count_confirmed")
    reset = _extract_method(ic, "InvoiceCard", "_reset_confirm")

    mw = FakeWindow(backend=FakeBackend())
    card = SimpleNamespace(
        _confirm_open=False,
        window_ref=mw,
        invoice_str=V10M,
        decoded=decode_invoice(V10M),
        pay_confirms=0,
    )
    card._count_confirmed = lambda: count(card)
    card._reset_confirm = lambda: reset(card)

    on_pay(card)
    assert len(calls) == 1
    assert calls[0][0] is mw and calls[0][1] == V10M
    assert mw._zap_backend.calls == []  # nothing paid before confirm
    calls[0][2]()  # on_confirmed
    assert card.pay_confirms == 1
    calls[0][3]()  # on_done
    assert card._confirm_open is False

    card._confirm_open = True  # a sheet is already open
    on_pay(card)
    assert len(calls) == 1  # no second dialog


def test_on_copy_uses_clipboard_not_wallet(toast_recorder):
    clips = []
    clipboard = SimpleNamespace(set_content=lambda prov: clips.append(prov))
    display = SimpleNamespace(get_clipboard=lambda: clipboard)
    root = SimpleNamespace(get_display=lambda: display)

    on_copy = _extract_method(ic, "InvoiceCard", "_on_copy")
    card = SimpleNamespace(
        get_root=lambda: root, invoice_str=V10M, window_ref=FakeWindow()
    )
    on_copy(card)
    assert len(clips) == 1
    assert "Invoice copied" in toast_recorder


def test_on_qr_presents_qr_dialog():
    presented = []

    class SpyQR:
        def __init__(self, invoice_str):
            self.invoice_str = invoice_str

        def present(self):
            presented.append(self.invoice_str)

    on_qr = _extract_method(ic, "InvoiceCard", "_on_qr", {"InvoiceQRDialog": SpyQR})
    card = SimpleNamespace(invoice_str=V10M)
    on_qr(card)
    assert presented == [V10M]


# --- confirm gate behavior --------------------------------------------------------


def test_cancel_never_pays(sync_pay_env):
    backend = FakeBackend()
    mw = FakeWindow(backend=backend)
    done = []
    ic.start_pay_invoice(
        mw, V10M, decode_invoice(FUTURE25M), on_done=lambda: done.append(1)
    )
    assert SpyDialog.built.presented is True
    assert backend.calls == []  # sheet open, nothing sent
    SpyDialog.built.on_answer(False)
    assert backend.calls == []
    assert done == [1]


def test_confirm_pays_once_with_invoice_amount(sync_pay_env):
    backend = FakeBackend()
    mw = FakeWindow(backend=backend)
    confirmed = []
    ic.start_pay_invoice(
        mw,
        FUTURE25M,
        decode_invoice(FUTURE25M),
        on_confirmed=lambda: confirmed.append(1),
    )
    SpyDialog.built.on_answer(True)
    assert backend.calls == [(FUTURE25M, 2_500_000_000)]
    assert confirmed == [1]
    assert "Invoice paid ✓" in sync_pay_env


def test_confirm_race_expired_at_pay_hop_never_pays(sync_pay_env):
    backend = FakeBackend()
    mw = FakeWindow(backend=backend)
    decoded = decode_invoice(FUTURE25M)
    # gate passes, then the invoice expires while the sheet is open:
    # gate -> finish (toast) -> on_answer re-check (skip pay)
    seq = iter([False, True, True])

    def ic_is_expired(d):
        return next(seq)

    import gnostr.ui.invoice_card as _ic_mod

    # patch the name the module actually calls
    real = _ic_mod.is_expired
    _ic_mod.is_expired = ic_is_expired
    try:
        ic.start_pay_invoice(mw, V10M, decoded)
        SpyDialog.built.on_answer(True)
    finally:
        _ic_mod.is_expired = real
    assert backend.calls == []
    assert "Invoice expired — it was not paid" in sync_pay_env


def test_already_paid_result_toasts(sync_pay_env):
    backend = FakeBackend(result={"already_paid": True})
    mw = FakeWindow(backend=backend)
    ic.start_pay_invoice(mw, FUTURE25M, decode_invoice(FUTURE25M))
    SpyDialog.built.on_answer(True)
    assert any("already paid" in t for t in sync_pay_env)


def test_error_copy_maps_wallet_errors(sync_pay_env):
    from gnostr.wallet.backend import InsufficientBalanceError

    backend = FakeBackend(error=InsufficientBalanceError("empty"))
    mw = FakeWindow(backend=backend)
    ic.start_pay_invoice(mw, FUTURE25M, decode_invoice(FUTURE25M))
    SpyDialog.built.on_answer(True)
    assert "Your wallet balance is too low for this invoice" in sync_pay_env


def test_expired_invoice_never_reaches_dialog(sync_pay_env):
    backend = FakeBackend()
    mw = FakeWindow(backend=backend)
    done = []
    ic.start_pay_invoice(mw, V10M, decode_invoice(V10M), on_done=lambda: done.append(1))
    assert "Invoice expired" in sync_pay_env
    assert SpyDialog.built is None or not SpyDialog.built.presented
    assert backend.calls == []
    assert done == [1]


def test_logged_out_gate(sync_pay_env):
    mw = FakeWindow(backend=FakeBackend(), logged_in=False)
    done = []
    ic.start_pay_invoice(mw, V10M, decode_invoice(V10M), on_done=lambda: done.append(1))
    assert "Log in to pay invoices" in sync_pay_env
    assert done == [1]


def test_no_backend_toasts(sync_pay_env, monkeypatch):
    from gnostr import key_manager

    monkeypatch.setattr(
        key_manager, "run_off_main", lambda fn, cb: cb(fn()), raising=False
    )
    monkeypatch.setattr(ic, "wallet_backend_for", lambda mw: None)
    mw = FakeWindow(backend=None)
    done = []
    ic.start_pay_invoice(
        mw, V10M, decode_invoice(FUTURE25M), on_done=lambda: done.append(1)
    )
    assert any(t.startswith("No wallet connected") for t in sync_pay_env)
    assert done == [1]


def test_quota_soft_gate_blocks_wallet(sync_pay_env, monkeypatch):
    from gnostr.wallet.backend import QuotaExceededError

    def raiser(*a, **k):
        raise QuotaExceededError("over")

    monkeypatch.setattr(ic.wallet_budget, "check_budget", raiser)
    monkeypatch.setattr(ic.wallet_budget, "monthly_budget_sats", lambda: 100_000)
    quota_toasts = []
    monkeypatch.setattr(ic, "_quota_toast", lambda mw: quota_toasts.append(1))
    backend = FakeBackend()
    mw = FakeWindow(backend=backend, db=object())
    ic.start_pay_invoice(mw, FUTURE25M, decode_invoice(FUTURE25M))
    SpyDialog.built.on_answer(True)
    assert backend.calls == []
    assert quota_toasts == [1]


# --- confirm sheet amount entry (no-amount invoices) ------------------------------


class FakeEntry:
    def __init__(self, text):
        self._text = text

    def get_text(self):
        return self._text


def _answer_self(entry_text, toast_recorder):
    answered = []
    closed = []
    self = SimpleNamespace(
        _answered=False,
        amount_entry=FakeEntry(entry_text) if entry_text is not None else None,
        window_ref=FakeWindow(),
        on_answer=answered.append,
        close=lambda: closed.append(1),
        confirmed_amount_msat=0,
    )
    return self, answered, closed


def test_answer_rejects_bad_amount_stays_open(toast_recorder):
    _answer = _extract_method(ic, "InvoiceConfirmDialog", "_answer")
    self, answered, closed = _answer_self("abc", toast_recorder)
    _answer(self, True)
    assert answered == [] and closed == [] and self._answered is False
    assert "Enter an amount in sats first" in toast_recorder


def test_answer_accepts_amount_with_comma(toast_recorder):
    _answer = _extract_method(ic, "InvoiceConfirmDialog", "_answer")
    self, answered, closed = _answer_self("1,500", toast_recorder)
    _answer(self, True)
    assert self.confirmed_amount_msat == 1_500_000
    assert answered == [True] and closed == [1]
    _answer(self, True)  # exactly one answer
    assert answered == [True]


def test_answer_cancel_needs_no_amount(toast_recorder):
    _answer = _extract_method(ic, "InvoiceConfirmDialog", "_answer")
    self, answered, closed = _answer_self("", toast_recorder)
    _answer(self, False)
    assert answered == [False] and closed == [1]


# --- hard-rule source pins -----------------------------------------------------------


def _pay_invoice_call_sites(path):
    """[enclosing function stack] for every `X.pay_invoice(...)` call."""
    tree = ast.parse(path.read_text())
    sites = []

    class V(ast.NodeVisitor):
        stack = []

        def visit_FunctionDef(self, node):
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        def visit_Call(self, node):
            if isinstance(node.func, ast.Attribute) and node.func.attr == "pay_invoice":
                sites.append(tuple(self.stack))
            self.generic_visit(node)

    V().visit(tree)
    return sites


def test_single_pay_call_site_in_invoice_card():
    # The one call lives in the worker thread nested inside _do_pay.
    sites = _pay_invoice_call_sites(SRC / "ui" / "invoice_card.py")
    assert sites == [("_do_pay", "worker")], sites


def test_renderer_never_calls_wallet():
    assert _pay_invoice_call_sites(SRC / "renderer.py") == []


def test_no_print_in_invoice_card():
    # no invoice/payment material may leak to stdout logs
    assert "print(" not in (SRC / "ui" / "invoice_card.py").read_text()


def test_meson_registers_invoice_card():
    assert "'invoice_card.py'" in (SRC / "ui" / "meson.build").read_text()


def test_renderer_hook_wired():
    src = (SRC / "renderer.py").read_text()
    assert "BOLT11_RE.finditer" in src
    assert "_add_invoice_card" in src
    assert "except Bolt11Error" in src  # decode guard present
