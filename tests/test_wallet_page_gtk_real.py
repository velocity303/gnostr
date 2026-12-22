#!/usr/bin/env python3
"""Tier-2 real-GTK harness: WalletPage (LN-WALLET, t_7ba0c4b5).

Builds the REAL WalletPage (stub-package importlib trick — no package
__init__, no GResource) under a real Gtk.Application and proves, with
real GTK4/Adw objects:

  B1 no NWC URI stored -> onboarding page renders (what NWC is + CTA)
  B2 URI stored -> connected panel: balance renders, sub-label shows
     relay host + truncated wallet pubkey, NEVER the secret
  B3 Review tap presents the confirm sheet BEFORE any wallet call
     (HARD RULE, live objects)
  B4 dismiss (close) == cancel: zero wallet calls
  B5 confirmed tap dispatches exactly one pay_invoice with the invoice
     amount (fake backend raises — no real payment ever happens) and the
     mapped error toast reaches the window; balance refresh fires after
  B6 QR-from-file decode output goes through the same confirm gate

Self-skip exit 77 when gi/GTK4/Adw/display is absent.

Screenshots (PR evidence): with GNOSTR_SHOTS_DIR set, marker protocol
step-N / ack-N as in tests/test_invoice_card_gtk_real.py; driver is
tools/wallet_evidence.sh.

Run standalone:  xvfb-run python3 tests/test_wallet_page_gtk_real.py
With frames:     tools/wallet_evidence.sh <out-dir>
"""

import os
import sys
import types
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "gnostr"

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


# --- stub-package namespace: real leaf modules, no package __init__ ---------
def _pkg(name, directory):
    mod = types.ModuleType(name)
    mod.__path__ = [str(directory)]
    sys.modules[name] = mod
    return mod


_pkg("gnostr", SRC)
zaps = _pkg("gnostr.zaps", SRC / "zaps")
_pkg("gnostr.wallet", SRC / "wallet")
_pkg("gnostr.ui", SRC / "ui")

# keyring seam: scripted URI, synchronous off-main stand-in.
URI_SCRIPT = {"uri": None}


class NWCUriManager:
    @staticmethod
    def load_uri():
        return URI_SCRIPT["uri"]


_km = types.ModuleType("gnostr.key_manager")
_km.NWCUriManager = NWCUriManager
_km.run_off_main = lambda fn, cb: cb(fn())
sys.modules["gnostr.key_manager"] = _km

_zaps_ui = types.ModuleType("gnostr.zaps.ui")
_zaps_ui.wallet_backend_for = lambda mw: getattr(mw, "_zap_backend", None)
_zaps_ui._quota_toast = lambda mw: None
sys.modules["gnostr.zaps.ui"] = _zaps_ui
zaps.ui = _zaps_ui

# budget seam: the HOST-installed gschema predates wallet-camera-qr and a
# missing key aborts GSettings (g_error). The flatpak always ships the
# matching compiled schema; the harness stands in with defaults.
_bud = types.ModuleType("gnostr.wallet.budget")
_bud.wallet_get = lambda key, fallback=None: fallback
_bud.wallet_set = lambda key, value: None
_bud.monthly_budget_sats = lambda settings=None: 0
_bud.month_spent_sats = lambda db, month=None: 0
_bud.check_budget = lambda db, sats, budget: None
sys.modules["gnostr.wallet.budget"] = _bud

import importlib  # noqa: E402

bolt11 = importlib.import_module("gnostr.zaps.bolt11")
ic = importlib.import_module("gnostr.ui.invoice_card")
wp = importlib.import_module("gnostr.ui.wallet_page")

NWC_URI = (
    "nostr+walletconnect://"
    + "b" * 64
    + "?relay=wss%3A%2F%2Frelay.test%2Fws&secret="
    + "c" * 64
)
# Future-dated 25m vector (same fixture as the invoice-card harness).
FUTURE25M = (
    "lnbc25m1p70xwfzpp5qqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqyp"
    "qdpl2pkx2ctnv5sxxmmwwd5kgetjypeh2ursdae8g6twvus8g6rfwvs8qun0dfjkxaqn"
    "p4q0n326hr8v9zprg8gsvezcch06gfaqqhde2aj730yg0durunfhv66sp5zyg3zyg3zy"
    "g3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zygs9qrsgqsp5zyg3zyg3zyg3zyg3z"
    "yg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zygsp5cfzp9ugllvk03rltd6hvndxj26ux6gc"
    "xc5azyxk060rj9tzghct5zvjlps76gx8wpq5yuu79688k8gnm2c0al6v608s96l0xzrr"
    "lqqwnzxmu"
)

