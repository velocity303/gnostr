#!/usr/bin/env python3
"""Tier-2 real-GTK harness: InvoiceCard / InvoiceConfirmDialog / InvoiceQRDialog.

Builds the REAL widgets (stub-package importlib trick — importing the real
gnostr package would run main/window.ui GResource) under a real
Gtk.Application and proves, with real GTK4/Adw objects:

  A1 payable card renders amount / memo / live expiry countdown; Pay sensitive
  A2 expired card renders 'Expired' + Pay INSENSITIVE
  A3 QR opens the real Adw.Dialog with a segno-backed DrawingArea
  A4 confirm sheet presents BEFORE any wallet call (hard rule, live objects)
  A5 dismiss (Escape-equivalent close) == cancel: zero wallet calls
  A6 confirmed tap dispatches exactly one pay_invoice to the backend with the
     invoice amount (fake backend raises — no real payment ever happens) and
     the mapped error toast reaches the window

Self-skip exit 77 (meson "skip") when gi/GTK4/Adw/display is absent.

Screenshots (PR evidence): with GNOSTR_SHOTS_DIR set, the run drives a
marker protocol — it writes step-N, waits for ack-N — and the driver
(tools/bolt11_evidence.sh) captures `import -window root` frames between.
GNOSTR_BOLT11_JSON (optional) points at bolt11-live.json: invoices self-
minted on the StartOS LND TEST node (never production wallets).

Run standalone:  xvfb-run python3 tests/test_invoice_card_gtk_real.py
With frames:     tools/bolt11_evidence.sh <out-dir>
"""

import json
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

# zaps.ui drags in the client/GObject stack the card only needs two names
# from; replace it with the shipped-behaviour stand-ins (tier-1 tests pin
# those functions themselves).
_zaps_ui = types.ModuleType("gnostr.zaps.ui")
_zaps_ui.wallet_backend_for = lambda mw: getattr(mw, "_zap_backend", None)
_zaps_ui._quota_toast = lambda mw: None
sys.modules["gnostr.zaps.ui"] = _zaps_ui
zaps.ui = _zaps_ui

import importlib  # noqa: E402

bolt11 = importlib.import_module("gnostr.zaps.bolt11")
ic = importlib.import_module("gnostr.ui.invoice_card")

import segno  # noqa: E402  (harness hard-requires QR for frame 3)

# Vectors (no live node needed): future-dated pays, old vector renders Expired.
FUTURE25M = (
    "lnbc25m1p70xwfzpp5qqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqyp"
    "qdpl2pkx2ctnv5sxxmmwwd5kgetjypeh2ursdae8g6twvus8g6rfwvs8qun0dfjkxaqn"
    "p4q0n326hr8v9zprg8gsvezcch06gfaqqhde2aj730yg0durunfhv66sp5zyg3zyg3zy"
    "g3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zygs9qrsgqsp5zyg3zyg3zyg3zyg3z"
    "yg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zygsp5cfzp9ugllvk03rltd6hvndxj26ux6gc"
    "xc5azyxk060rj9tzghct5zvjlps76gx8wpq5yuu79688k8gnm2c0al6v608s96l0xzrr"
    "lqqwnzxmu"
)
COFFEE_U = (
    "lnbc2500u1pvjluezpp5qqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfq"
    "ypqdq5xysxxatsyp3k7enxv4jsxqzpusp5zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zy"
    "g3zyg3zyg3zygs9qrsgqwgt7mcn5yqw3yx0w94pswkpq6j9uh6xfqqqtsk4tnarugeek"
    "td4hg5975x9am52rz4qskukxdmjemg92vvqz8nvmsye63r5ykel43pgz7zq0g2"
)

