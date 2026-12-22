"""LN-WALLET (t_7ba0c4b5, spec docs/specs/ln-wallet-ux-v1.md §7).

Tier-1 coverage for the Wallet page:
  T1  HARD RULE: payment only via the shipped confirm-gated path
  T2  zero new pay_invoice() call sites outside the pinned two files
  T3  invoice preflight: normalize -> regex guard -> decode -> expiry
  T4  balance rendering + failure degradation
  T5  budget meter math
  T6  QR decode round-trip (zxing-cpp) + camera stays gated off
  T7  onboarding <-> connected state machine
  T8  the NWC URI never reaches stdout/stderr/logs
  T9  backend cache teardown on save/remove

WalletPage subclasses Gtk.Box, which conftest mocks — behavior tests
either drive the module-level functions directly (they were made
module-level for exactly this) or ast-extract methods onto a recording
fake self (house pattern, cf. tests/test_bolt11_card.py).
"""

import ast
import io
from pathlib import Path
from types import SimpleNamespace

import pytest

from gnostr.ui import wallet_page as wp
from gnostr.ui.qr import decode_qr_bytes
from gnostr.zaps.bolt11 import decode_invoice

# Canonical BOLT-11 fixtures — single source of truth (tests/ has no
# __init__.py; pytest puts the tests dir on sys.path).
from test_bolt11_card import NOAMT, V10M

SRC = Path(wp.__file__)
REPO = SRC.parents[3]

NWC_URI = (
    "nostr+walletconnect://"
    + "b" * 64
    + "?relay=wss%3A%2F%2Frelay.test%2Fws&secret="
    + "c" * 64
)


def _extract(meth_name):
    """Exec one WalletPage method against a copy of the module globals."""
    tree = ast.parse(SRC.read_text())
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "WalletPage":
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef) and sub.name == meth_name:
                    sub.decorator_list = []
                    ns = dict(vars(wp))
                    exec(
                        compile(ast.Module(body=[sub], type_ignores=[]), "<x>", "exec"),
                        ns,
                    )
                    return ns[meth_name]
    raise AssertionError(f"WalletPage.{meth_name} not found")


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------


class FakeLabel:
    def __init__(self):
        self.texts = []
        self.markups = []
        self.tooltips = []
        self.visible = None

    def set_text(self, t):
        self.texts.append(t)

    def set_markup(self, m):
        self.markups.append(m)

    def set_tooltip_text(self, t):
        self.tooltips.append(t)

    def set_visible(self, v):
        self.visible = v

    @property
    def last(self):
        return self.texts[-1] if self.texts else None


class FakeEntry:
    def __init__(self, text=""):
        self._text = text

    def get_text(self):
        return self._text

    def set_text(self, t):
        self._text = t


class FakeBtn:
    def __init__(self):
        self.sensitive = True

    def set_sensitive(self, v):
        self.sensitive = v


class FakeBin:
    def __init__(self):
        self.children = []

    def set_child(self, w):
        self.children.append(w)


class FakeBanner:
    def __init__(self):
        self.revealed = None

    def set_revealed(self, v):
        self.revealed = v


class FakeBackend:
    def __init__(self, balance_error=None):
        self._uri = NWC_URI
        self._info = {"lud16": "sat@pos.test"}
        self.balance_error = balance_error
        self.listeners = []
        self.closed = False

    def get_balance(self):
        if self.balance_error:
            raise self.balance_error
        return {"balance_msat": 42_000_000}

    def add_status_listener(self, cb):
        self.listeners.append(cb)

    def remove_status_listener(self, cb):
        self.listeners.remove(cb)

    def close(self):
        self.closed = True


def make_page(backend=None, built_main=True):
    """Recording fake self carrying every attr the extracted methods touch."""
    page = SimpleNamespace()
    page.mw = SimpleNamespace(pub_key="a" * 64, db=None, client=None)
    page._uri_state = NWC_URI if backend else None
    page._refresh_inflight = False
    page._first_balance_ok = False
    page._status_cb = None
    page._status_backend = None
    page._built_main = built_main
    page._bin = FakeBin()
    page.refresh_btn = FakeBtn()
    page.review_btn = FakeBtn()
    page.qr_clip_btn = FakeBtn()
    page.qr_file_btn = FakeBtn()
    page.balance_label = FakeLabel()
    page.balance_sub_label = FakeLabel()
    page.budget_bar = SimpleNamespace(set_fraction=lambda f: None)
    page.budget_label = FakeLabel()
    page.status_dot = FakeLabel()
    page.banner = FakeBanner()
    page.invoice_row = FakeEntry()
    page.toasts = []
    page.shows = []
    page.refreshes = 0
    page._show_main = lambda: page.shows.append("main")
    page._build_onboarding = lambda: "onboarding"

    def _bump_refresh():
        page.refreshes += 1

    page._refresh_balance = _bump_refresh
    page._set_pay_sensitive = lambda s: page.sens.append(s)
    page.sens = []
    page._update_sub_label = lambda b: None
    page._attach_status_listener = lambda b: None
    page._update_budget = lambda: None
    page._set_dot = lambda ok: None
    page._pay_started = lambda: page.shows.append("started")
    page._pay_finished = lambda: page.shows.append("finished")
    return page


