"""Wallet page (ln-wallet-ux-v1): NWC balance, budget meter, invoice pay.

One ``Adw.Bin`` switches between three states: onboarding (no NWC URI
stored), connecting (URI present, first balance not yet back), and the
connected panel (balance + status dot + budget meter + pay group). Every
payment delegates to the shipped, CI-pinned ``start_pay_invoice`` path —
this module contains ZERO direct ``pay_invoice`` call sites (§9 T2 pins
it), and nothing pays without the per-payment confirm sheet (HARD RULE).

Secrets: the NWC URI is only ever read off-main via ``run_off_main`` and
is never logged, printed, or shown in full (§8). The sub-label shows only
the relay host and a truncated wallet pubkey, same as Settings.
"""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402

from .invoice_card import _toast, start_pay_invoice  # noqa: E402
from .qr import decode_qr_bytes, decode_qr_file  # noqa: E402

from ..zaps.bolt11 import BOLT11_RE, decode_invoice, is_expired  # noqa: E402
from ..wallet.nwc_uri import parse_nwc_uri  # noqa: E402

# Status dot colors — same tri-state palette as dialogs._refresh_wallet_status.
_DOT_OK = "#2ec27e"
_DOT_ERR = "#e01b24"
_DOT_UNKNOWN = "#9a9996"


def normalize_invoice(raw: str) -> str:
    """§5.2 step 0: strip whitespace + a leading ``lightning:`` prefix."""
    s = (raw or "").strip()
    if s.lower().startswith("lightning:"):
        s = s[len("lightning:") :].strip()
    return s


def run_pay_preflight(mw, raw_text, on_confirmed=None, on_done=None):
    """§5.2 steps 0-4: normalize → BOLT11_RE guard → decode → expiry →
    the shipped confirm-sheet path. Returns the normalized invoice string
    when the sheet was started, ``None`` when a guard toasted instead.

    Module-level (not a method) so tier-1 tests drive the exact production
    gate without instantiating the GTK class (conftest mocks gi).
    """
    invoice_str = normalize_invoice(raw_text)
    m = BOLT11_RE.search(invoice_str)
    if not m:
        _toast(mw, "That doesn't look like a Lightning invoice")
        return None
    invoice_str = m.group(0)
    try:
        decoded = decode_invoice(invoice_str)
    except ValueError:
        _toast(mw, "Could not read that invoice")
        return None
    if is_expired(decoded):
        _toast(mw, "That invoice has expired")
        return None
    start_pay_invoice(
        mw, invoice_str, decoded, on_confirmed=on_confirmed, on_done=on_done
    )
    return invoice_str


def balance_label_text(balance_msat) -> str:
    """§3.1: floor(msat/1000) with thousands separators."""
    return f"{int(balance_msat) // 1000:,} sats"


def budget_fraction(spent: int, budget: int) -> float:
    """§3.2: min(1, spent/budget); 0 when budget is unset/zero."""
    if budget <= 0:
        return 0.0
    return min(1.0, spent / budget)


def budget_label_text(spent: int, budget: int) -> str:
    return f"Spent {spent:,} of {budget:,} sats"


def camera_qr_enabled() -> bool:
    """§6.4 gate: wallet-camera-qr gsettings bool, default false. Read via
    the budget._settings() helper; a missing schema/key collapses to False
    (new binary against old compiled schema)."""
    try:
        from ..wallet.budget import _settings

        s = _settings()
        if s is None:
            return False
        return bool(s.get_boolean("wallet-camera-qr"))
    except Exception:
        return False


