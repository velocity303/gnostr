"""GTK surfaces for zap send (spec zaps-payments-v1 §3.4, §2.1 UI wiring).

ZapSheet: amount + comment entry (bounded by the LNURL min/max sendable).
ZapConfirmDialog: the §3.4 contract — sats (exact msat in tooltip),
recipient display name, LNURL domain, fee-free note. Emits one pay or
nothing; no auto-pay, no remembered amount.
start_zap(): the off-main-thread orchestration used by the post-card and
profile-header zap buttons (threading + GLib.idle_add, dialogs.py
on_test_nwc pattern).
"""

import calendar
import logging
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from gnostr.zaps.lnurl import (
    ZapError,
    fetch_metadata,  # noqa: E402
    resolve_target,
    zapable_profile,
)

logger = logging.getLogger(__name__)


class ZapReceiptsDialog(Adw.Dialog):
    """Tap-through list for a post's zap chip: who zapped, how much
    (spec zaps-payments-v1 §1.4 deliverable 3, v1 rendering). Rows come
    from the verified-only zaps table — nothing here can be unverified."""

    def __init__(self, parent, rows):
        super().__init__()
        self.set_title("Zaps")
        self.set_content_width(360)
        self.set_content_height(min(480, 60 + 56 * max(len(rows), 1)))

        clamp = Adw.Clamp(maximum_size=360)
        outer = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        clamp.set_child(outer)
        self.set_child(clamp)

        if not rows:
            outer.append(
                Gtk.Label(label="No zap receipts", css_classes=["dim-label"])
            )
            return

        total = sum(r["msat"] for r in rows) // 1000
        head = Gtk.Label(label=f"{total:,} sats from {len(rows)} zaps")
        head.add_css_class("heading")
        head.set_xalign(0)
        outer.append(head)

        for r in rows:
            row = Adw.ActionRow()
            row.set_title(recipient_display_name(parent.db, r["sender"]))
            sats = max(r["msat"] // 1000, 1)
            # Subtitles are Pango markup — escape the comment (spam zaps
            # carry raw '&' and broke markup on every list rebuild).
            row.set_subtitle(GLib.markup_escape_text(r["comment"] or ""))
            amt = Gtk.Label(label=f"⚡ {sats:,}")
            amt.add_css_class("caption")
            amt.add_css_class("dim-label")
            row.add_suffix(amt)
            outer.append(row)


class ArticleGoalDialog(Adw.Dialog):
    """Composer for "Add funding goal" (nipw2026-1210-article-goals-v1):
    a sats target + optional end date (YYYY-MM-DD). The dialog validates
    and hands (sats, closed_at_epoch_or_None) to the caller's on_create —
    the caller builds and publishes the 9041; nothing is signed or sent
    here. on_create returning False keeps the dialog open with the error
    shown (DraftsPage error-label precedent)."""

    def __init__(self, parent, on_create):
        super().__init__()
        self._on_create = on_create
        self.set_title("Add funding goal")
        self.set_content_width(360)
        self.set_content_height(320)

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        self.set_child(toolbar)

        clamp = Adw.Clamp(maximum_size=360)
        toolbar.set_content(clamp)
        page = Adw.PreferencesPage()
        clamp.set_child(page)
        group = Adw.PreferencesGroup()
        page.add(group)

        self.amount_row = Adw.EntryRow(title="Goal amount (sats)")
        group.add(self.amount_row)
        self.date_row = Adw.EntryRow(title="Ends (YYYY-MM-DD, optional)")
        group.add(self.date_row)
        self.error_label = Gtk.Label(label="")
        self.error_label.add_css_class("error-label")
        self.error_label.add_css_class("caption")
        self.error_label.set_wrap(True)
        self.error_label.set_xalign(0)
        group.add(self.error_label)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        actions.set_homogeneous(True)
        actions.set_margin_top(12)
        cancel = Gtk.Button(label="Cancel")
        cancel.add_css_class("flat")
        cancel.connect("clicked", lambda _b: self.close())
        create = Gtk.Button(label="Create goal")
        create.add_css_class("suggested-action")
        create.connect("clicked", self._on_create_clicked)
        actions.append(cancel)
        actions.append(create)
        group.add(actions)

    def _on_create_clicked(self, _btn):
        raw = self.amount_row.get_text().strip().replace(",", "")
        try:
            sats = int(raw)
        except ValueError:
            sats = 0
        if sats <= 0:
            self.error_label.set_text("Enter the goal amount in sats.")
            return
        closed_at = None
        date_text = self.date_row.get_text().strip()
        if date_text:
            try:
                closed_at = calendar.timegm(time.strptime(date_text, "%Y-%m-%d"))
            except ValueError:
                self.error_label.set_text("End date must look like 2026-12-31.")
                return
        self.error_label.set_text("")
        if self._on_create(sats, closed_at) is False:
            self.error_label.set_text("Could not publish the goal.")
            return
        self.close()


def _spent(db):
    from gnostr.wallet.budget import month_spent_sats

    try:
        return month_spent_sats(db)
    except Exception:
        return 0


def wallet_backend_for(main_window):
    """Lazily build + cache the NWCBackend from the libsecret URI (spec §3.2).
    Returns None when no URI is configured."""
    cached = getattr(main_window, "_zap_backend", None)
    if cached is not None:
        return cached
    try:
        from gnostr.key_manager import NWCUriManager

        uri = NWCUriManager.load_uri()
    except Exception:
        uri = None
    if not uri:
        return None
    from gnostr.wallet import NWCBackend

    backend = NWCBackend(uri, db=main_window.db)
    main_window._zap_backend = backend
    return backend


def recipient_display_name(db, pubkey):
    prof = db.get_profile(pubkey) if db else None
    if prof:
        return prof.get("display_name") or prof.get("name") or pubkey[:8]
    return pubkey[:8]


def _quota_toast(mw):
    """§2.5: QUOTA_EXCEEDED / soft-cap block is terminal UX and points at
    the budget page (Settings → Wallet)."""
    from gnostr.dialogs import RelayPreferencesWindow

    toast = Adw.Toast(title="monthly zap budget reached")
    toast.set_button_label("Budget settings")
    toast.connect(
        "button-clicked",
        lambda t: _open_wallet_page(mw, RelayPreferencesWindow),
    )
    mw.add_toast(toast)


def _open_wallet_page(mw, win_cls):
    try:
        win = win_cls(mw.client, mw)
        win.set_visible_page(win.wallet_page)
        win.present()
    except Exception:
        pass


def _error_copy(e):
    """User-facing failure copy (spec §2.2: error codes are UX, not retry
    fuel; QUOTA_EXCEEDED is terminal)."""
    from gnostr.wallet.backend import (
        InsufficientBalanceError,
        PaymentFailedError,
        QuotaExceededError,
        WalletError,
    )

    if isinstance(e, QuotaExceededError):
        return "monthly zap budget reached"
    if isinstance(e, InsufficientBalanceError):
        return "wallet balance too low"
    if isinstance(e, PaymentFailedError):
        return f"Payment failed: {e}"
    if isinstance(e, WalletError):
        return f"Wallet error: {e}"
    if isinstance(e, ZapError):
        return str(e)
    return f"Zap failed: {e}"


class ZapSheet(Adw.Dialog):
    """Amount + comment entry, bounded by the LNURL payRequest window."""

    def __init__(self, parent, metadata, on_result):
        super().__init__()
        self.set_title("Send a zap")
        self._on_result = on_result
        self.min_sats = -(-metadata["minSendable"] // 1000)  # ceil
        self.max_sats = max(metadata["maxSendable"] // 1000, 1)
        self.comment_allowed = metadata["commentAllowed"]

        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            margin_top=18,
            margin_bottom=18,
            margin_start=18,
            margin_end=18,
        )
        self.set_child(box)

        # Adw.EntryRow must live in a GtkListBox (libadwaita 1.10 warns on map
        # otherwise — FLX1 log 2026-12-12); boxed-list + selection NONE, the
        # house pattern (onboarding.py:154).
        rows = Gtk.ListBox(css_classes=["boxed-list"])
        rows.set_selection_mode(Gtk.SelectionMode.NONE)
        self.amount_row = Adw.EntryRow(title="Amount (sats)")
        self.amount_row.set_text(str(self.min_sats))
        rows.append(self.amount_row)

        self.comment_row = Adw.EntryRow(title="Comment")
        if self.comment_allowed <= 0:
            self.comment_row.set_sensitive(False)
            self.comment_row.set_title("Comment (recipient doesn't accept comments)")
        rows.append(self.comment_row)
        box.append(rows)

        self.hint = Gtk.Label(
            label=f"Between {self.min_sats:,} and {self.max_sats:,} sats",
            css_classes=["caption", "dim-label"],
        )
        box.append(self.hint)

        btn = Gtk.Button(label="Continue", css_classes=["pill", "suggested-action"])
        btn.connect("clicked", self._on_continue)
        box.append(btn)

    def _on_continue(self, _btn):
        try:
            sats = int(self.amount_row.get_text().strip())
        except ValueError:
            self.hint.set_text("Enter a whole number of sats")
            return
        if not (self.min_sats <= sats <= self.max_sats):
            self.hint.set_text(f"Between {self.min_sats:,} and {self.max_sats:,} sats")
            return
        comment = self.comment_row.get_text().strip()
        if self.comment_allowed > 0:
            comment = comment[: self.comment_allowed]
        self._on_result(sats * 1000, comment)
        self.close()


class ZapConfirmDialog(Adw.Dialog):
    """§3.4 confirmation: shows sats (exact msat tooltip), recipient name,
    LNURL domain, fee note; emits exactly one answer."""

    def __init__(self, parent, summary, on_answer):
        super().__init__()
        self.set_title("Confirm zap")
        self._on_answer = on_answer

        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            margin_top=18,
            margin_bottom=18,
            margin_start=18,
            margin_end=18,
        )
        self.set_child(box)

        sats_lbl = Gtk.Label()
        sats_lbl.set_markup(f"<b>{summary['sats']:,} sats</b>")
        # §3.4: sats shown rounded, EXACT msat in the tooltip
        sats_lbl.set_tooltip_text(f"exact: {summary['amount_msat']} msat")
        box.append(sats_lbl)

        box.append(
            Gtk.Label(label=f"to {summary['recipient_name']}", css_classes=["heading"])
        )
        box.append(
            Gtk.Label(
                label=f"via {summary['lnurl_domain']}",
                css_classes=["caption", "dim-label"],
            )
        )
        if summary.get("comment"):
            box.append(
                Gtk.Label(label=f"“{summary['comment']}”", css_classes=["caption"])
            )
        box.append(
            Gtk.Label(
                label="No fees beyond the amount sent.",
                css_classes=["caption", "dim-label"],
            )
        )
        box.append(
            Gtk.Label(
                label=(
                    f"Budget: {summary['budget_spent_sats']:,} / "
                    f"{summary['budget_total_sats']:,} sats this month"
                ),
                css_classes=["caption", "dim-label"],
            )
        )

        btn_box = Gtk.Box(spacing=8, homogeneous=True, margin_top=8)
        box.append(btn_box)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda b: (self._answer(False), self.close()))
        send = Gtk.Button(label="Send zap")
        send.add_css_class("suggested-action")
        send.add_css_class("pill")
        send.connect("clicked", lambda b: (self._answer(True), self.close()))
        btn_box.append(cancel)
        btn_box.append(send)

    def _answer(self, ok):
        cb, self._on_answer = self._on_answer, None
        if cb:
            cb(ok)