@pytest.fixture
def not_expired(monkeypatch):
    """The canonical vectors are historic; the expiry gate is covered
    separately with the real clock."""
    monkeypatch.setattr(wp, "is_expired", lambda d: False)


@pytest.fixture
def pay_spy(monkeypatch):
    """Record start_pay_invoice calls + toasts at the wallet_page seam."""
    calls = []
    toasts = []
    monkeypatch.setattr(
        wp,
        "start_pay_invoice",
        lambda mw, s, d, on_confirmed=None, on_done=None: calls.append(
            (s, d, on_confirmed, on_done)
        ),
    )
    monkeypatch.setattr(wp, "_toast", lambda mw, title: toasts.append(title))
    return SimpleNamespace(calls=calls, toasts=toasts)


MW = SimpleNamespace(pub_key="a" * 64, db=None)


# ---------------------------------------------------------------------------
# T1 + T3 — preflight gate (HARD RULE surface)
# ---------------------------------------------------------------------------


def test_normalize_strips_prefix_and_whitespace():
    assert wp.normalize_invoice("  lightning:lnbc1abc \n") == "lnbc1abc"
    assert wp.normalize_invoice("LIGHTNING:lnbc1abc") == "lnbc1abc"
    assert wp.normalize_invoice(None) == ""


def test_valid_invoice_reaches_confirm_path_once(pay_spy, not_expired):
    got = wp.run_pay_preflight(MW, f"pay this: {V10M} thanks")
    assert got == V10M
    assert len(pay_spy.calls) == 1
    invoice_str, decoded, on_confirmed, on_done = pay_spy.calls[0]
    assert invoice_str == V10M
    assert decoded == decode_invoice(V10M)  # passthrough, untouched
    assert on_confirmed is None and on_done is None  # passthrough contract


def test_garbage_never_reaches_confirm_path(pay_spy):
    assert wp.run_pay_preflight(MW, "hello world") is None
    assert pay_spy.calls == []
    assert any("Lightning invoice" in t for t in pay_spy.toasts)


def test_undecodable_never_reaches_confirm_path(pay_spy):
    # Regex-shaped but signature-invalid: guard must toast, not pay.
    assert wp.run_pay_preflight(MW, "lnbc1qqqqqqqqqqqqqq") is None
    assert pay_spy.calls == []


def test_expired_never_reaches_confirm_path(pay_spy):
    """V10M is historic — the real clock must reject it."""
    assert wp.run_pay_preflight(MW, V10M) is None
    assert pay_spy.calls == []
    assert any("expired" in t.lower() for t in pay_spy.toasts)


def test_zero_amount_invoice_still_gated_by_shipped_sheet(pay_spy, not_expired):
    """0-sat invoices go to start_pay_invoice (amount entry lives there);
    nothing pays before the sheet's accepted response."""
    assert wp.run_pay_preflight(MW, NOAMT) == NOAMT
    assert len(pay_spy.calls) == 1


def test_pay_started_only_from_confirmed_callback():
    """_pay_started (disables payment buttons) is wired ONLY as
    on_confirmed — the callback the shipped sheet fires after an explicit
    accept. Structural pin: _on_review passes it as on_confirmed kwarg."""
    src = SRC.read_text()
    assert "on_confirmed=self._pay_started" in src
    assert "on_done=self._pay_finished" in src


def test_pay_finished_reenables_and_refreshes():
    page = make_page()
    _extract("_pay_finished")(page)
    assert page.refreshes == 1  # §3.4a balance-after-payment refresh


# ---------------------------------------------------------------------------
# T2 — zero new pay_invoice() call sites
# ---------------------------------------------------------------------------


