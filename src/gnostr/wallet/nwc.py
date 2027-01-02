"""NWCBackend — NIP-47 Nostr Wallet Connect client (spec zaps-payments-v1 §2).

Separate websocket connection to the URI's relay (NIP-47 mandates requests/
responses flow there — NOT the social relay pool). Requests are kind 23194
signed by the connection secret (never the main nsec, §3.1), responses are
kind 23195 matched by `e` tag, 30 s timeout -> WALLET_TIMEOUT.

Encryption: NIP-44 v2 preferred; NIP-04 legacy only when the wallet's
kind-13194 info event lacks nip44_v2 (or no info event at all). Once a
nip44 negotiation is persisted for a wallet pubkey, a withheld info event
cannot force a silent downgrade unless allow_nip04_fallback is set.

The websocket transport is injectable (`transport_factory`) so tests run a
fake wallet service without touching the network; the default transport
reuses the same websocket-client + SOCKS-proxy stack as client.py.

All public methods are blocking and MUST be called off the main thread
(executor pattern from renderer.py VideoPlayer); `call_async` wraps that.
"""

import base64
import concurrent.futures
import json
import logging
import threading
import time

from gnostr import nip44, nostr_utils
from gnostr.verify import verify_event
from gnostr.wallet import nip04
from gnostr.wallet.backend import (InsufficientBalanceError,  # noqa: E402
                                   PaymentFailedError, QuotaExceededError,
                                   WalletBackend, WalletCapabilityError,
                                   WalletError, WalletTimeoutError,
                                   error_from_response)
from gnostr.wallet.budget import (bolt11_amount_sats, month_key,
                                  record_payment)
from gnostr.wallet.nwc_uri import parse_nwc_uri

logger = logging.getLogger(__name__)

NWC_INFO_KIND = 13194
NWC_REQUEST_KIND = 23194
NWC_RESPONSE_KIND = 23195
NWC_TIMEOUT_S = 30.0

# GNOSTR-NWC-RECONNECT: keepalive ping cadence. Relays drop idle websockets
# (blade17 killed the NWC socket after ~12 h idle); websocket-client sends a
# ping frame every NWC_PING_INTERVAL_S and closes the socket when the pong
# misses NWC_PING_TIMEOUT_S, which routes into the close handler below.
NWC_PING_INTERVAL_S = 30
NWC_PING_TIMEOUT_S = 10

# v1 method surface (spec §2.2 "v1 required methods"); anything else is
# refused client-side before it can leak onto the wire.
V1_METHODS = frozenset(
    {
        "pay_invoice",
        "make_invoice",
        "get_balance",
        "lookup_invoice",
        "get_info",
        "list_transactions",
    }
)

_executor = concurrent.futures.ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="nwc"
)


def _is_connection_closed(exc):
    """True when an exception means 'the socket is gone' (websocket-client
    raises WebSocketConnectionClosedException('Connection is already closed.')
    on send over a dead socket; a raw OSError/broken pipe can also surface)."""
    if isinstance(exc, OSError):
        return True
    return "closed" in str(exc).lower() or "WebSocket" in type(exc).__name__