SHOTS = os.environ.get("GNOSTR_SHOTS_DIR")
RESULTS = []


def check(name, ok):
    RESULTS.append((name, bool(ok)))
    print(f"{'PASS' if ok else 'FAIL'} {name}")
    return ok


class RecordingBackend:
    """Records dispatch; never reaches a wallet. Optional canned error."""

    def __init__(self, error=None):
        self.calls = []
        self.error = error
        self.balance_calls = 0
        self.listeners = []
        self._uri = NWC_URI
        self._info = {"lud16": "sat@pos.test"}

    def get_balance(self):
        self.balance_calls += 1
        return {"balance_msat": 42_000_000}

    def pay_invoice(self, bolt11_str, amount_msat=None):
        self.calls.append((bolt11_str, amount_msat))
        if self.error:
            raise self.error
        return {"preimage": "", "fees_paid_msat": 0}

    def add_status_listener(self, cb):
        self.listeners.append(cb)

    def remove_status_listener(self, cb):
        if cb in self.listeners:
            self.listeners.remove(cb)

    def close(self):
        pass


class FakeWindow:
    """MainWindow stand-in: real ToastOverlay for visible toasts + recording."""

    def __init__(self, backend):
        self.pub_key = "a" * 64
        self.db = None
        self._zap_backend = backend
        self.toast_titles = []
        self.overlay = Adw.ToastOverlay()

    def add_toast(self, toast):
        self.toast_titles.append(toast.get_title())
        try:
            self.overlay.add_toast(toast)
        except Exception:
            pass


sheet_instances = []


class RecordingConfirm(ic.InvoiceConfirmDialog):
    def __init__(self, *a):
        super().__init__(*a)
        sheet_instances.append(self)


def _find_label(widget, needle):
    """Depth-first search for a Gtk.Label whose text contains needle."""
    if isinstance(widget, Gtk.Label) and needle in (widget.get_text() or ""):
        return widget
    child = widget.get_first_child()
    while child is not None:
        hit = _find_label(child, needle)
        if hit is not None:
            return hit
        child = child.get_next_sibling()
    return None


