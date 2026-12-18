"""GNOSTR-BOLT11 — payable cards for pasted invoices.

When a post/thread contains a BOLT-11 invoice, the renderer replaces the
raw string with this card: amount, memo, expiry countdown, Copy / QR / Pay.
The card is DISPLAY-only.

HARD RULE (James standing policy, spec GNOSTR-BOLT11): a payment is NEVER
auto-initiated. The Pay button opens an explicit confirm sheet
(InvoiceConfirmDialog); the wallet call happens only in the confirmed
worker (_do_pay — the single pay_invoice() call site in this module,
pinned by tests/test_bolt11_card.py).

The pay path reuses the shipped NIP-47 layer end to end: the same lazy
NWC backend as the zap flow (zaps.ui.wallet_backend_for → NWCBackend),
backend.pay_invoice() with its guards (connection / capability /
budget ledger) and double-pay set, the monthly budget ledger and its
Settings action toast. One payment boundary, one budget ledger — no
second code path (bolt11.py decode + QR + confirm UX are the only new
parts).
"""

import threading
import time

import gi

gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gdk, GLib, Gtk

from gnostr.wallet import budget as wallet_budget
from gnostr.wallet.backend import QuotaExceededError
from gnostr.zaps.bolt11 import (
    expiry_deadline,
    is_expired,
)
from gnostr.zaps.ui import _quota_toast, wallet_backend_for

try:
    import segno
except ImportError:  # QR degrades to a dim note, never a crash
    segno = None

# Expiry countdown tick (spec: one GLib timeout per visible card). 30 s
# keeps the countdown honest without busy-waking the phone.
EXPIRY_TICK_S = 30


def format_sats(amount_msat):
    """Human amount for a card headline; whole sats use a thousands separator."""
    if not amount_msat:
        return "Any amount"
    if amount_msat % 1000 == 0:
        return f"{amount_msat // 1000:,} sats"
    return f"{amount_msat:,} msat"