class _WsTransport:
    """Default transport: websocket-client WebSocketApp on a daemon thread,
    same shape as client.py RelayConnection (incl. SOCKS proxy kwargs so an
    .onion NWC relay works over the opt-in tor proxy).

    GNOSTR-NWC-RECONNECT: on_close/on_error are wired to `on_closed` so the
    backend clears its connected state the moment the relay drops the socket
    (idle timeout, ping timeout, network blip) instead of latching a stale
    green dot forever. run_forever gets ping keepalive so idle sockets
    survive relay idle-timeouts in the first place."""

    def __init__(self, url, on_event, on_connected=None, on_closed=None):
        self.url = url
        self.on_event = on_event
        self.on_connected = on_connected
        self.on_closed = on_closed
        self._ws = None
        self._thread = None

    def start(self):
        import websocket  # deferred: not needed by fake-transport tests

        def on_msg(ws, m):
            try:
                d = json.loads(m)
            except (ValueError, TypeError):
                return
            if isinstance(d, list) and d and d[0] == "EVENT" and len(d) >= 3:
                self.on_event(d[2])

        def on_open(ws):
            if self.on_connected:
                self.on_connected()

        def on_dead(_ws, *_args):
            # on_close and on_error both route here: the socket is gone (or
            # errored into going); the backend must stop trusting _connected.
            if self.on_closed:
                self.on_closed()

        self._ws = websocket.WebSocketApp(
            self.url,
            on_message=on_msg,
            on_open=on_open,
            on_close=on_dead,
            on_error=on_dead,
        )
        from gnostr import proxy_settings

        kwargs = proxy_settings.socks_proxy_kwargs()
        # keepalive: ping every NWC_PING_INTERVAL_S; a missing pong within
        # NWC_PING_TIMEOUT_S closes the socket -> on_dead -> clean reconnect
        kwargs.setdefault("ping_interval", NWC_PING_INTERVAL_S)
        kwargs.setdefault("ping_timeout", NWC_PING_TIMEOUT_S)
        self._thread = threading.Thread(
            target=self._ws.run_forever,
            kwargs=kwargs,
            daemon=True,
        )
        self._thread.start()

    def send(self, payload):
        self._ws.send(json.dumps(payload))

    def close(self):
        if self._ws:
            try:
                self._ws.close()
            except Exception:
                pass