def start_zap(main_window, pubkey, event=None, goal_relays=None, on_zapped=None):
    """Entry point from the post-card / profile-header zap button.

    Worker threads do resolve -> metadata gate -> invoice -> pay; dialogs
    and toasts happen on the main thread via GLib.idle_add. The confirmation
    dialog is the payment boundary: confirming runs one pay_invoice,
    cancelling runs nothing (§3.4).

    goal_relays (NIP-75 zap-to-goal, nipw2026-11-zap-goals-v1): when set
    together with event=(goal_id, 9041), the 9734 carries these relays
    verbatim (the goal's relays tag) instead of the wallet write relays.

    on_zapped: optional zero-arg callable invoked on the MAIN thread right
    after a successful payment (consolidated zap button uses it to
    highlight the button immediately, before the 9735 receipt lands).
    """
    mw = main_window
    if not getattr(mw, "pub_key", None):
        mw.add_toast(Adw.Toast(title="Log in to send zaps"))
        return
    # wallet_backend_for() may hit libsecret (sync D-Bus). If the backend
    # isn't already cached, build it off-thread and continue on the main
    # loop — a first zap tap on a slow keyring must not freeze the UI.
    if getattr(mw, "_zap_backend", None) is None:
        from gnostr.key_manager import run_off_main

        def _with_backend(backend):
            _start_zap_with_backend(mw, pubkey, event, backend, goal_relays,
                                    on_zapped)
            return False

        run_off_main(lambda: wallet_backend_for(mw), _with_backend)
        return
    _start_zap_with_backend(mw, pubkey, event, mw._zap_backend, goal_relays,
                            on_zapped)