def format_expiry(decoded, now=None):
    """Countdown text: 'expires in 23h 59m' / 'Expired' / 'no expiry info'."""
    deadline = expiry_deadline(decoded)
    if deadline is None:
        return "no expiry info"
    now = time.time() if now is None else now
    left = deadline - now
    if left <= 0:
        return "Expired"
    h, m, s = int(left // 3600), int((left % 3600) // 60), int(left % 60)
    if h:
        return f"expires in {h}h {m:02d}m"
    if m:
        return f"expires in {m}m"
    return f"expires in {s}s"


def _toast(window_ref, title):
    """MainWindow.add_toast takes an Adw.Toast (house signature)."""
    if window_ref is None or not hasattr(window_ref, "add_toast"):
        return
    try:
        window_ref.add_toast(Adw.Toast(title=title))
    except Exception:
        pass


def _pay_error_copy(exc):
    """Plain copy a non-technical user can act on for a failed payment."""
    from gnostr.wallet.backend import (
        InsufficientBalanceError,
        QuotaExceededError,
        WalletError,
        WalletTimeoutError,
    )

    if isinstance(exc, QuotaExceededError):
        return "Monthly budget reached — raise it in Settings → Wallet"
    if isinstance(exc, InsufficientBalanceError):
        return "Your wallet balance is too low for this invoice"
    if isinstance(exc, WalletTimeoutError):
        return "Wallet unreachable — check your NWC connection in Settings"
    if isinstance(exc, WalletError):
        return f"Payment failed: {exc}"
    return f"Payment failed: {exc}"


class InvoiceCard(Gtk.Box):
    """Inline payable card for one pasted BOLT-11 invoice (display-only)."""

    def __init__(self, window_ref, invoice_str, decoded):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.add_css_class("card")
        self.add_css_class("invoice-card")
        self.window_ref = window_ref
        self.invoice_str = invoice_str
        self.decoded = decoded
        # Hard-rule counters for tests: wallet calls happen ONLY after an
        # explicit confirm tap, so these stay 0 until on_confirmed fires.
        self.pay_confirms = 0
        self._confirm_open = False

        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title = Gtk.Label(label="⚡ Lightning invoice", xalign=0)
        title.add_css_class("caption-heading")
        self.expiry_label = Gtk.Label(xalign=1)
        self.expiry_label.add_css_class("dim-label")
        self.expiry_label.set_text(format_expiry(decoded))
        head.append(title)
        head.append(Gtk.Box())  # spring: pushes the expiry caption right
        head.append(self.expiry_label)
        self.append(head)

        amount = Gtk.Label(xalign=0)
        amount.add_css_class("heading")
        amount.set_markup(
            f"<b>{GLib.markup_escape_text(format_sats(decoded['amount_msat']))}</b>"
        )
        if decoded["amount_msat"]:
            amount.set_tooltip_text(f"exactly {decoded['amount_msat']} msat")
        self.append(amount)

        if decoded.get("description"):
            memo = Gtk.Label(label=decoded["description"], xalign=0)
            memo.set_wrap(True)
            memo.add_css_class("dim-label")
            memo.set_selectable(True)
            self.append(memo)

        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        copy_btn = Gtk.Button(label="Copy")
        copy_btn.add_css_class("flat")
        copy_btn.connect("clicked", self._on_copy)
        qr_btn = Gtk.Button(label="QR")
        qr_btn.add_css_class("flat")
        qr_btn.connect("clicked", self._on_qr)
        self.pay_btn = Gtk.Button(label="Pay")
        self.pay_btn.add_css_class("suggested-action")
        self.pay_btn.add_css_class("pill")
        self.pay_btn.set_tooltip_text(
            "Review the invoice first — nothing pays until you confirm"
        )
        self.pay_btn.connect("clicked", self._on_pay)
        buttons.append(copy_btn)
        buttons.append(qr_btn)
        buttons.append(self.pay_btn)
        self.append(buttons)

        if is_expired(decoded):
            self._apply_expired()
        else:
            # One GLib timeout per visible card (spec): refresh the countdown
            # and flip to expired when the deadline lands.
            self._expiry_source = GLib.timeout_add_seconds(EXPIRY_TICK_S, self._tick)

    def _tick(self):
        if is_expired(self.decoded):
            self._apply_expired()
            return False  # deadline crossed: one-shot, stop the timer
        self.expiry_label.set_text(format_expiry(self.decoded))
        return True

    def _apply_expired(self):
        self.expiry_label.set_text("Expired")
        self.expiry_label.add_css_class("destructive-label")
        self.pay_btn.set_sensitive(False)

    # --- button handlers (none of these touch the wallet) ----------------

    def _on_copy(self, *_a):
        root = self.get_root()
        display = root.get_display() if root is not None else None
        if display is not None:
            display.get_clipboard().set_content(
                Gdk.ContentProvider.new_for_value(self.invoice_str)
            )
        _toast(self.window_ref, "Invoice copied")

    def _on_qr(self, *_a):
        dialog = InvoiceQRDialog(self.invoice_str)
        dialog.present()

    def _on_pay(self, *_a):
        # HARD RULE: this handler only presents the confirm sheet; the
        # wallet call happens after an explicit confirm tap.
        if self._confirm_open:
            return
        self._confirm_open = True
        start_pay_invoice(
            self.window_ref,
            self.invoice_str,
            self.decoded,
            on_confirmed=self._count_confirmed,
            on_done=self._reset_confirm,
        )

    def _count_confirmed(self):
        self.pay_confirms += 1

    def _reset_confirm(self):
        self._confirm_open = False


class InvoiceConfirmDialog(Adw.Dialog):
    """Explicit payment confirmation sheet (the one payment boundary).

    Same contract as ZapConfirmDialog: presents the full summary BEFORE
    anything is signed or sent and emits exactly one answer (cancel/close =
    False, Pay now = True). Nothing in this class calls the wallet — the
    caller pays only on accepted=True.
    """

    def __init__(self, window_ref, invoice_str, decoded, on_answer):
        super().__init__(title="Pay invoice", can_close=True, content_width=340)
        self.window_ref = window_ref
        self.invoice_str = invoice_str
        self.decoded = decoded
        self.on_answer = on_answer
        self._answered = False
        self.amount_entry = None
        self.confirmed_amount_msat = decoded["amount_msat"]

        clamp = Adw.Clamp()
        clamp.set_maximum_size(320)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        body.set_margin_start(18)
        body.set_margin_end(18)
        body.set_margin_top(12)
        body.set_margin_bottom(12)

        if decoded["amount_msat"]:
            amount = Gtk.Label(xalign=0)
            amount.set_wrap(True)
            amount.set_markup(
                f"<b>{GLib.markup_escape_text(format_sats(decoded['amount_msat']))}</b>"
            )
            amount.set_tooltip_text(
                f"exactly {decoded['amount_msat']} msat (fixed by the invoice)"
            )
            body.append(amount)
        else:
            # No-amount invoice (NIP-47 rule 3: the wallet demands an amount):
            # the user picks sats here, in the same sheet, before confirming.
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            row.append(Gtk.Label(label="Amount (sats)", xalign=0))
            self.amount_entry = Gtk.Entry()
            self.amount_entry.set_width_chars(10)
            self.amount_entry.set_hexpand(True)
            self.amount_entry.set_placeholder_text("e.g. 1000")
            row.append(self.amount_entry)
            body.append(row)

        memo = Gtk.Label(label=decoded.get("description") or "(no memo)", xalign=0)
        memo.set_wrap(True)
        memo.add_css_class("dim-label")
        body.append(memo)

        expiry = Gtk.Label(label=format_expiry(decoded), xalign=0)
        expiry.add_css_class("dim-label")
        body.append(expiry)

        db = getattr(window_ref, "db", None)
        if db is not None:
            try:
                spent = wallet_budget.month_spent_sats(db)
                budget_sats = wallet_budget.monthly_budget_sats()
                budget = Gtk.Label(xalign=0)
                budget.set_wrap(True)
                budget.add_css_class("dim-label")
                budget.set_text(f"{spent:,} of {budget_sats:,} monthly budget used")
                body.append(budget)
            except Exception:
                pass  # a budget-store surprise must not hide the confirm sheet

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        cancel = Gtk.Button(label="Cancel")
        cancel.add_css_class("flat")
        cancel.set_hexpand(True)
        cancel.connect("clicked", lambda *_a: self._answer(False))
        pay = Gtk.Button(label="Pay now")
        pay.add_css_class("suggested-action")
        pay.add_css_class("pill")
        pay.set_hexpand(True)
        # 44px touch floor (phone guidance):
        pay.set_size_request(44, 44)
        pay.connect("clicked", lambda *_a: self._answer(True))
        actions.append(cancel)
        actions.append(pay)
        body.append(actions)

        clamp.set_child(body)
        # Adw.Dialog content API is set_child (badge_dialog.py pattern);
        # set_content belongs to Adw.Window, not Adw.Dialog.
        self.set_child(clamp)
        self.connect("closed", self._on_closed)

    def _answer(self, accepted):
        if self._answered:
            return
        if accepted and self.amount_entry is not None:
            # No-amount invoice: resolve the sats entry NOW (before paying).
            raw = self.amount_entry.get_text().strip().replace(",", "")
            try:
                sats = int(raw)
            except ValueError:
                sats = -1
            if sats <= 0:
                _toast(self.window_ref, "Enter an amount in sats first")
                return  # stays open — the answer is not consumed
            self.confirmed_amount_msat = sats * 1000
        self._answered = True
        cb, self.on_answer = self.on_answer, None  # exactly one answer
        self.close()
        if cb:
            cb(accepted)

    def _on_closed(self, *_a):
        # Sheet dismissed via Escape/close button == cancel.
        self._answer(False)


class InvoiceQRDialog(Adw.Dialog):
    """QR of the invoice so another wallet/app can scan it."""

    QR_SIZE = 240

    def __init__(self, invoice_str):
        super().__init__(title="Invoice QR", can_close=True)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_start(16)
        box.set_margin_end(16)
        box.set_margin_top(16)
        box.set_margin_bottom(16)
        if segno is None:
            note = Gtk.Label(label="QR unavailable (segno missing)")
            note.add_css_class("dim-label")
            box.append(note)
        else:
            area = Gtk.DrawingArea()
            area.set_content_width(self.QR_SIZE)
            area.set_content_height(self.QR_SIZE)
            # set_draw_func ONLY — connect("draw") is unknown-signal on the
            # phone GI bindings and a do_draw override is silently dead.
            area.set_draw_func(self._draw_invoice_qr, invoice_str)
            box.append(area)
        self.set_child(box)

    def _draw_invoice_qr(self, area, cr, width, height, invoice_str):
        try:
            qr = segno.make(invoice_str, error="M")
            matrix = qr.matrix
        except Exception:
            return
        n = len(matrix)
        if n == 0:
            return
        size = min(width, height)
        scale = size / n
        offset = (width - scale * n) / 2, (height - scale * n) / 2
        cr.set_source_rgb(1, 1, 1)
        cr.rectangle(0, 0, width, height)
        cr.fill()
        cr.set_source_rgb(0, 0, 0)
        for y, row in enumerate(matrix):
            for x, val in enumerate(row):
                if val:
                    cr.rectangle(
                        offset[0] + x * scale,
                        offset[1] + y * scale,
                        scale + 0.5,
                        scale + 0.5,
                    )
        cr.fill()


def start_pay_invoice(
    main_window, invoice_str, decoded, on_confirmed=None, on_done=None
):
    """Present the pay-invoice confirmation sheet (never pays here).

    Same lazy-backend contract as the zap flow (GNOSTR-ZAPS-UI): reuse the
    cached NWC backend when present, else build it off-thread first so a
    cold 'get_info' never blocks the sheet. run_off_main already hops the
    callback back onto the GTK main thread.
    """
    mw = main_window

    def finish(accepted):
        if on_done:
            on_done()
        if not accepted:
            return
        if is_expired(decoded):
            _toast(mw, "Invoice expired — it was not paid")
            return
        if on_confirmed:
            on_confirmed()

    if mw is None or getattr(mw, "pub_key", None) is None:
        _toast(mw, "Log in to pay invoices")
        if on_done:
            on_done()
        return
    if is_expired(decoded):
        _toast(mw, "Invoice expired")
        if on_done:
            on_done()
        return

    def present(backend):
        if backend is None:
            _toast(
                mw, "No wallet connected — add a NWC connection in Settings → Wallet"
            )
            if on_done:
                on_done()
            return False

        # The sheet hands back the amount it confirmed (EntryRow for
        # no-amount invoices, invoice amount otherwise) via this holder —
        # resolved before _do_pay so the wallet sees a concrete msat.
        sheet = {}

        def on_answer(accepted):
            finish(accepted)
            # Re-check at the pay hop too: an invoice that expired while
            # the sheet was open must never reach the wallet.
            if not accepted or is_expired(decoded):
                return
            _do_pay(mw, backend, invoice_str, sheet["dialog"].confirmed_amount_msat)

        sheet["dialog"] = InvoiceConfirmDialog(mw, invoice_str, decoded, on_answer)
        sheet["dialog"].present()
        return False

    backend = getattr(mw, "_zap_backend", None)
    if backend is None:
        from gnostr.key_manager import run_off_main

        run_off_main(lambda: wallet_backend_for(mw), present)
        return
    present(backend)


# NOTE on structure: the confirm -> pay hop is deliberately two small
# functions (on_answer -> _do_pay) so the single pay_invoice() call site
# stays inside _do_pay and the hard-rule source pin (tests/test_bolt11_card)
# can find it unambiguously.
def _do_pay(mw, backend, invoice_str, amount_msat):
    """The ONLY wallet call site in this module (pinned by tier-1 tests).

    Runs on a worker thread (NWC round-trip is socket-bound); results land
    on the UI thread via GLib.idle_add, same as the zap flow.
    """
    db = getattr(mw, "db", None)
    if db is not None:
        # Soft budget gate BEFORE the request (house §2.5: show where to fix
        # it, don't fire a doomed request): check_budget RAISES
        # QuotaExceededError; pay_invoice re-checks internally anyway.
        try:
            estimate_sats = max(1, (amount_msat or 0) // 1000)
            wallet_budget.check_budget(
                db, estimate_sats, wallet_budget.monthly_budget_sats()
            )
        except QuotaExceededError:
            _quota_toast(mw)
            return
        except Exception:
            pass  # a budget-store surprise must not block; NIP-47 guard re-checks

    def worker():
        try:
            result = backend.pay_invoice(invoice_str, amount_msat)
            err = None
        except Exception as exc:  # WalletError subclasses + socket errors
            result, err = None, exc

        def done():
            if err is None:
                fee = 0
                already = False
                if isinstance(result, dict):
                    fee = int(result.get("fees_paid_msat") or 0)
                    already = bool(result.get("already_paid"))
                if already:
                    _toast(mw, "Invoice was already paid (double-pay guard)")
                else:
                    tail = f" (fee {fee:,} msat)" if fee else ""
                    _toast(mw, f"Invoice paid ✓{tail}")
            else:
                _toast(mw, _pay_error_copy(err))
            return False

        GLib.idle_add(done)

    threading.Thread(target=worker, daemon=True).start()