def test_pay_invoice_call_sites_are_only_the_pinned_two():
    """spec §7 T2: exactly {ui/invoice_card.py, zaps/send.py} call
    .pay_invoice( anywhere under src/gnostr."""
    allowed = {"ui/invoice_card.py", "zaps/send.py"}
    found = set()
    for py in (REPO / "src" / "gnostr").rglob("*.py"):
        tree = ast.parse(py.read_text())
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "pay_invoice"
            ):
                found.add(str(py.relative_to(REPO / "src" / "gnostr")))
    assert found == allowed


def test_wallet_page_contains_no_pay_invoice_call():
    # ".pay_invoice(" (the method call) must not appear; start_pay_invoice
    # (the gate) is allowed and required.
    assert ".pay_invoice(" not in SRC.read_text()
    assert "start_pay_invoice" in SRC.read_text()


# ---------------------------------------------------------------------------
# T4 — balance
# ---------------------------------------------------------------------------


def test_balance_label_format():
    assert wp.balance_label_text(125_000_000) == "125,000 sats"
    assert wp.balance_label_text(0) == "0 sats"
    assert wp.balance_label_text(999) == "0 sats"  # floors sub-sat msat


def test_on_balance_success_renders():
    page = make_page(backend=FakeBackend())
    _extract("_on_balance")(
        page, {"ok": True, "balance_msat": 42_000_000, "backend": FakeBackend()}
    )
    assert page.balance_label.last == "42,000 sats"
    assert page.banner.revealed is False
    assert page.refresh_btn.sensitive is True
    assert page._first_balance_ok is True


def test_on_balance_error_degrades():
    page = make_page(backend=FakeBackend())
    _extract("_on_balance")(page, {"ok": False, "error": "relay down"})
    assert page.balance_label.last == "unavailable"
    assert "relay down" in page.balance_label.tooltips
    assert page.banner.revealed is True
    assert page.refresh_btn.sensitive is True  # retry stays possible


def test_on_balance_none_degrades():
    page = make_page(backend=FakeBackend())
    _extract("_on_balance")(page, None)
    assert page.balance_label.last == "unavailable"


def test_sub_label_redacts_secret_and_truncates_pubkey():
    page = make_page()
    _extract("_update_sub_label")(page, FakeBackend())
    text = page.balance_sub_label.last
    assert "relay.test" in text
    assert "b" * 64 not in text
    assert "c" * 64 not in text  # the secret never appears
    assert "sat@pos.test" in text


# ---------------------------------------------------------------------------
# T5 — budget meter
# ---------------------------------------------------------------------------


def test_budget_fraction():
    assert wp.budget_fraction(0, 0) == 0.0
    assert wp.budget_fraction(50_000, 100_000) == 0.5
    assert wp.budget_fraction(150_000, 100_000) == 1.0


def test_budget_label_text():
    assert wp.budget_label_text(250, 1000) == "Spent 250 of 1,000 sats"


# ---------------------------------------------------------------------------
# T6 — QR decode (zxing-cpp) + camera gate
# ---------------------------------------------------------------------------


def test_qr_roundtrip_zxing():
    pytest.importorskip("zxingcpp")
    pytest.importorskip("PIL")
    import segno

    buf = io.BytesIO()
    segno.make(V10M).save(buf, kind="png", scale=6)
    assert decode_qr_bytes(buf.getvalue()) == V10M


def test_qr_garbage_returns_none():
    assert decode_qr_bytes(b"not an image at all") is None


def test_camera_stack_not_imported():
    """§6.4: no camera stack may be imported until phone verification."""
    for path in (SRC, REPO / "src" / "gnostr" / "ui" / "qr.py"):
        src = path.read_text()
        for banned in ("Gtk.Camera", "Gst.", "libcamera", "import cv2"):
            assert banned not in src, f"{path.name}: {banned}"


def test_camera_button_hidden_by_default(monkeypatch):
    import gnostr.wallet.budget as budget_mod

    monkeypatch.setattr(budget_mod, "_settings", lambda: None)
    assert wp.camera_qr_enabled() is False


def test_camera_button_shown_when_gsettings_true(monkeypatch):
    import gnostr.wallet.budget as budget_mod

    fake = SimpleNamespace(get_boolean=lambda k: True)
    monkeypatch.setattr(budget_mod, "_settings", lambda: fake)
    assert wp.camera_qr_enabled() is True