class NWCBackend(WalletBackend):
    """One connection = one wallet service. `db` (optional) enables the
    §3.3 double-pay guards + §2.5 budget ledger persistence."""

    def __init__(
        self,
        uri,
        db=None,
        timeout_s=NWC_TIMEOUT_S,
        transport_factory=None,
        budget_sats=None,
        allow_nip04_fallback=False,
    ):
        self.cfg = parse_nwc_uri(uri)
        self.secret = self.cfg["secret"]
        self.client_pubkey = nostr_utils.get_public_key(self.secret)
        self.wallet_pubkey = self.cfg["wallet_pubkey"]
        self.relay_url = self.cfg["relay"]
        self.db = db
        self.timeout_s = timeout_s
        self._budget_sats = budget_sats
        self._transport_factory = transport_factory or _WsTransport
        self._transport = None
        self._connected = threading.Event()
        self._lock = threading.Lock()
        # GNOSTR-NWC-RECONNECT: connection generation — a close callback from
        # a superseded transport must not clear the NEW connection's state.
        self._gen = 0
        # callables notified with bool on every connect/close transition
        # (Settings live status dot); guarded by _lock.
        self._status_listeners = []
        # bolt11 -> threading.Lock (in-flight pay guard, §3.3)
        self._inflight = {}
        self._inflight_guard = threading.Lock()
        # GNOSTR-MONEY-BUDGET: stale-pending sweep re-entrance guard
        self._sweeping = False
        # request event id -> threading.Event + result slot
        self._pending = {}
        self._info = None  # cached get_info DTO
        self._capabilities = None  # advertised method list (None = unknown)
        self._encryption = None  # "nip44" | "nip04"
        # MONEY-NWC-PROTO: explicit opt-in for the legacy NIP-04 fallback
        # when a previously negotiated nip44 wallet withholds its info event.
        self._allow_nip04_fallback = allow_nip04_fallback
        self._nip04_raw_key = False  # pynostr-era wallets key nip04 with raw x
        self._info_waiter = None

    # -- connection lifecycle --------------------------------------------------

    @property
    def is_connected(self):
        """Live socket state — False the moment the relay drops the socket
        (not a one-shot on_open latch that lies green for hours)."""
        return self._connected.is_set()

    def add_status_listener(self, cb):
        """cb(connected: bool) fires on every connect/close transition. May
        be invoked from the websocket thread — callers hop to main
        themselves (GLib.idle_add)."""
        with self._lock:
            self._status_listeners.append(cb)
        return cb

    def remove_status_listener(self, cb):
        with self._lock:
            try:
                self._status_listeners.remove(cb)
            except ValueError:
                pass

    def _notify_status(self, connected):
        with self._lock:
            listeners = list(self._status_listeners)
        for cb in listeners:
            try:
                cb(connected)
            except Exception:
                logger.exception("NWC status listener failed")

    def connect(self, timeout_s=10.0):
        """Open the NWC relay connection and block until it is live.

        GNOSTR-NWC-RECONNECT: when the relay drops the socket, _on_closed
        clears _connected, so the next call() rebuilds the connection here
        transparently — a zap after hours of idle reconnects instead of
        dying with 'Connection is already closed'."""
        if self._transport is not None and self._connected.is_set():
            return
        self._connected.clear()
        self._gen += 1
        gen = self._gen
        self._transport = self._transport_factory(
            self.relay_url,
            self._on_event,
            lambda: self._on_connected(gen),
            on_closed=lambda: self._on_closed(gen),
        )
        self._transport.start()
        if not self._connected.wait(timeout_s):
            raise WalletError("NWC relay connect timed out", code="WALLET_TIMEOUT")
        # GNOSTR-MONEY-BUDGET: stale-pending sweep — reconcile reservations
        # a crash/power-off left between pay_invoice and _record_paid.
        self._reconcile_pending()

    def close(self):
        if self._transport:
            self._transport.close()
        self._transport = None
        self._on_closed()

    def _on_connected(self, gen=None):
        if gen is not None and gen != self._gen:
            return  # stale open from a superseded connection
        self._connected.set()
        self._notify_status(True)

    def _on_closed(self, gen=None):
        """The relay dropped the socket (idle timeout, ping timeout, network
        error) or close() ran. Clear connected state so the Settings dot
        goes grey and the next connect() rebuilds the transport. Idempotent;
        a close from a superseded generation is ignored."""
        if gen is not None and gen != self._gen:
            return
        was = self._connected.is_set()
        self._connected.clear()
        if was:
            logger.info("NWC relay connection closed")
        self._notify_status(False)

    def _send(self, frames):
        """Send frames on the live transport with ONE self-heal
        (GNOSTR-NWC-RECONNECT scope 2): if the socket died between connect()
        and send() (close callback races the write), log it, clear state,
        reconnect once and resend the whole batch — the REQ sub and the
        request EVENT must go out on the SAME socket, so they retry as a
        unit. Only surfaces the error if the retry also fails."""
        try:
            for frame in frames:
                self._transport.send(frame)
        except Exception as e:
            if not _is_connection_closed(e):
                raise
            logger.warning(
                "NWC send failed (%s: %s); reconnecting and retrying once",
                type(e).__name__,
                e,
            )
            self._on_closed()
            self.connect()
            try:
                for frame in frames:
                    self._transport.send(frame)
            except Exception:
                logger.exception("NWC send failed again after reconnect")
                raise

    def _on_event(self, event):
        if not isinstance(event, dict):
            return
        # AUDIT-SEC: NWC relay events bypass NostrClient._ingest_event —
        # verify id + BIP-340 sig before any kind-specific handling. A
        # compromised NWC relay could otherwise spoof a 23195 "settled":
        # true or forge a 13194 to downgrade nip44_v2 -> nip04.
        if not verify_event(event):
            return
        kind = event.get("kind")
        if kind == NWC_RESPONSE_KIND:
            req_id = _tag_value(event, "e")
            with self._lock:
                slot = self._pending.get(req_id)
            if slot is not None:
                slot["event"] = event
                slot["done"].set()
        elif kind == NWC_INFO_KIND and event.get("pubkey") == self.wallet_pubkey:
            self._apply_info_event(event)
            waiter = getattr(self, "_info_waiter", None)
            if waiter:
                waiter(event)

    # -- capability gate ---------------------------------------------------------

    def _apply_info_event(self, event):
        methods = (event.get("content") or "").split()
        enc_tag = _tag_value(event, "encryption")
        enc = enc_tag or ""
        self._capabilities = methods
        self._encryption = "nip04" if "nip44_v2" not in enc else "nip44"
        # A wallet with no encryption tag predates NIP-47 v2 capability
        # advertising; the pynostr-era legacy wallets (LNbits nwcprovider)
        # also key NIP-04 with the raw ECDH x (no sha256).
        self._nip04_raw_key = not enc_tag
        self._persist_encryption()
        # NIP-47 info content varies by wallet: JSON object (alias/color) or a
        # bare space-separated method list (fixture form). Accept both.
        try:
            content = json.loads(event.get("content") or "{}")
        except (ValueError, TypeError):
            content = {}
        if isinstance(content, dict) and content.get("alias"):
            self._info = {
                "alias": content.get("alias", ""),
                "color": content.get("color", ""),
                "methods": methods,
                "network": content.get("network", "bitcoin"),
            }
        else:
            self._info = {
                "alias": "",
                "color": "",
                "methods": methods,
                "network": "bitcoin",
            }

    # MONEY-NWC-PROTO: negotiated-encryption record. A malicious NWC relay can
    # force the malleable, unauthenticated NIP-04 path (AES-CBC, padding-oracle
    # surface) simply by withholding the kind-13194 info event, so the
    # negotiation is persisted per wallet pubkey (client_state kv) and a
    # previously observed nip44 is never silently downgraded.
    def _negotiation_kv_key(self):
        return f"nwc-encryption:{self.wallet_pubkey}"

    def _remembered_encryption(self):
        if self.db is None:
            return None
        try:
            return self.db._kv_get(self._negotiation_kv_key())
        except Exception:
            return None

    def _persist_encryption(self):
        if self.db is None or not self._encryption:
            return
        try:
            self.db._kv_set(self._negotiation_kv_key(), self._encryption)
        except Exception:
            pass

    def fetch_info_event(self, timeout_s=None):
        """REQ the kind-13194 info event (snapshot). Returns the DTO or None
        when the wallet publishes none (-> legacy nip04 assumption)."""
        self.connect()
        done = threading.Event()
        slot = {"event": None, "done": done}

        def on_info(event):
            slot["event"] = event
            done.set()

        self._info_waiter = on_info
        self._send(
            [
                [
                    "REQ",
                    "nwc-info",
                    {
                        "kinds": [NWC_INFO_KIND],
                        "authors": [self.wallet_pubkey],
                        "limit": 1,
                    },
                ]
            ]
        )
        got = done.wait(timeout_s or self.timeout_s)
        self._info_waiter = None
        event = slot["event"] if got else None
        if event is None:
            remembered = self._remembered_encryption()
            if remembered == "nip44" and not self._allow_nip04_fallback:
                # MONEY-NWC-PROTO: this wallet was previously observed speaking
                # nip44. A relay that withholds the info event must not be able
                # to force the malleable unauthenticated NIP-04 path (AES-CBC
                # padding-oracle surface): keep the negotiated cipher with
                # unknown capabilities. Explicit opt-in for the legacy
                # fallback: allow_nip04_fallback=True.
                self._encryption = "nip44"
                self._nip04_raw_key = False
                self._capabilities = None
                logger.warning(
                    "NWC info event withheld for %s…; refusing silent "
                    "NIP-04 downgrade (previously negotiated nip44)",
                    self.wallet_pubkey[:16],
                )
                return None
            # No info event and no nip44 history: legacy wallet — assume nip04,
            # no method list.
            self._encryption = "nip04"
            self._nip04_raw_key = True
            self._capabilities = None
            return None
        self._apply_info_event(event)
        return self._info

    def _gate(self, method):
        if method not in V1_METHODS:
            raise WalletCapabilityError(
                f"'{method}' is not a v1 method", code="CAPABILITY_MISSING"
            )
        if self._capabilities is not None and method not in self._capabilities:
            raise WalletCapabilityError(
                f"wallet doesn't support {method}", code="CAPABILITY_MISSING"
            )

    # -- request/response core ----------------------------------------------------

    def _encrypt(self, plaintext):
        if self._encryption == "nip04":
            return nip04.nip04_encrypt(
                plaintext,
                self.secret,
                self.wallet_pubkey,
                raw_key=self._nip04_raw_key,
            )
        conv = nip44.get_conversation_key(
            bytes.fromhex(self.secret), bytes.fromhex(self.wallet_pubkey)
        )
        return nip44.encrypt(plaintext, conv)

    def _decrypt(self, content):
        if self._encryption == "nip04":
            return nip04.nip04_decrypt(content, self.secret, self.wallet_pubkey)
        conv = nip44.get_conversation_key(
            bytes.fromhex(self.secret), bytes.fromhex(self.wallet_pubkey)
        )
        return nip44.decrypt(content, conv)

    def call(self, method, params=None):
        """One NIP-47 request/response round trip. Returns the parsed result
        dict; raises the mapped WalletError subclass on a wallet error."""
        self._gate(method)
        self.connect()
        if self._encryption is None:
            # Unknown capabilities: probe the info event once (sets encryption).
            self.fetch_info_event()
        payload = json.dumps(
            {"method": method, "params": params or {}}, separators=(",", ":")
        )
        # NIP-47 "Encryption": the encryption tag tells a spec-strict v2
        # wallet which cipher the content uses; an untagged request defaults
        # to NIP-04 and would fail to decrypt NIP-44 ciphertext.
        tags = [["p", self.wallet_pubkey]]
        if self._encryption == "nip44":
            tags.append(["encryption", "nip44_v2"])
        elif self._encryption == "nip04":
            tags.append(["encryption", "nip04"])
        request = nostr_utils.build_event(
            self.client_pubkey,
            NWC_REQUEST_KIND,
            self._encrypt(payload),
            tags,
        )
        request = nostr_utils.sign_event(request, self.secret)
        req_id = request["id"]

        done = threading.Event()
        slot = {"event": None, "done": done}
        with self._lock:
            self._pending[req_id] = slot
        try:
            # Open the response sub BEFORE publishing the request so a fast
            # wallet's reply can never race the REQ (lost response = timeout).
            # Both frames go through _send so a dead socket self-heals as a
            # unit (sub + request must share one connection).
            self._send(
                [
                    [
                        "REQ",
                        "nwc-res-" + req_id[:8],
                        {
                            "kinds": [NWC_RESPONSE_KIND],
                            "authors": [self.wallet_pubkey],
                            "#e": [req_id],
                        },
                    ],
                    ["EVENT", request],
                ]
            )
            if not done.wait(self.timeout_s):
                raise WalletTimeoutError(
                    f"no response to {method} within {self.timeout_s:.0f}s"
                )
        finally:
            with self._lock:
                self._pending.pop(req_id, None)

        event = slot["event"]
        if event.get("pubkey") != self.wallet_pubkey:
            raise WalletError("response from wrong pubkey", code="PAYMENT_FAILED")
        # AUDIT-SEC: the pubkey match is not signature verification —
        # verify id + BIP-340 before decrypting the payload.
        if not verify_event(event):
            raise WalletError(
                "response failed signature verification", code="PAYMENT_FAILED"
            )
        body = json.loads(self._decrypt(event["content"]))
        # MONEY-NWC-PROTO: a buggy or malicious wallet/relay must not be able
        # to cross-match another method's payload into this call site.
        result_type = body.get("result_type")
        if result_type is not None and result_type != method:
            raise WalletError(
                f"NWC response result_type {result_type!r} does not match "
                f"request method {method!r}",
                code="PROTOCOL_MISMATCH",
            )
        if body.get("error"):
            raise error_from_response(body["error"])
        return body.get("result") or {}

    # -- WalletBackend surface ------------------------------------------------------

    def get_info(self):
        if self._info is None:
            self.fetch_info_event()
        if self._info is None:
            # legacy wallet without info event: minimal DTO from the call
            self._info = self.call("get_info")
        return self._info

    def get_balance(self):
        res = self.call("get_balance")
        # Real NIP-47 wallets answer with the balance under "balance"
        # (msat) — "balance_msat" is gnostr's internal DTO key, not the
        # wire key. Accept both spellings so spec-conformant wallets
        # (LNbits / Alby Hub / Coinos) don't render as 0 sats.
        if "balance_msat" not in res and "balance" in res:
            res = dict(res, balance_msat=int(res["balance"]))
        return res

    def make_invoice(self, amount_msat, description, expiry_s=None):
        params = {"amount_msat": amount_msat, "description": description}
        if expiry_s is not None:
            params["expiry"] = expiry_s
        return self.call("make_invoice", params)

    def pay_invoice(self, bolt11, amount_msat=None):
        """§3.3 double-pay guards + §2.5 soft budget, then the NIP-47 call.

        GNOSTR-MONEY-BUDGET: the budget check and the spend reservation are
        ONE atomic step (db.reserve_zap_payment — BEGIN IMMEDIATE, re-check
        the month sum INCLUDING outstanding pending, insert the pending
        row), so two concurrent zaps to DIFFERENT invoices can no longer
        both pass the same `spent` and double-spend the monthly cap. The
        reservation is settled on success (record_zap_payment clears it in
        the same transaction), dropped on definitive terminal errors, and
        LEFT BEHIND on timeout/transport failure/crash for the
        stale-pending sweep to reconcile — a pay that settled but died
        before _record_paid can never make the spend budget-invisible."""
        # Guard 1: already paid (persisted set) -> no-op success.
        if self.db is not None and self.db.is_invoice_paid(bolt11):
            return {"preimage": "", "fees_paid_msat": 0, "already_paid": True}
        # Guard 2: in-flight lock per bolt11 — second confirm is a no-op.
        with self._inflight_guard:
            lock = self._inflight.get(bolt11)
            if lock is None:
                lock = threading.Lock()
                self._inflight[bolt11] = lock
            if not lock.acquire(blocking=False):
                return {"preimage": "", "fees_paid_msat": 0, "already_paid": True}
        try:
            # Guard 3: lookup before pay — settled invoice is success, skip.
            had_pending = (
                self.db is not None and self.db.has_pending_reservation(bolt11)
            )
            try:
                existing = self.call("lookup_invoice", {"bolt11": bolt11})
            except WalletError:
                existing = {}
                if had_pending:
                    # GNOSTR-MONEY-BUDGET: lookup failed AND a prior pay left
                    # a reservation — the invoice may already be settled
                    # (crash/timeout desync). Reconcile first (the
                    # stale-pending sweep clears it on a confirmed answer);
                    # never silently re-pay.
                    raise WalletError(
                        "invoice state unknown — pending reservation from an "
                        "unconfirmed payment; reconcile before paying again",
                        code="PAYMENT_FAILED",
                    )
            if existing.get("settled"):
                self._record_paid(bolt11, amount_msat)
                return {
                    "preimage": existing.get("preimage", ""),
                    "fees_paid_msat": 0,
                    "already_paid": True,
                }
            # Guard 4: atomic budget check + pending reservation (spec §2.5).
            sats = bolt11_amount_sats(bolt11)
            if sats is None and amount_msat:
                sats = round(amount_msat / 1000)
            reserved = False
            if self.db is not None and sats:
                budget = self._budget_sats
                if budget is None:
                    from gnostr.wallet.budget import monthly_budget_sats

                    budget = monthly_budget_sats()
                self.db.reserve_zap_payment(bolt11, month_key(), sats, budget)
                reserved = True
            params = {"invoice": bolt11}
            if amount_msat:
                params["amount_msat"] = amount_msat
            try:
                result = self.call("pay_invoice", params)
            except (
                PaymentFailedError,
                InsufficientBalanceError,
                QuotaExceededError,
            ):
                # Definitive terminal errors — the wallet will not settle
                # this invoice; drop the reservation so the cap is not
                # permanently consumed by a pay that never happened.
                if reserved and self.db is not None:
                    self.db.clear_zap_reservation(bolt11)
                raise
            # WalletTimeoutError / transport failure / anything else: the
            # wallet MAY have settled — keep the reservation pending for the
            # stale-pending sweep (budget must stay conservative).
            self._record_paid(bolt11, amount_msat or None, result)
            return result
        finally:
            lock.release()
            with self._inflight_guard:
                self._inflight.pop(bolt11, None)

    def _reconcile_pending(self):
        """GNOSTR-MONEY-BUDGET stale-pending sweep.

        A crash/power-off (or a WalletTimeoutError after the wallet already
        paid) between pay_invoice and _record_paid leaves a zap_pending row
        behind. On the next connect, reconcile each one via lookup_invoice
        and clear ONLY on a confirmed answer: settled -> record the spend
        (ledger + paid set, same-tx reservation clear); not settled ->
        confirmed-unknown, drop the reservation. A lookup that itself fails
        keeps the row pending for the next connect. Best-effort — never
        fails the connect that triggered it."""
        if self.db is None or self._sweeping:
            return
        self._sweeping = True
        try:
            for bolt11, _month, sats in self.db.get_pending_reservations():
                try:
                    existing = self.call("lookup_invoice", {"bolt11": bolt11})
                except WalletError:
                    continue  # unconfirmed — keep pending, retry next connect
                if existing.get("settled"):
                    self._record_paid(bolt11, (sats or 0) * 1000)
                else:
                    self.db.clear_zap_reservation(bolt11)
        except Exception:
            logger.exception("stale-pending sweep failed")
        finally:
            self._sweeping = False

    def _record_paid(self, bolt11, amount_msat, result=None):
        if self.db is None:
            return
        sats = bolt11_amount_sats(bolt11)
        if sats is None and amount_msat:
            sats = round(amount_msat / 1000)
        record_payment(self.db, bolt11, sats or 0, amount_msat or (sats or 0) * 1000)

    def lookup_invoice(self, payment_hash=None, bolt11=None):
        params = {}
        if payment_hash:
            params["payment_hash"] = payment_hash
        if bolt11:
            params["bolt11"] = bolt11
        return self.call("lookup_invoice", params)

    def list_transactions(self, from_ts, until_ts, limit=50, offset=0, type=None):
        params = {"from": from_ts, "until": until_ts, "limit": limit, "offset": offset}
        if type:
            params["type"] = type
        return self.call("list_transactions", params)

    # -- async wrapper (UI pattern: executor + GLib.idle_add) ----------------------

    def call_async(self, method, callback, *args, **kwargs):
        """Run a backend method off the main thread; callback(result_or_exc)
        is delivered via GLib.idle_add (VideoPlayer._executor pattern)."""

        def work():
            try:
                fn = getattr(self, method)
                result = fn(*args, **kwargs)
            except Exception as e:  # surfaced to the UI callback
                result = e
            try:
                from gi.repository import GLib

                GLib.idle_add(lambda: (callback(result), False)[1])
            except Exception:
                callback(result)
            return result

        return _executor.submit(work)


def _tag_value(event, tag_name):
    for tag in event.get("tags") or []:
        if len(tag) >= 2 and tag[0] == tag_name:
            return tag[1]
    return None