def _start_zap_with_backend(mw, pubkey, event, backend, goal_relays=None,
                            on_zapped=None):
    from gnostr.zaps.send import ZapFlow

    if backend is None:
        # Diagnosability (GNOSTR-ZAPFETCH): this path was a silent transient
        # toast — a zap that never happened left zero log lines (blade17
        # forensics 2026-12-18: "no payment, no log, empty zap_ledger").
        print(f"⚠️ zap blocked: no NWC wallet configured (recipient {pubkey[:8]})")
        mw.add_toast(
            Adw.Toast(title="No wallet connected — add an NWC URI in Settings → Wallet")
        )
        return

    prof = mw.db.get_profile(pubkey) or {}
    lnurl = resolve_target(prof) if prof else None
    if prof and not lnurl:
        # Profile present but carries no lud16/lud06 — genuinely not zapable.
        print(f"⚠️ zap blocked: recipient {pubkey[:8]} profile has no LNURL")
        mw.add_toast(Adw.Toast(title="recipient doesn't support zaps"))
        return

    name = recipient_display_name(mw.db, pubkey)
    client = mw.client
    flow = ZapFlow(
        backend,
        mw.db,
        write_relays=lambda: list((client._write_relays() or {}).keys()),
        signer=client._sign,
        sender_pubkey=mw.pub_key,
        recipient_pubkey=pubkey,
        event=event,
        relays_override=goal_relays,
    )

    def idle(fn):
        GLib.idle_add(lambda: (fn(), False)[1])

    def toast(title):
        idle(lambda: mw.add_toast(Adw.Toast(title=title)))

    def spawn(fn):
        import threading

        threading.Thread(target=fn, daemon=True).start()

    def do_pay(prepared, meta):
        """Post-confirmation: one pay_invoice via the flow (budget re-check +
        double-pay guards inside NWCBackend, §3.3). QUOTA_EXCEEDED ->
        terminal budget copy."""

        def worker():
            from gnostr.wallet.backend import QuotaExceededError

            try:
                flow.confirm_and_pay(prepared, meta, name, confirm=lambda s: True)
            except QuotaExceededError:
                idle(lambda: _quota_toast(mw))
                return
            except Exception as e:
                # GNOSTR-NWC-RECONNECT scope 5: toast-only failures are
                # undiagnosable (the blade17 stale-socket zap took a full
                # forensic session) — always journal the real exception.
                logger.warning("zap failed: %s", e, exc_info=True)
                toast(_error_copy(e))
                return
            toast(f"Zapped {prepared['sats']:,} sats")
            if on_zapped is not None:
                idle(on_zapped)

        spawn(worker)

    def on_amount(amount_msat, comment):
        """Sheet done: fetch invoice off-thread, then the §3.4 dialog."""

        def worker():
            from gnostr.wallet.budget import monthly_budget_sats

            try:
                meta = fetch_metadata(lnurl)
                prepared = flow.prepare(lnurl, meta, amount_msat, comment)
                # Soft budget BEFORE the dialog (§2.5: blocks confirmation)
                from gnostr.wallet.backend import QuotaExceededError
                from gnostr.wallet.budget import check_budget

                try:
                    check_budget(mw.db, prepared["sats"], monthly_budget_sats())
                except QuotaExceededError:
                    idle(lambda: _quota_toast(mw))
                    return
            except ZapError as e:
                toast(str(e))
                return
            summary = {
                **prepared,
                "recipient_name": name,
                "lnurl_domain": meta["domain"],
                "budget_spent_sats": _spent(mw.db),
                "budget_total_sats": monthly_budget_sats(),
            }
            idle(
                lambda: ZapConfirmDialog(
                    mw, summary, lambda ok: do_pay(prepared, meta) if ok else None
                ).present()
            )

        spawn(worker)

    # Gate first: metadata fetch off-thread, sheet opens only if zapable.
    def gate_worker():
        nonlocal lnurl, name
        if not lnurl:
            # GNOSTR-ZAPFETCH: no local kind-0 at all — fetch it from the
            # configured relays (bounded ~5 s) before declaring the
            # recipient not-zapable. The recipient may simply never have
            # appeared in a window that fetched profiles (live bug
            # 2026-12-18: valid recipient, empty local profiles row, zap
            # silently dead-ended here).
            fetched = mw.client.fetch_profile_now(pubkey, timeout=5.0)
            lnurl = resolve_target(fetched or {})
            if not lnurl:
                print(
                    f"⚠️ zap blocked: recipient {pubkey[:8]} kind-0 "
                    "unfetchable (no LNURL after relay fetch)"
                )
                toast("recipient doesn't support zaps")
                return
            name = recipient_display_name(mw.db, pubkey)
        try:
            meta = fetch_metadata(lnurl)
        except ZapError as e:
            toast(str(e))
            return
        idle(lambda: ZapSheet(mw, meta, on_amount).present())

    spawn(gate_worker)