class WalletPage(Gtk.Box):
    """Sidebar Wallet page (§1). Constructed as WalletPage(main_window)."""

    def __init__(self, main_window):
        super().__init__()
        self.mw = main_window
        self._uri_state = None  # None = not yet checked off-main
        self._refresh_inflight = False
        self._first_balance_ok = False
        self._status_cb = None
        self._status_backend = None
        self._built_main = False

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        self.refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic")
        self.refresh_btn.set_valign(Gtk.Align.CENTER)
        self.refresh_btn.set_tooltip_text("Refresh balance")
        self.refresh_btn.connect("clicked", lambda *_a: self.refresh())
        header.pack_end(self.refresh_btn)
        toolbar.add_top_bar(header)

        self._bin = Adw.Bin()
        toolbar.set_content(self._bin)
        self.append(toolbar)

        self.connect("destroy", self._on_destroy)
        self.connect("map", self._on_map)

        # First paint: resolve the stored URI off-main and switch state.
        self.refresh()

    # ------------------------------------------------------------- states

    def _on_map(self, *_a):
        # Re-entry while unconfigured: the URI may have been added in
        # Settings since the last visit — re-resolve it off-main.
        if not self._refresh_inflight and self._uri_state == "":
            self._uri_state = None
            self.refresh()

    def refresh(self):
        """Recompute page state (§1.2). Called on page entry, after every
        payment/connection change, and from the header refresh button."""
        if self._uri_state is None:
            self._show_connecting()
            from ..key_manager import NWCUriManager, run_off_main

            run_off_main(NWCUriManager.load_uri, self._on_uri_loaded)
            return
        if not self._uri_state:
            self._bin.set_child(self._build_onboarding())
            return
        self._show_main()
        self._refresh_balance()

    def _on_uri_loaded(self, uri):
        self._uri_state = bool(uri)
        if not self._uri_state:
            self._bin.set_child(self._build_onboarding())
        else:
            self._show_main()
            self._refresh_balance()

    def _show_connecting(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_valign(Gtk.Align.CENTER)
        box.set_halign(Gtk.Align.CENTER)
        box.set_vexpand(True)
        box.append(Adw.Spinner())
        lbl = Gtk.Label(label="Connecting to wallet…")
        lbl.add_css_class("dim-label")
        box.append(lbl)
        self._bin.set_child(box)

    def _show_main(self):
        if not self._built_main:
            self._build_main()
        self._bin.set_child(self._main_scroller)

    # --------------------------------------------------------- onboarding

    def _build_onboarding(self):
        scroller = Gtk.ScrolledWindow()
        scroller.set_vexpand(True)
        scroller.set_hexpand(True)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        box.set_margin_top(24)
        box.set_margin_bottom(24)
        box.set_margin_start(18)
        box.set_margin_end(18)
        box.set_size_request(480, -1)
        box.set_halign(Gtk.Align.CENTER)
        scroller.set_child(box)

        title = Gtk.Label(label="Connect a Lightning wallet")
        title.add_css_class("title-1")
        box.append(title)
        body = Gtk.Label(
            label=(
                "Nostr Wallet Connect (NWC) lets gnostr pay Lightning "
                "invoices from a wallet you run yourself — your keys never "
                "leave the wallet, and nothing is ever paid without your "
                "explicit confirmation."
            )
        )
        body.set_wrap(True)
        body.set_justify(Gtk.Justification.CENTER)
        body.set_max_width_chars(48)
        box.append(body)

        group = Adw.PreferencesGroup(title="Get a connection string")
        for name, how in (
            (
                "Alby Hub",
                "Accounts → Connect new app → copy the "
                "nostr+walletconnect:// string",
            ),
            (
                "LNbits",
                "Account → NWC extension → New → copy the connection string",
            ),
            (
                "LND (via LNDhub)",
                "Run the LNDhub NWC bridge against your node and copy its "
                "connection string",
            ),
            (
                "Core Lightning",
                "Install a NIP-47 plugin (e.g. nwc) and copy its connection " "string",
            ),
        ):
            group.add(Adw.ActionRow(title=name, subtitle=how))
        box.append(group)

        btn = Gtk.Button(label="Add connection string")
        btn.add_css_class("suggested-action")
        btn.set_halign(Gtk.Align.CENTER)
        btn.connect("clicked", self._on_add_connection)
        box.append(btn)
        return scroller

    def _on_add_connection(self, *_a):
        try:
            from ..dialogs import RelayPreferencesWindow

            win = RelayPreferencesWindow(self.mw.client, self.mw)
            win.set_visible_page(win.wallet_page)
            win.present()
        except Exception:
            _toast(self.mw, "Could not open Settings")

    # ---------------------------------------------------------- connected

    def _build_main(self):
        self._main_scroller = Gtk.ScrolledWindow()
        self._main_scroller.set_vexpand(True)
        self._main_scroller.set_hexpand(True)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        box.set_margin_top(12)
        box.set_margin_bottom(24)
        box.set_margin_start(18)
        box.set_margin_end(18)
        box.set_size_request(480, -1)
        box.set_halign(Gtk.Align.CENTER)
        self._main_scroller.set_child(box)

        # §3.5 disconnected banner — page stays usable underneath.
        self.banner = Adw.Banner(title="Wallet connection lost")
        self.banner.set_button_label("Retry")
        self.banner.connect("button-clicked", lambda *_a: self.refresh())
        box.append(self.banner)

        # §3.1 Balance card.
        bal_group = Adw.PreferencesGroup(title="Balance")
        row = Adw.ActionRow()
        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.balance_label = Gtk.Label(label="…")
        self.balance_label.add_css_class("title-1")
        self.balance_label.set_xalign(0.0)
        info.append(self.balance_label)
        self.balance_sub_label = Gtk.Label(label="")
        self.balance_sub_label.add_css_class("dim-label")
        self.balance_sub_label.set_xalign(0.0)
        self.balance_sub_label.set_ellipsize(3)  # PANGO_ELLIPSIZE_END
        info.append(self.balance_sub_label)
        row.set_child(info)
        self.status_dot = Gtk.Label(label="")
        self.status_dot.set_valign(Gtk.Align.CENTER)
        self._set_dot(None)
        row.add_suffix(self.status_dot)
        bal_group.add(row)
        box.append(bal_group)

        # §3.2 Budget meter (local data only — no NWC round-trip).
        bud_group = Adw.PreferencesGroup(title="This month")
        bud_row = Adw.ActionRow()
        bud_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.budget_bar = Gtk.ProgressBar()
        self.budget_bar.set_hexpand(True)
        bud_box.append(self.budget_bar)
        self.budget_label = Gtk.Label(label="")
        self.budget_label.add_css_class("dim-label")
        self.budget_label.set_xalign(0.0)
        bud_box.append(self.budget_label)
        bud_row.set_child(bud_box)
        bud_group.add(bud_row)
        box.append(bud_group)

        # §3.3 Pay group.
        pay_group = Adw.PreferencesGroup(
            title="Pay an invoice",
            description=(
                "Paste a Lightning invoice or load one from a QR image. "
                "Nothing is paid until you confirm."
            ),
        )
        self.invoice_row = Adw.EntryRow(title="Lightning invoice (lnbc…)")
        pay_group.add(self.invoice_row)
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        actions.set_margin_top(6)
        self.review_btn = Gtk.Button(label="Review payment")
        self.review_btn.add_css_class("suggested-action")
        self.review_btn.connect("clicked", lambda *_a: self._on_review())
        actions.append(self.review_btn)
        self.qr_clip_btn = Gtk.Button(label="Paste QR from clipboard")
        self.qr_clip_btn.connect("clicked", lambda *_a: self._on_qr_clip())
        actions.append(self.qr_clip_btn)
        self.qr_file_btn = Gtk.Button(label="Scan from image file…")
        self.qr_file_btn.connect("clicked", lambda *_a: self._on_qr_file())
        actions.append(self.qr_file_btn)
        # §6.4: camera button exists but stays hidden until the Librem 5
        # camera pipeline is phone-verified (wallet-camera-qr=true).
        self.qr_cam_btn = Gtk.Button(label="Scan with camera")
        self.qr_cam_btn.set_visible(camera_qr_enabled())
        actions.append(self.qr_cam_btn)
        pay_group.add(actions)
        box.append(pay_group)

        self._built_main = True

    # ----------------------------------------------------------- balance

    def _refresh_balance(self):
        """§3.4: one in-flight worker max (coalesced); refresh_btn disabled
        while in flight. All keyring/NWC work runs off-main (§1.4)."""
        if self._refresh_inflight:
            return
        self._refresh_inflight = True
        self.refresh_btn.set_sensitive(False)
        if self._built_main:
            self.balance_label.set_text("…")
        from ..key_manager import run_off_main

        def worker():
            try:
                from ..key_manager import NWCUriManager
                from ..zaps.ui import wallet_backend_for

                if not NWCUriManager.load_uri():
                    return {"ok": False, "error": "no wallet configured"}
                backend = wallet_backend_for(self.mw)
                if backend is None:
                    return {"ok": False, "error": "could not reach keyring"}
                bal = backend.get_balance()
                return {
                    "ok": True,
                    "balance_msat": int(bal.get("balance_msat", 0)),
                    "backend": backend,
                }
            except Exception as exc:
                return {"ok": False, "error": str(exc) or type(exc).__name__}

        run_off_main(worker, self._on_balance)

    def _on_balance(self, res):
        self._refresh_inflight = False
        self.refresh_btn.set_sensitive(True)
        if not self._built_main:
            return
        # Payment means are re-enabled on every refresh completion — the
        # shipped start_pay_invoice fires on_done BEFORE on_confirmed on
        # the confirm path, so _pay_started's disable must never stick.
        self._set_pay_sensitive(True)
        if not res or not res.get("ok"):
            self._set_dot(False)
            self.balance_label.set_text("unavailable")
            self.balance_label.set_tooltip_text(
                (res or {}).get("error") or "wallet error"
            )
            self.banner.set_revealed(True)
            return
        self._first_balance_ok = True
        self.banner.set_revealed(False)
        self.balance_label.set_text(balance_label_text(res["balance_msat"]))
        self.balance_label.set_tooltip_text("")
        self._update_sub_label(res["backend"])
        self._attach_status_listener(res["backend"])
        self._update_budget()

    def _update_sub_label(self, backend):
        """§3.1: 'via {relay_host} · wallet {pk[:8]}…{pk[-4:]}' — never the
        secret, never the full pubkey (§8)."""
        try:
            parsed = parse_nwc_uri(backend._uri)
            host = parsed["relay"].split("://", 1)[-1].split("/", 1)[0]
            pk = parsed["wallet_pubkey"]
            text = f"via {host} · wallet {pk[:8]}…{pk[-8:]}"
            lud16 = getattr(backend, "_info", {}).get("lud16")
            if lud16:
                text += f" · {lud16}"
            self.balance_sub_label.set_text(text)
        except Exception:
            self.balance_sub_label.set_text("")

    def _update_budget(self):
        try:
            from ..wallet import budget as wallet_budget

            spent = wallet_budget.month_spent_sats(getattr(self.mw, "db", None))
            budget = wallet_budget.monthly_budget_sats()
            self.budget_bar.set_fraction(budget_fraction(spent, budget))
            self.budget_label.set_text(budget_label_text(spent, budget))
        except Exception:
            pass

    def _set_dot(self, ok):
        color = _DOT_UNKNOWN if ok is None else (_DOT_OK if ok else _DOT_ERR)
        self.status_dot.set_markup(f'<span foreground="{color}">●</span>')

    def _attach_status_listener(self, backend):
        if self._status_cb is not None or backend is None:
            return

        def cb(connected):
            GLib.idle_add(self._on_status, connected)

        self._status_cb = cb
        self._status_backend = backend
        backend.add_status_listener(cb)

    def _on_status(self, connected):
        self._set_dot(bool(connected))
        if not self._built_main:
            return False
        if connected:
            self.banner.set_revealed(False)
            self._refresh_balance()  # §3.4d
        else:
            self.banner.set_revealed(True)
        return False

    def _on_destroy(self, *_a):
        if self._status_cb is not None and self._status_backend is not None:
            try:
                self._status_backend.remove_status_listener(self._status_cb)
            except Exception:
                pass
            self._status_cb = None

    # -------------------------------------------------------------- pay

    def _set_pay_sensitive(self, sensitive):
        for btn in (self.review_btn, self.qr_clip_btn, self.qr_file_btn):
            btn.set_sensitive(sensitive)

    def _on_review(self):
        run_pay_preflight(
            self.mw,
            self.invoice_row.get_text(),
            on_confirmed=self._pay_started,
            on_done=self._pay_finished,
        )

    def _pay_started(self):
        # HARD RULE: reached only from the confirm sheet's accepted path.
        self._set_pay_sensitive(False)

    def _pay_finished(self):
        self._set_pay_sensitive(True)
        self._refresh_balance()  # §3.4a: balance after payment

    # --------------------------------------------------------------- qr

    def _handle_qr_text(self, text):
        """§6.2: decoded text is NOT trusted — full §5.2 preflight, and the
        row shows exactly what will be paid."""
        invoice_str = run_pay_preflight(
            self.mw,
            text,
            on_confirmed=self._pay_started,
            on_done=self._pay_finished,
        )
        if invoice_str:
            self.invoice_row.set_text(invoice_str)

    def _on_qr_clip(self):
        clipboard = self.get_clipboard()
        clipboard.read_texture_async(None, None, self._on_clip_texture)

    def _on_clip_texture(self, clipboard, result, _user):
        texture = None
        try:
            texture = clipboard.read_texture_finish(result)
        except Exception:
            texture = None
        if texture is not None:
            try:
                pixbuf = Gdk.pixbuf_get_from_texture(texture)
                ok, data = pixbuf.save_to_bytes("png")
                if ok:
                    text = decode_qr_bytes(bytes(data.get_data()))
                    if text:
                        self._handle_qr_text(text)
                        return
            except Exception:
                pass
        # §6.2: clipboard holds text instead → treat as bolt11 candidate.
        try:
            text = clipboard.read_text()
        except Exception:
            text = None
        if text:
            self._handle_qr_text(text)
            return
        _toast(self.mw, "No QR code found in the clipboard")

    def _on_qr_file(self):
        dialog = Gtk.FileDialog()
        dialog.set_title("Scan from image file")
        try:
            filt = Gtk.FileFilter()
            filt.set_mime_types(
                ["image/png", "image/jpeg", "image/webp", "image/gif", "image/bmp"]
            )
            dialog.set_filters([filt])
        except Exception:
            pass
        dialog.open(self.get_root(), None, self._on_file_chosen)

    def _on_file_chosen(self, dialog, result, _user):
        try:
            gfile = dialog.open_finish(result)
        except Exception:
            return  # user cancelled
        if gfile is None:
            return
        text = decode_qr_file(gfile.get_path() or "")
        if not text:
            _toast(self.mw, "No QR code found in that image")
            return
        self._handle_qr_text(text)