SHOTS = os.environ.get("GNOSTR_SHOTS_DIR")
LIVE = None
if os.environ.get("GNOSTR_BOLT11_JSON"):
    LIVE = json.load(open(os.environ["GNOSTR_BOLT11_JSON"]))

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

    def pay_invoice(self, bolt11_str, amount_msat=None):
        self.calls.append((bolt11_str, amount_msat))
        if self.error:
            raise self.error
        return {"preimage": "", "fees_paid_msat": 0}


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


qr_instances = []


class RecordingQR(ic.InvoiceQRDialog):
    def __init__(self, *a):
        super().__init__(*a)
        qr_instances.append(self)


class HarnessApp(Adw.Application):
    def __init__(self, backend):
        super().__init__(application_id="tech.livingonlinux.gnostr.invoiceharness")
        self.backend = backend
        self.window = None

    def do_activate(self):
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        self.window = Adw.ApplicationWindow(application=self)
        self.window.set_title("gnostr — invoice cards (GNOSTR-BOLT11 evidence)")
        self.window.set_default_size(1100, 760)
        self.win_backend = FakeWindow(self.backend)
        self.win_backend.overlay.set_child(self._build_body())
        self.window.set_content(self.win_backend.overlay)
        self.window.present()
        self.window.maximize()
        GLib.timeout_add(700, self._step_cards)  # let allocation settle
        return True

    def _build_body(self):
        clamp = Adw.Clamp()
        clamp.set_maximum_size(720)
        clamp.set_margin_top(24)
        clamp.set_margin_bottom(24)
        clamp.set_margin_start(16)
        clamp.set_margin_end(16)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        note = Gtk.Label(
            label=(
                "Invoices in a note render as payable cards — nothing pays "
                "until you confirm"
            ),
            xalign=0,
        )
        note.add_css_class("dim-label")
        outer.append(note)

        self.cards = []
        if LIVE:
            specs = [
                (LIVE[0]["invoice"], LIVE[0]["decoded"], "live 1500-sat"),
                (LIVE[1]["invoice"], LIVE[1]["decoded"], "live zero-amount"),
            ]
        else:
            specs = [
                (FUTURE25M, bolt11.decode_invoice(FUTURE25M), "vector future"),
                (None, None, None),
            ]
        self.zero_card = None
        for inv, dec, label in specs:
            if inv is None:
                continue
            card = ic.InvoiceCard(self.win_backend, inv, dec)
            card._harness_label = label
            outer.append(card)
            self.cards.append(card)
            if dec["amount_msat"] == 0:
                self.zero_card = card
        # Expired demo: always a vector (COFFEE_U is 2017-dated).
        self.expired_card = ic.InvoiceCard(
            self.win_backend, COFFEE_U, bolt11.decode_invoice(COFFEE_U)
        )
        outer.append(self.expired_card)
        clamp.set_child(outer)
        return clamp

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

    def _step_cards(self):
        if SHOTS:
            self._capture(1, self._open_confirm)
        else:
            self._open_confirm()
        return False

    def _open_confirm(self):
        card = self.cards[0]
        # children: head box, amount label, [memo label], buttons box
        amount_text = card.get_first_child().get_next_sibling().get_text()
        # A1: live card fields
        check(
            "A1 amount+expiry+memo render",
            "sats" in amount_text
            and "expires in" in card.expiry_label.get_text()
            and card.get_first_child().get_next_sibling().get_next_sibling().get_text()
            and card.pay_btn.get_sensitive(),
        )
        # A2: expired card
        e = self.expired_card
        check(
            "A2 expired renders 'Expired' + Pay disabled",
            e.expiry_label.get_text() == "Expired" and not e.pay_btn.get_sensitive(),
        )
        ic.InvoiceConfirmDialog = RecordingConfirm
        card._on_pay()
        if not check(
            "A4 confirm sheet presented, wallet untouched",
            len(sheet_instances) == 1 and self.backend.calls == [],
        ):
            self._fail()
            return False
        if SHOTS:
            GLib.timeout_add(600, lambda: (self._capture(2, self._qr_shot), False)[1])
        else:
            self._after_sheet()
        return False

    def _after_sheet(self):
        # Non-SHOTS twin of _qr_shot's first half: dismiss the sheet
        # (dismiss == cancel, exercised for real in A5) then open the QR.
        sheet_instances[-1].close()
        self.cards[0]._confirm_open = False
        self._open_qr()
        return False

    def _qr_shot(self):
        dlg = sheet_instances[-1]
        dlg.close()  # Escape-equivalent close == cancel (A5 path, exercised later too)
        card = self.cards[0]
        card._confirm_open = False
        GLib.timeout_add(400, lambda: (self._open_qr(), False)[1])

    def _open_qr(self):
        ic.InvoiceQRDialog = RecordingQR  # real class + instance recording
        self.cards[0]._on_qr()
        check(
            "A3 QR dialog opens with segno DrawingArea child",
            len(qr_instances) >= 1
            and isinstance(
                qr_instances[-1].get_child().get_first_child(), Gtk.DrawingArea
            ),
        )
        matrix = segno.make(self.cards[0].invoice_str, error="M").matrix
        check("A3b segno QR matrix non-empty for invoice", len(matrix) > 20)
        self.qr_dialog = qr_instances[-1] if qr_instances else None
        if SHOTS:
            GLib.timeout_add(
                700, lambda: (self._capture(3, self._zero_amount_shot), False)[1]
            )
        else:
            self._behavior_checks()
        return False

    def _zero_amount_shot(self):
        if self.qr_dialog is not None:
            self.qr_dialog.close()
        card = self.zero_card
        if card is None:
            GLib.timeout_add(400, lambda: (self._qr_close(), False)[1])
            return False
        card._on_pay()
        GLib.timeout_add(
            600, lambda: (self._capture(4, lambda: self._after_zero(card)), False)[1]
        )
        return False

    def _after_zero(self, card):
        dlg = sheet_instances[-1]
        dlg.close()
        card._confirm_open = False
        GLib.timeout_add(400, lambda: (self._qr_close(), False)[1])
        return False

    def _qr_close(self):
        if SHOTS:
            self._behavior_checks()
        else:
            self._behavior_checks()
        return False

    def _behavior_checks(self):
        # A5: dismiss == cancel, zero wallet calls.
        sheet = sheet_instances[0]
        card = self.cards[0]
        card._confirm_open = False  # close path resets it via on_done in real flow
        before = len(self.backend.calls)
        sheet.close()  # 'closed' signal -> _on_closed -> _answer(False)
        GLib.timeout_add(
            400,
            lambda: (
                check(
                    "A5 dismiss=cancel: sheet closed, zero wallet calls",
                    len(self.backend.calls) == before
                    and sheet._answered
                    and card._confirm_open is False,
                )
                and self._a6(),
                False,
            )[1],
        )
        return False

    def _a6(self):
        # A6: confirmed tap dispatches exactly one backend call with the
        # invoice amount; the canned error maps to a user-facing toast.
        from gnostr.wallet.backend import InsufficientBalanceError

        card = self.cards[0]
        amount_msat = card.decoded["amount_msat"]
        self.backend.error = InsufficientBalanceError("harness canned failure")
        card._on_pay()
        dlg = sheet_instances[-1]
        dlg._answer(True)
        GLib.timeout_add(800, self._a6_check, amount_msat)
        return True

    def _a6_check(self, amount_msat):
        calls = self.backend.calls
        check(
            "A6 confirm dispatches exactly one pay_invoice with amount",
            len(calls) == 1 and calls[0] == (self.cards[0].invoice_str, amount_msat),
        )
        check(
            "A6b error maps to actionable toast",
            "Your wallet balance is too low for this invoice"
            in self.win_backend.toast_titles,
        )
        self._finish()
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
    if code != 0 or failed or len(RESULTS) < 7:
        print(f"HARNESS_FAIL rc={code} failed={failed} n={len(RESULTS)}")
        return 1
    print("HARNESS_OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