def test_qr_text_goes_through_full_preflight(pay_spy, not_expired):
    """§6.2: decoded QR text is untrusted — same gate as paste."""
    page = make_page()
    _extract("_handle_qr_text")(page, V10M)
    assert page.invoice_row.get_text() == V10M
    assert len(pay_spy.calls) == 1
    _, _, on_confirmed, on_done = pay_spy.calls[0]
    assert on_confirmed is page._pay_started  # disable only on accept
    assert on_done is page._pay_finished  # refresh after either outcome
    page2 = make_page()
    _extract("_handle_qr_text")(page2, "totally not an invoice")
    assert len(pay_spy.calls) == 1  # no new call
    assert page2.invoice_row.get_text() == ""


# ---------------------------------------------------------------------------
# T7 — onboarding <-> connected state machine
# ---------------------------------------------------------------------------


def test_no_uri_shows_onboarding():
    page = make_page(backend=None)
    _extract("_on_uri_loaded")(page, None)
    assert page._bin.children[-1] == "onboarding"
    assert page.refreshes == 0


def test_uri_shows_main_and_refreshes():
    page = make_page(backend=FakeBackend())
    page._bin.children.clear()
    _extract("_on_uri_loaded")(page, NWC_URI)
    assert page.shows == ["main"]
    assert page.refreshes == 1


def test_status_listener_attached_once():
    backend = FakeBackend()
    page = make_page(backend=backend)
    _extract("_attach_status_listener")(page, backend)
    _extract("_attach_status_listener")(page, backend)  # idempotent
    assert len(backend.listeners) == 1


def test_status_disconnect_reveals_banner():
    page = make_page(backend=FakeBackend())
    _extract("_on_status")(page, False)
    assert page.banner.revealed is True


def test_onboarding_cta_opens_wallet_settings_page():
    """§4: the CTA routes into Settings on the wallet page."""
    src = SRC.read_text()
    assert "win.set_visible_page(win.wallet_page)" in src


# ---------------------------------------------------------------------------
# T8 — the URI never reaches any log sink
# ---------------------------------------------------------------------------


def test_no_print_or_logging_in_wallet_or_qr_modules():
    for path in (SRC, REPO / "src" / "gnostr" / "ui" / "qr.py"):
        src = path.read_text()
        assert "print(" not in src, path.name
        assert "import logging" not in src, path.name


def test_secret_never_printed_end_to_end(capsys, monkeypatch, not_expired):
    """Drive the secret-adjacent paths with a live URI; stdout+stderr stay
    empty (spec §7 T8)."""
    monkeypatch.setattr(wp, "start_pay_invoice", lambda *a, **k: None)
    monkeypatch.setattr(wp, "_toast", lambda *a: None)
    backend = FakeBackend()
    page = make_page(backend=backend)
    _extract("_update_sub_label")(page, backend)
    _extract("_on_balance")(
        page, {"ok": True, "balance_msat": 42_000_000, "backend": backend}
    )
    wp.run_pay_preflight(MW, V10M)
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""
    assert "c" * 64 not in captured.out + captured.err


# ---------------------------------------------------------------------------
# T9 — backend cache teardown (spec §1.4)
# ---------------------------------------------------------------------------


def test_teardown_drops_cached_backend():
    from gnostr.dialogs import _teardown_zap_backend

    backend = FakeBackend()
    win = SimpleNamespace(_zap_backend=backend)
    _teardown_zap_backend(win)
    assert backend.closed is True
    assert win._zap_backend is None


def test_teardown_tolerates_no_backend():
    from gnostr.dialogs import _teardown_zap_backend

    _teardown_zap_backend(SimpleNamespace())  # must not raise


def test_save_and_remove_paths_call_teardown():
    src = (REPO / "src" / "gnostr" / "dialogs.py").read_text()
    assert "_teardown_zap_backend(self.parent_window)" in src


# ---------------------------------------------------------------------------
# wiring pins
# ---------------------------------------------------------------------------


def test_sidebar_has_wallet_row():
    src = (REPO / "src" / "gnostr" / "ui" / "sidebar.py").read_text()
    assert '"wallet"' in src and "Wallet" in src


def test_main_routes_wallet_without_login_gate():
    src = (REPO / "src" / "gnostr" / "main.py").read_text()
    assert 'r_id == "wallet"' in src
    assert "def show_wallet" in src


def test_gschema_has_camera_gate():
    xml = (REPO / "data" / "tech.livingonlinux.gnostr.gschema.xml").read_text()
    assert 'name="wallet-camera-qr"' in xml
    assert "<default>false</default>" in xml
