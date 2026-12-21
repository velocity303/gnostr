# LN Wallet UX v1 (`ln-wallet-ux-v1`)

- **Status:** v1 rev 2 — codification candidate. Incorporates LNW-REVIEW R1–R12 (PR #211 review) and the QR de-gate decision (James 2026-12-20). Camera section explicitly pending phone verification — see §6.4.
- **Author:** researcher (miku), 2026-12-21; rev 2 same day.
- **Implementation card:** `t_7ba0c4b5` (GNOSTR-WALLET) — its body is authoritative on scope and carries the HARD RULE (§5.4).
- **Builds on:** `zaps-payments-v1.md` (§1.4 wallet page seed, §2.5 quota UX, §3.2 NWC-in-libsecret, §3.3 ledger), GNOSTR-BOLT11 (`t_6b5e6159`, decode guard + confirm sheet, merged), `btc-backend-v1.md` (LND via `nostr-wallet-connect-lnd` bridge is the first live endpoint).
- **Repos reality check:** the NWC client already ships on main — `src/gnostr/wallet/{nwc,backend,budget,nip04,nwc_uri}.py` and `zaps/ui.py:wallet_backend_for()`. **This spec is a UX/onboarding layer on top of that client. It adds no protocol code and no new wallet call sites.**

```json
{
  "spec_id": "ln-wallet-ux-v1",
  "domain": "nostr",
  "claim": "A sidebar Wallet page + Settings connection management, layered on the existing NWC client and delegating every payment to the shipped, CI-pinned start_pay_invoice/_do_pay path as the single payment gate, gives gnostr full basic-LN UX with zero new protocol surface and zero new .pay_invoice() call sites.",
  "citations": ["NIP-47 (get_balance/pay_invoice)", "NIP-01", "zaps-payments-v1 §2.5/§3.2/§3.3", "GNOSTR-BOLT11 decode guard"],
  "code_contract": {
    "api_or_abi": "see §1-§6 element-by-element; new code: src/gnostr/ui/wallet_page.py, src/gnostr/ui/qr.py; payment entry point (reused, not new): ui/invoice_card.py::start_pay_invoice",
    "test_vectors": ["§9 V1-V6"],
    "standardness_vs_consensus": "NIP-47 is final; wallet capability varies (list_transactions) — v1 uses only get_balance/pay_invoice/get_info, which every NIP-47 bridge implements."
  },
  "open_questions": ["§12 — multi-connection v2, QR decode library pick (advisory spike; contract §6.1 stable), camera pipeline (pending phone verification)"]
}
```

---

## §0 Scope and non-goals

**Scope (v1):**
1. Sidebar **Wallet** page with three states: not-configured (onboarding), connecting, connected (balance/status/pay panel).
2. NWC connection management in Settings → Wallet: add (existing Save) + **remove** (new), libsecret storage, never logged.
3. Manual invoice pay flow: paste **or** QR-from-image → decode preview → explicit per-payment CONFIRM → pay → balance before/after. The pay half of this flow is the shipped `start_pay_invoice` path, reused verbatim (§5.2).
4. QR decode contract + baseline image paths (clipboard image, file picker); camera is an additive enhancement, gated off until phone-verified (§6).

**Non-goals (v1) — do not build:**
- Full wallet features: send-to-pubkey, submarine swaps, channel management, on-chain anything.
- **Any auto-pay of any kind** (no "remember and pay", no background retry that pays without a fresh confirm).
- No changes to the zap-without-confirm posture (zaps keep their own `ZapConfirmDialog`; this spec does not touch `zaps/ui.py` payment logic).
- Multi-connection wallet list (§12 Q1), remote transaction history via `list_transactions` (§12 Q4), LNURL (§6.3).
- A new payment flow function. The shipped `start_pay_invoice`/`_do_pay` path is the flow (§5.2, review R1).
- The external NIP-57 test target named in the implementation card must NOT appear in the repo, spec docs, test fixtures, or committed files — it is an external test target only.

---

## §1 Information architecture

### §1.1 Sidebar entry

`src/gnostr/ui/sidebar.py`, `Sidebar.__init__` `items` list: append one tuple after `("goals", ...)`:

```python
("wallet", "Wallet", "money"),
```

- **Icon stem, not full name (review R9):** the build loop renders `f"{icon}-symbolic"` (sidebar.py:66), so the tuple stores the bare stem `money` → icon `money-symbolic`. Do NOT copy the Goals tuple verbatim: it stores `money-symbolic`, which renders `money-symbolic-symbolic` (missing-icon fallback; its icon claim is unverified and is not precedent).
- **Always visible** (like `files`, unlike the opt-in `articles`/`goals` rows): the not-configured state is a first-class onboarding page (§4), so an empty-section objection does not apply.
- Duplicate icon with Goals is acceptable; Goals is hidden by default.

### §1.2 Page routing

- New module `src/gnostr/ui/wallet_page.py`, class `WalletPage(Gtk.Box)`, constructed as `WalletPage(main_window)`.
- MainWindow registers it in `main_stack` (`Adw.ViewStack`) under name `"wallet"` and routes `r_id == "wallet"` in `on_menu_selected` — same pattern as the `files` page.
- `WalletPage` owns an internal `Adw.Bin` whose child switches between the three state widgets (§2/§3/§4). State is recomputed by `WalletPage.refresh()`; call it on page entry (row activation) and after every payment/connection change.

### §1.3 Page header

`WalletPage` top row: `Adw.HeaderBar` with title "Wallet" and one end button:

| Element | Widget | Behavior |
|---|---|---|
| `refresh_btn` | `Gtk.Button(icon_name="view-refresh-symbolic")` | `WalletPage.refresh()`; disabled (`.set_sensitive(False)`) while a refresh is in flight |

### §1.4 Backend sharing (decision D-2)

The page MUST reuse the cached backend from `zaps/ui.py:wallet_backend_for(main_window)` (cached on `mw._zap_backend`) — never construct a second `NWCBackend` (two websockets, two keyring reads, split status). All keyring/NWC calls go through `key_manager.run_off_main` (the sync-D-Bus freeze lesson, dialogs.py:788).

**Cache invalidation requirement (currently missing on main):** after Settings **Save** (`on_save_wallet_settings`) or **Remove** (§2.3), `dialogs.py` must tear down the cache:

```python
backend = getattr(self.parent_window, "_zap_backend", None)
if backend is not None:
    backend.close()          # nwc.py:140
    self.parent_window._zap_backend = None
```

Without this, a saved URI change keeps zaps and the Wallet page on the stale socket.

---

## §2 NWC connection management (Settings → Wallet)

Everything below extends the existing `RelayPreferencesWindow._build_wallet_group` (dialogs.py:772). Existing rows stay exactly as they are: `nwc_uri_row` (`Adw.PasswordEntryRow`), `nwc_label_row`, `zap_budget_row` (`Adw.SpinRow` 1 000–10 000 000 step 1 000), `wallet_status_row` (live dot via `add_status_listener`, GNOSTR-NWC-RECONNECT pattern), Received group, Test + Save buttons.

### §2.1 Storage contract (unchanged, restated as invariant)

- URI: libsecret only — `NWCUriManager.save_uri/load_uri/delete_uri` (`key_manager.py:171`, schema `tech.livingonlinux.gnostr.NwcUri`, attribute `application=gnostr-nwc`). Never GSettings, never config JSON, never logs (§8).
- Label + budget: GSettings via `wallet/budget.py:wallet_get/wallet_set` — keys `nwc-connection-label` and `monthly-zap-budget-sats` (gschema.xml:113; the key `monthly_budget_sats()` reads).
- Validation on save: `wallet/nwc_uri.py:parse_nwc_uri(uri)` → `dict(wallet_pubkey, relay, secret, lud16|None)`, raises `NWCUriError`; existing toast `"Invalid NWC URI: {e}"` stays (the exception messages never contain the secret — verified: they name the missing/duplicate param only).

### §2.2 Single active connection (decision D-1)

v1 supports exactly **one** active connection. The card's "add/remove connection strings" is satisfied by Save (add/replace) + Remove (§2.3). Rationale: `wallet_backend_for` and the whole zap path assume one URI; a connection list would fork that path for zero v1 benefit (Ponytail). Multi-connection is §12 Q1.

### §2.3 Remove connection (new)

In the existing Test/Save `Adw.ActionRow` box, add a third button **before** Test:

| Element | Widget | Behavior |
|---|---|---|
| `remove_btn` | `Gtk.Button(label="Remove")`, css `["destructive-action"]` | opens `Adw.AlertDialog` primary "Remove wallet connection?", body "gnostr will forget this NWC connection string. Your wallet itself is unaffected." Confirm button "Remove" |

On confirm, in order: `run_off_main(NWCUriManager.delete_uri, ...)` → on success `wallet_set("nwc-connection-label", "")`, clear `nwc_uri_row`/`nwc_label_row`, apply §1.4 cache teardown, `add_toast(Adw.Toast(title="Wallet connection removed"))`. On `delete_uri()` False: toast `"Could not remove — keyring unavailable"`, change nothing else.

---

## §3 Wallet page — connected state

Shown when `NWCUriManager.load_uri()` returned a URI (checked off-thread on first page entry; cache the boolean on the page). Layout, top to bottom, inside a `Gtk.ScrolledWindow`:

### §3.1 Balance card

`Adw.PreferencesGroup` title "Balance":

| Element | Widget | Content |
|---|---|---|
| `balance_label` | `Gtk.Label`, css `["title-1"]` | `f"{sats:,} sats"` — sats = `get_balance()["balance_msat"] // 1000` (floor; `get_balance()` returns the dict `{"balance_msat": int}` — backend.py:94; NIP-47 `get_balance` returns msat). While loading: `"…"`. On `WalletError`: `"unavailable"` + tooltip = `_pay_error_copy`-style message |
| `balance_sub_label` | `Gtk.Label`, css `["dim-label"]` | `f"via {relay_host} · wallet {pubkey[:8]}…{pubkey[-4:]}"` — `relay_host`/`pubkey` from `parse_nwc_uri` (never re-parse the URI on the main thread; parse inside the off-main worker). Append `f" · {lud16}"` when lud16 present |
| `status_dot` | `Gtk.Label("●")` | same three-state markup as dialogs.py `_refresh_wallet_status` (ok `#2ec27e` / error `#e01b24` / unknown `#9a9996`), driven by `backend.add_status_listener` (add on state build, remove on `destroy`) |

### §3.2 Budget meter

`Adw.PreferencesGroup` title "This month":

| Element | Widget | Content |
|---|---|---|
| `budget_bar` | `Adw.ProgressBar` | `fraction = min(1.0, spent / budget)` |
| `budget_label` | `Gtk.Label`, css `["dim-label"]` | `f"Spent {spent:,} of {budget:,} sats"` — `month_spent_sats(db)`, `monthly_budget_sats()` |

The meter covers **all** gnostr payments (zaps and manual invoice pays share one ledger — decision D-4, §5.3).

### §3.3 Pay-an-invoice group

`Adw.PreferencesGroup` title "Pay an invoice", description "Paste a Lightning invoice or load one from a QR image. Nothing is paid until you confirm.":

| Element | Widget | Behavior |
|---|---|---|
| `invoice_row` | `Adw.EntryRow(title="Lightning invoice (lnbc…)")` | accepts pasted bolt11; `show_apply_icon` default |
| `review_btn` | `Gtk.Button(label="Review payment")`, css `["suggested-action"]` | starts §5 flow with `invoice_row.get_text().strip()` |
| `qr_clip_btn` | `Gtk.Button(label="Paste QR from clipboard")` | §6.2 |
| `qr_file_btn` | `Gtk.Button(label="Scan from image file…")` | §6.2 |
| `qr_cam_btn` | `Gtk.Button(label="Scan with camera")` | **hidden unless GSettings `wallet-camera-qr` is true** (§6.4; default false → invisible in v1) |

### §3.4 Refresh affordances

Balance + meter refresh: (a) on page entry, (b) `refresh_btn`, (c) after every successful payment (via `on_done` of §5.2), (d) on status-listener transition to connected. All off-main via `run_off_main`; a refresh already in flight is coalesced (one in-flight worker max).

### §3.5 Connecting / error states

- **Connecting** (URI present, backend not yet connected): centered `Adw.Spinner` + label `"Connecting to wallet…"`. If not connected after the backend's connect timeout (`WalletTimeoutError`), fall to error state.
- **Disconnected/error**: `Adw.Banner` (title `"Wallet connection lost"`, button `"Retry"` → §3.4 refresh). The page stays usable (paste + review still work; a pay attempt on a dead socket surfaces `WalletTimeoutError` copy via §7).

---

## §5 Invoice pay flow

### §5.1 Entry points

Two, converging on one gate:
1. **Wallet page** (§3.3): `invoice_row` text or a QR-decoded string (§6) → §5.2 preflight → `start_pay_invoice`.
2. **In-post invoices**: existing `InvoiceCard` path (`ui/invoice_card.py`) — already calls `start_pay_invoice`; unchanged by this spec, named here so the single-gate claim in §5.4 is complete.

### §5.2 Flow — delegate to the shipped `start_pay_invoice` (review R1)

**No new payment flow.** The wallet page adds only a thin preflight, then calls the shipped entry point:

```python
# ui/invoice_card.py:394 (shipped; reuse verbatim)
start_pay_invoice(main_window, invoice_str, decoded, on_confirmed=None, on_done=None)
```

Wallet-page preflight (in `wallet_page.py`, before calling it):

0. **Normalize:** strip surrounding whitespace and a leading `lightning:` prefix (case-insensitive) — wallets commonly render `lightning:lnbc…` URIs and the guard below must see the bare bolt11 (review R10).
1. `BOLT11_RE` guard (`zaps/bolt11.py`). No match → toast `"That doesn't look like a Lightning invoice"`; stop.
2. `decode_invoice(invoice_str)` → `decoded` dict with keys `{network, amount_msat, amount_sat, timestamp, payment_hash, description, expiry_s}` (review R7 — there is **no** `pubkey` key; `expiry_s` defaults to 3600 when the `x` field is absent). On `ValueError` → toast `"Could not read that invoice"`; stop.
3. `is_expired(decoded)` → toast `"That invoice has expired"`; stop. **No dialog opens for expired invoices.** (`start_pay_invoice` re-checks expiry at sheet-present and again at the pay hop — this pre-check only saves the user a doomed dialog.)
4. `start_pay_invoice(mw, invoice_str, decoded, on_confirmed=self._pay_started, on_done=self._pay_finished)`.

Everything downstream is **shipped behavior, not new code** (cited so code-cat does not re-implement it):

- Lazy backend via `wallet_backend_for` (§1.4 cache); no backend → toast `"No wallet connected — add a NWC connection in Settings → Wallet"`.
- `InvoiceConfirmDialog` (ui/invoice_card.py:222) presents **amount, expiry, memo, and the amount entry for zero-amount invoices — it shows no recipient field** (review R8). It emits exactly one answer; it never touches the wallet.
- `on_answer(True)` → expiry re-check at the pay hop → `_do_pay(mw, backend, invoice_str, dialog.confirmed_amount_msat)` (invoice_card.py:448). `confirmed_amount_msat` is the invoice amount, or typed-sats × 1000 for zero-amount invoices (invoice_card.py:239, 328), and `_do_pay` passes it as `backend.pay_invoice(invoice_str, amount_msat)` (invoice_card.py:491; NIP-47 `amount_msat` param nwc.py:530-532) — this is what makes zero-amount invoices payable (review R2).
- `_do_pay` runs the soft budget gate **before** the request (`check_budget` → `_quota_toast`; a doomed request is never fired — zaps-payments-v1 §2.5).
- `NWCBackend.pay_invoice` (nwc.py:493) applies its own guards: persisted paid-set no-op, per-invoice in-flight lock, lookup-before-pay, client soft budget.
- **Ledger:** `NWCBackend._record_paid` (nwc.py:541) writes the zap ledger from inside `pay_invoice` (nwc.py:513, 534). The UI **must not** call `budget.record_payment` for a manual pay — a second write would double-count the budget meter (review R3).
- Result toast (shipped copy, do not fork): `result["already_paid"]` → `"Invoice was already paid (double-pay guard)"`; success → `"Invoice paid ✓"` (+ fee tail); failure → `_pay_error_copy(exc)` (invoice_card.py:95, 502-509).
- Wallet-page hooks: `on_confirmed` → disable the pay affordance while the payment is in flight; `on_done` → re-enable + §3.4 refresh. Balance-before is the panel value visible at review time (the dialog is modal over the page); balance-after rides the §3.4 refresh. That satisfies the card's "balance shown before/after" without a bespoke diff widget and without a second balance read racing the payment.

### §5.3 One ledger, one budget (decision D-4, corrected per review R3)

Manual pays land in the same append-only ledger as zaps **automatically**, because `NWCBackend._record_paid` records every successful `pay_invoice` inside the backend (nwc.py:513/534/541). §3.2's meter and `check_budget` therefore cover every sat gnostr spends. There is no UI-side `record_payment` call in v1 — adding one would double-count (budget.py is append-only with no dedup). No separate "manual payment budget" exists in v1.

### §5.4 HARD RULE (verbatim from the card; normative)

> NEVER initiate any payment without the user's explicit confirmation for that specific payment. No auto-pay, no zap-without-confirm changes. Unit test proves the confirm gate.

Protocol-level enforcement points:
- The **only** code path from the wallet page to `backend.pay_invoice()` is `review_btn` → §5.2 preflight → `start_pay_invoice` → `on_answer(True)` → `_do_pay` — the shipped single call site (invoice_card.py:491), pinned by the existing tier-1 source-pin test (`tests/test_bolt11_card`). The wallet page introduces **zero** new `.pay_invoice(` call sites (T2). There is no timer, no retry-that-pays, no batch pay.
- Payment retry after `WalletTimeoutError` re-opens a **fresh** `InvoiceConfirmDialog` — a timeout may mean the wallet already paid. The double-pay protection is the shipped lookup-before-pay guard inside `NWCBackend.pay_invoice` (nwc.py:506-517: `lookup_invoice` first; a settled invoice returns `already_paid=True` as a no-op — plus the persisted paid set and the in-flight lock), so a re-confirmed retry cannot double-charge; the toast then reads `"Invoice was already paid (double-pay guard)"`.
- Test requirement: §9 T1 + T2.

---

## §6 QR

**OPTIMISTIC PATH (James 2026-12-20, normative):** QR is additive, never a blocker. The fallback ladder (clipboard image → file picker → manual paste) is the BASELINE pay flow; camera QR is an enhancement layered on top with whatever the spike proves.

**QR DE-GATE (James 2026-12-20, normative):** LNW-QR-SPIKE (`t_96719fe0`) is **advisory** for this spec, not a gate. The fallback ladder is the codified v1 baseline as written here; camera stays gated off (§6.4) pending Librem 5 phone verification by James. The §6.1 decode contract is stable regardless of library pick; when the spike lands, its recommendation is recorded against §6.1 in a follow-up doc PR — this spec does not wait for it.

### §6.1 Decode contract (decision D-5)

New module `src/gnostr/ui/qr.py`, stdlib-only public surface:

```python
def decode_qr_bytes(data: bytes) -> str | None:
    """Decode the first QR symbol in image bytes. Returns the decoded text
    or None. MUST NOT raise on garbage input."""

def decode_qr_file(path: str) -> str | None: ...
```

The **library pick is pending LNW-QR-SPIKE (advisory — see de-gate note above)**. Candidates as ranked at spec time:
- `pyzbar` — light, but needs the system `zbar` shared library (Flatpak dependency question — spike must answer).
- `opencv` (`cv2.QRCodeDetector`) — no system dep, but the wheel is ~60 MB — **flagged per Ponytail cost rule**; acceptable only if pyzbar packaging fails.
- `qreader` — rejected at spec time: pulls PyTorch (hundreds of MB) for a decode job OpenCV does natively.
- Headless CI requirement: the image-file decode path must run with no display (spike constraint; §9 T6 runs headless).

### §6.2 Baseline affordances (ship in v1)

| Button | Behavior |
|---|---|
| `qr_clip_btn` "Paste QR from clipboard" | Read clipboard image (`Gdk.Clipboard.read_texture_async` → PNG bytes via `Gdk.Pixbuf`; if the clipboard holds text instead, treat the text as a bolt11 candidate directly). No image / no QR → toast `"No QR code found in the clipboard"`. |
| `qr_file_btn` "Scan from image file…" | `Gtk.FileDialog` open, filter `image/*`. Decode failure → toast `"No QR code found in that image"`. |

Decoded string handling (both buttons and camera): run it through §5.2 from step 0 (prefix strip + `BOLT11_RE` guard — so a QR carrying non-invoice text gets the same `"That doesn't look like a Lightning invoice"` toast; LNURL and `nostr:` URIs are explicitly out of scope). On success, also populate `invoice_row` with the normalized string so the user sees exactly what will be paid.

Manual paste (`invoice_row`) remains available unconditionally — the ladder's floor.

### §6.3 What QR is NOT

No LNURL-pay flow, no NIP-19 profile QRs, no contact URIs. A QR that decodes to anything other than a bolt11 gets the plain toast above. Full stop in v1. (gnostr already ships an LNURL-pay client for zap targets — `zaps/lnurl.py` — but that path is unrelated to QR input and is not touched by this spec.)

### §6.4 Camera (enhancement — PENDING PHONE VERIFICATION)

The camera access path on the Librem 5 / phosh (pipeline, permissions, flatpak device access) is **pending phone verification** — LNW-QR-SPIKE had not concluded when this spec shipped, and per the OPTIMISTIC PATH the rest of the spec does not wait for it.

Normative gate:
- New GSettings key `wallet-camera-qr` (boolean, **default false**).
- `qr_cam_btn` is `set_visible(False)` unless the key is true. In v1 as merged, the button is invisible everywhere.
- A follow-up card after the spike + a Librem 5 verification run flips the default and specs the live-preview widget **then**, against this same decode contract (§6.1) and this same pay flow (§5.2 — camera frames feed a decoded string into step 0; the confirm gate is identical).
- No camera code, no GStreamer import, no camera permission request may land in v1.

---

## §7 Error & quota UX

Reuse, never fork:

| Condition | Surface |
|---|---|
| `QuotaExceededError` (soft cap) | `_quota_toast(mw)` verbatim — "monthly zap budget reached" + "Budget settings" button (zaps-payments-v1 §2.5: terminal UX, no silent retry) |
| `InsufficientBalanceError` | toast from `_pay_error_copy` |
| `WalletTimeoutError` | toast from `_pay_error_copy`; retry re-confirms (§5.4) |
| `PaymentFailedError` (NIP-47 `PAYMENT_FAILED` / `PAYMENT_EXPIRED` → `ERROR_CODE_MAP`, backend.py:59-66) | toast from `_pay_error_copy` (`"Payment failed: {message}"`); never auto-retry a spend |
| `WalletCapabilityError` | toast from `_pay_error_copy` (means the bridge doesn't implement the NIP-47 method — v1 uses only methods every bridge has) |
| Keyring unavailable | toasts already specified at each call site (Save §2.1, Remove §2.3) |
| Connection lost | §3.5 banner + dot |

Note: `NWCBackend.pay_invoice` runs `lookup_invoice` before paying (nwc.py:506-510); a failing lookup degrades gracefully (the pay proceeds — the wallet's own double-pay guard remains). No UI handling needed.

---

## §8 Security invariants (normative)

1. The NWC URI (and its `secret` param) never appears in: logs/stdout, GSettings, toasts, `Adw.Dialog` bodies, crash reports, committed files, or test fixtures. `parse_nwc_uri` error strings are safe (param names only) — keep it that way.
2. URI storage is libsecret-only (§2.1); all keyring I/O off the main thread (`run_off_main`).
3. No payment without per-payment confirm (§5.4). No auto-pay anywhere, ever.
4. v1 requests no new device permissions (camera gated off, §6.4).
5. All example invoices in docs/tests are TEST-node invoices (`lnbcrt…` regtest prefix or clearly fake). No real LND credentials (macaroons, hostnames) in the repo — same rule as `zaps-payments-v1`.

---

## §9 Test requirements

All in `tests/`, headless (no display needed; GTK widgets construct without a realized window per existing test patterns).

- **T1 — HARD RULE confirm gate (mandatory).** Stub `NWCBackend` counting `pay_invoice` calls. Drive the wallet page `review_btn` (valid bolt11 fixture): assert 0 calls while `InvoiceConfirmDialog` is open; simulate `on_answer(False)` → still 0; re-run, `on_answer(True)` → exactly 1. Mirror the `InvoiceCard.pay_confirms` counter pattern (ui/invoice_card.py:116). Because the flow is the shipped `start_pay_invoice` (R1), T1 may drive that function directly — same assertions.
- **T2 — static call-site guard.** The set of `.pay_invoice(` call sites under `src/gnostr` is exactly `{ui/invoice_card.py, zaps/send.py}` (the two shipped sites: invoice_card.py:491, zaps/send.py:149). Additionally assert `ui/wallet_page.py` contains **zero** `.pay_invoice(` calls — the wallet page pays only through `start_pay_invoice` (R1/R4). Any new call site fails the test.
- **T3 — URI parse:** V1 below.
- **T4 — balance + meter math:** V2, V3.
- **T5 — expired invoice:** §5.2 step 3 pre-check — no dialog constructed (spy), toast path taken.
- **T6 — QR round-trip (headless):** generate PNG with `segno` (already a dependency — QR *display* ships today via `InvoiceQRDialog`), write to tmp file, `decode_qr_file` returns the exact payload; garbage bytes → `None`, no raise. Skips with a clear reason only if the spike's decode lib is unavailable in the CI image.
- **T7 — Remove flow:** stub keyring; confirm → `delete_uri` called, label cleared, `_zap_backend` None + `close()` called, page state → onboarding.
- **T8 — cache invalidation on Save:** after `on_save_wallet_settings` with a changed URI, `mw._zap_backend is None`.

### Test vectors

**V1 — `parse_nwc_uri`** (test-only URI; all-zero secret, never a live credential):

```
input:  nostr+walletconnect://7e657c440cf63300c04a8dd33391ac477c4cb8cf31138305c80110e7d0d06a07?relay=wss%3A%2F%2Frelay.damus.io&secret=0000000000000000000000000000000000000000000000000000000000000000&lud16=alice%40example.com
expect: wallet_pubkey == "7e657c440cf63300c04a8dd33391ac477c4cb8cf31138305c80110e7d0d06a07"
        relay == "wss://relay.damus.io"
        secret == "0000…0000" (64 zeros)
        lud16 == "alice@example.com"
reject: missing secret → NWCUriError("missing secret param")
reject: relay=wss://relay.damus.io&relay=wss://other → NWCUriError("duplicate relay param")
```

**V2 — msat→sats:** `get_balance()` returns `{"balance_msat": 123456789}` → display `123,456 sats` (dict access `["balance_msat"]`, floor division, thousands separator).

**V3 — budget meter:** spent `25000`, budget `100000` → `fraction == 0.25`, label `"Spent 25,000 of 100,000 sats"`.

**V4 — HARD RULE sequence:** T1's assertion triple: `(calls_after_review, calls_after_cancel) == (0, 0)` and `(calls_after_review, calls_after_confirm) == (0, 1)`.

**V5 — QR round-trip:** `segno.make(V5_PAYLOAD).png()` written to a tmp file → `decode_qr_file` returns `V5_PAYLOAD` byte-exact, where `V5_PAYLOAD = "lnbcrt10n1p3sjq0zpp5dummy000000000000000000000000000000000000000000000000000000000000000000000000000000000"` (fake, regtest prefix).

**V6 — zero-amount invoice:** `decode_invoice` amount_msat `0` → dialog shows amount entry; the typed amount reaches the wallet as `amount_msat` (user types `25 000` sats → `backend.pay_invoice(invoice, 25_000_000)` — T1 variant asserts the passthrough via `confirmed_amount_msat`).

---

## §10 Acceptance criteria

1. Spec merged to `main` as `docs/specs/ln-wallet-ux-v1.md` (this document).
2. Implementation (card `t_7ba0c4b5`) lands with: sidebar Wallet row; three page states; Settings add/remove; pay flow through `start_pay_invoice`/`InvoiceConfirmDialog`; baseline QR ladder; camera button invisible by default.
3. T1–T8 green in CI (T6 may skip only per its stated condition).
4. Zero new payment paths outside the confirm gate (T2).
5. QR decision recorded: fallback ladder is the codified baseline (de-gated per James 2026-12-20); decode contract fixed in §6.1; library pick recorded when the advisory spike lands; camera marked pending phone verification (§6.4) — this is the recorded decision with rationale, per the OPTIMISTIC PATH note.
6. satoshi review (LNW-REVIEW R1–R12) incorporated — per-item dispositions in the PR #211 body.

## §11 GSettings additions

| key | type | default | used by |
|---|---|---|---|
| `wallet-camera-qr` | bool | `false` | §6.4 camera gate |

(`nwc-connection-label` and `monthly-zap-budget-sats` — gschema.xml:113 — already exist.)

## §12 Open questions (code-cat may push back only on these)

1. **Multi-connection wallets (v2):** list UI, per-connection active pick, `wallet_backend_for` keyed by connection id. Deferred deliberately (§2.2).
2. **QR decode library:** pending LNW-QR-SPIKE, which is **advisory** (§6 de-gate note): the spike is not a merge gate for this spec. Contract §6.1 is stable regardless of pick; record the choice here in a follow-up doc PR when the spike lands.
3. **Camera pipeline:** pending Librem 5 phone verification (§6.4). Spec the preview widget only after a verified capture path exists.
4. **Remote history via `list_transactions`:** capability varies across bridges; v1 shows the local ledger only (Received group in Settings already covers incoming zaps).
5. ~~Budget key naming~~ **CLOSED (review R12):** the GSettings key is `monthly-zap-budget-sats` (gschema.xml:113), read by `monthly_budget_sats()`. §2.1/§3.2 updated accordingly.

---

## Revision history

- **rev 2 (2026-12-21):** incorporates LNW-REVIEW R1–R12 (PR #211 review against main @ 0f65cef): §5.2 rewritten to delegate to the shipped `start_pay_invoice`/`_do_pay` path (R1, R2, R6); UI-side ledger write deleted (R3); T2 call-site set corrected to `{ui/invoice_card.py, zaps/send.py}` + wallet_page zero-call-site assertion (R4); `get_balance()` dict shape (R5); decode field list corrected (R7); dialog-field claim corrected (R8); sidebar icon stem fixed to `money` (R9); `lightning:` prefix strip added (R10); `PaymentFailedError` row added (R11); budget key closed (R12). QR de-gate decision recorded (§6, §6.4, §12 Q2).
- **rev 1 (2026-12-21):** initial spec as PR #211.