class HarnessApp(Adw.Application):
    def __init__(self, backend):
        super().__init__(application_id="tech.livingonlinux.gnostr.walletharness")
        self.backend = backend
        self.window = None

    def do_activate(self):
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        self.window = Adw.ApplicationWindow(application=self)
        self.window.set_title("gnostr — wallet (LN-WALLET evidence)")
        self.window.set_default_size(1100, 760)
        self.win_backend = FakeWindow(self.backend)
        clamp = Adw.Clamp()
        clamp.set_maximum_size(720)
        clamp.set_margin_top(24)
        clamp.set_margin_bottom(24)
        clamp.set_margin_start(16)
        clamp.set_margin_end(16)
        self.page = wp.WalletPage(self.win_backend)
        clamp.set_child(self.page)
        self.win_backend.overlay.set_child(clamp)
        self.window.set_content(self.win_backend.overlay)
        self.window.present()
        self.window.maximize()
        GLib.timeout_add(700, self._step_onboarding)
        return True

    # --- marker protocol for screenshots ------------------------------------
    def _capture(self, n, then):
        open(os.path.join(SHOTS, f"step-{n}"), "w").write("ready")
        ack = os.path.join(SHOTS, f"ack-{n}")

        def poll():
            if os.path.exists(ack):
                then()
                return False
            return True

        GLib.timeout_add(100, poll)

    def _step_onboarding(self):
        # B1: no URI stored -> onboarding copy + CTA.
        ok = (
            _find_label(self.page, "Connect a Lightning wallet") is not None
            and _find_label(self.page, "Add connection string") is not None
        )
        check("B1 onboarding renders without NWC (copy + CTA)", ok)
        if SHOTS:
            self._capture(1, self._step_connected)
        else:
            self._step_connected()
        return False

    def _step_connected(self):
        # B2: URI appears -> connected panel + balance + redaction.
        URI_SCRIPT["uri"] = NWC_URI
        self.page._on_uri_loaded(NWC_URI)
        bal = self.page.balance_label.get_text()
        sub = self.page.balance_sub_label.get_text()
        check(
            "B2 balance renders + sub-label redacts secret",
            bal == "42,000 sats"
            and "relay.test" in sub
            and "c" * 64 not in sub
            and "b" * 64 not in sub,
        )
        if SHOTS:
            self._capture(2, self._open_confirm)
        else:
            self._open_confirm()
        return False

    def _open_confirm(self):
        # B3: Review tap -> confirm sheet presented, wallet untouched.
        # The dialog is constructed inside invoice_card (start_pay_invoice),
        # so the recording subclass must be patched there.
        ic.InvoiceConfirmDialog = RecordingConfirm
        self.page.invoice_row.set_text(FUTURE25M)
        self.page._on_review()
        if not check(
            "B3 confirm sheet presented, wallet untouched",
            len(sheet_instances) == 1 and self.backend.calls == [],
        ):
            self._fail()
            return False
        if SHOTS:
            GLib.timeout_add(600, lambda: (self._capture(3, self._cancel), False)[1])
        else:
            self._cancel()
        return False

    def _cancel(self):
        # B4: dismiss == cancel, zero wallet calls.
        sheet_instances[-1].close()
        GLib.timeout_add(
            400,
            lambda: (
                check(
                    "B4 dismiss=cancel: zero wallet calls",
                    self.backend.calls == [],
                )
                and self._confirm_pay(),
                False,
            )[1],
        )
        return False

    def _confirm_pay(self):
        # B5: confirmed tap -> exactly one dispatch with the amount; canned
        # error maps to a toast; balance refresh fires afterwards (§3.4a).
        from gnostr.wallet.backend import InsufficientBalanceError

        self.backend.error = InsufficientBalanceError("harness canned failure")
        self.page._on_review()
        dlg = sheet_instances[-1]
        dlg._answer(True)
        GLib.timeout_add(900, self._b5_check)
        return True

    def _b5_check(self):
        amount_msat = bolt11.decode_invoice(FUTURE25M)["amount_msat"]
        calls = self.backend.calls
        check(
            "B5 confirm dispatches exactly one pay_invoice with amount",
            len(calls) == 1 and calls[0] == (FUTURE25M, amount_msat),
        )
        check(
            "B5b error maps to actionable toast",
            "Your wallet balance is too low for this invoice"
            in self.win_backend.toast_titles,
        )
        check(
            "B5c balance refreshed after payment attempt",
            self.backend.balance_calls >= 2,
        )
        if SHOTS:
            self._capture(4, self._qr_gate)
        else:
            self._qr_gate()
        return False

    def _qr_gate(self):
        # B6: QR-from-image text goes through the same gate (no bypass).
        import tempfile

        import segno

        with tempfile.TemporaryDirectory() as td:
            png = Path(td) / "inv.png"
            segno.make(FUTURE25M).save(png, kind="png", scale=6)
            text = wp.decode_qr_file(str(png))
            before = len(sheet_instances)
            self.page.invoice_row.set_text("")
            self.page._handle_qr_text(text or "")
            check(
                "B6 QR-file decode re-enters the confirm gate",
                text == FUTURE25M and len(sheet_instances) == before + 1,
            )
        sheet_instances[-1].close()
        GLib.timeout_add(300, self._finish)
        return False

    def _finish(self):
        failed = [n for n, ok in RESULTS if not ok]
        print(f"HARNESS_CHECKS={len(RESULTS)} FAILED={failed}")
        self.quit()

    def _fail(self):
        print("HARNESS_FAILED early")
        self.quit()


def main():
    if not hasattr(Adw, "Dialog"):
        print("SKIP: Adw.Dialog absent (libadwaita <1.5)")
        sys.exit(77)
    backend = RecordingBackend()
    app = HarnessApp(backend)
    GLib.timeout_add_seconds(
        60, lambda: (print("WATCHDOG_TIMEOUT"), app.quit(), False)[2]
    )
    code = app.run(None)
    failed = [n for n, ok in RESULTS if not ok]
    if code != 0 or failed or len(RESULTS) < 8:
        print(f"HARNESS_FAIL rc={code} failed={failed} n={len(RESULTS)}")
        return 1
    print("HARNESS_OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
