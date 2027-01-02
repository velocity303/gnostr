"""NWC backend tests (spec zaps-payments-v1 §2): encryption fixtures,
fake-wallet round trip, capability gate, error mapping, double-pay guards.
"""

import json
import os
import sqlite3
import threading

import pytest

from gnostr import nip44, nostr_utils
from gnostr.wallet import nip04
from gnostr.wallet.backend import (InsufficientBalanceError,
                                   PaymentFailedError, QuotaExceededError,
                                   WalletCapabilityError, WalletError,
                                   WalletTimeoutError, error_from_response)
from gnostr.wallet.nwc import NWCBackend

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


@pytest.fixture
def vectors():
    with open(os.path.join(FIXTURES, "zap_test_vectors.json")) as f:
        return json.load(f)


@pytest.fixture
def db():
    from gnostr.database import Database

    d = Database.__new__(Database)
    d.conn = sqlite3.connect(":memory:", check_same_thread=False)
    d.lock = threading.Lock()
    cur = d.conn.cursor()
    cur.execute(
        "CREATE TABLE paid_invoices (bolt11 TEXT PRIMARY KEY, paid_at INTEGER,"
        " amount_msat INTEGER)"
    )
    cur.execute("CREATE TABLE zap_ledger (month TEXT, bolt11 TEXT, sats INTEGER)")
    # MONEY-NWC-PROTO: client_state backs the Database._kv_* negotiation store.
    cur.execute("CREATE TABLE client_state (key TEXT PRIMARY KEY, value TEXT)")
    # GNOSTR-MONEY-BUDGET: pending-reservation table (init_db creates it;
    # hand-built test schemas must mirror it)
    cur.execute(
        "CREATE TABLE zap_pending (bolt11 TEXT PRIMARY KEY, month TEXT,"
        " sats INTEGER, created_at INTEGER)"
    )
    d.conn.commit()
    d._acct = None
    return d


# -- NIP-04 legacy (spec §2.3 fallback path) ----------------------------------


def test_nip04_fixture_request(vectors):
    plain = nip04.nip04_decrypt(
        vectors["v4_nwc_nip04_request_payload"],
        vectors["keys"]["nwc_client_sec"],
        vectors["keys"]["nwc_wallet_pub"],
    )
    assert json.loads(plain) == json.loads(vectors["v4_nwc_request_plaintext"])


def test_nip04_fixture_response(vectors):
    plain = nip04.nip04_decrypt(
        vectors["v4_nwc_nip04_response_payload"],
        vectors["keys"]["nwc_wallet_sec"],
        vectors["keys"]["nwc_client_pub"],
    )
    assert json.loads(plain) == json.loads(vectors["v4_nwc_response_plaintext"])


def test_nip04_roundtrip():
    priv = "11" * 32
    pub = "22" * 32
    from gnostr.nostr_utils import get_public_key

    pub = get_public_key("22" * 32)
    ct = nip04.nip04_encrypt("hello zap", priv, pub)
    assert nip04.nip04_decrypt(ct, priv, pub) == "hello zap"


# -- NIP-44 fixture events (spec §2.3 primary path) ----------------------------


def test_nip44_fixture_request(vectors):
    conv = nip44.get_conversation_key(
        bytes.fromhex(vectors["keys"]["nwc_client_sec"]),
        bytes.fromhex(vectors["keys"]["nwc_wallet_pub"]),
    )
    plain = nip44.decrypt(vectors["v4_nwc_request_event"]["content"], conv)
    assert json.loads(plain) == json.loads(vectors["v4_nwc_request_plaintext"])


def test_nip44_fixture_response(vectors):
    conv = nip44.get_conversation_key(
        bytes.fromhex(vectors["keys"]["nwc_wallet_sec"]),
        bytes.fromhex(vectors["keys"]["nwc_client_pub"]),
    )
    plain = nip44.decrypt(vectors["v4_nwc_response_event"]["content"], conv)
    assert json.loads(plain) == json.loads(vectors["v4_nwc_response_plaintext"])


# -- error mapping (spec §2.6) ---------------------------------------------------


def test_error_from_response_codes():
    assert isinstance(
        error_from_response({"code": "QUOTA_EXCEEDED", "message": "x"}),
        QuotaExceededError,
    )
    assert isinstance(
        error_from_response({"code": "INSUFFICIENT_BALANCE"}), InsufficientBalanceError
    )
    assert isinstance(
        error_from_response({"code": "PAYMENT_FAILED"}), PaymentFailedError
    )
    assert isinstance(error_from_response("INTERNAL"), WalletError)
    assert not isinstance(
        error_from_response("INTERNAL"),
        (QuotaExceededError, InsufficientBalanceError, PaymentFailedError),
    )


# -- fake wallet transport: full backend round trip ------------------------------


class FakeWallet:
    """In-process NIP-47 wallet service over the injectable transport seam.
    Speaks the relay wire protocol: [REQ...] / [EVENT...] frames."""

    def __init__(
        self,
        vectors,
        encryption="nip44",
        fail=None,
        publish_info=True,
        settled=False,
        silent=False,
        result_type_override=None,
    ):
        self.wallet_sec = vectors["keys"]["nwc_wallet_sec"]
        self.wallet_pub = vectors["keys"]["nwc_wallet_pub"]
        self.encryption = encryption
        self.fail = fail  # error code to return instead of success
        self.result_type_override = result_type_override
        self.settled = settled
        self.silent = silent  # never respond (timeout tests)
        self.paid = []
        self.events = []  # frames the backend sent
        self._on_event = None
        self._publish_info_flag = publish_info
        self.info_event = vectors["v4_nwc_info_event"]

    def transport_factory(self, url, on_event, on_connected, on_closed=None):
        self._on_event = on_event

        class T:
            def start(inner):
                on_connected()

            def send(inner, payload):
                self.events.append(payload)
                # auto-respond to published 23194 requests, like a live wallet
                if (
                    isinstance(payload, list)
                    and payload[0] == "EVENT"
                    and payload[1].get("kind") == 23194
                    and not self.silent
                ):
                    threading.Timer(0.01, self.respond, args=(payload[1],)).start()
                # answer info-event REQs with the info event
                if (
                    isinstance(payload, list)
                    and payload[0] == "REQ"
                    and self._publish_info_flag
                    and payload[2].get("kinds") == [13194]
                ):
                    threading.Timer(0.01, self.deliver_info).start()

            def close(inner):
                pass

        return T()

    def deliver_info(self):
        if self._publish_info_flag:
            self._on_event(self.info_event)

    def _conv(self, client_pub):
        if self.encryption == "nip04":
            return None
        return nip44.get_conversation_key(
            bytes.fromhex(self.wallet_sec), bytes.fromhex(client_pub)
        )

    def respond(self, request):
        """Decrypt a 23194 request and deliver the matching 23195 reply."""
        client_pub = request["pubkey"]
        if self.encryption == "nip04":
            plain = nip04.nip04_decrypt(request["content"], self.wallet_sec, client_pub)
        else:
            plain = nip44.decrypt(request["content"], self._conv(client_pub))
        req = json.loads(plain)
        method = req["method"]
        if self.fail:
            body = {
                "result_type": method,
                "error": {"code": self.fail, "message": self.fail},
                "result": None,
            }
        elif method == "pay_invoice":
            self.paid.append(req["params"]["invoice"])
            body = {
                "result_type": method,
                "error": None,
                "result": {"preimage": "ab" * 32, "fees_paid_msat": 0},
            }
        elif method == "lookup_invoice":
            body = {
                "result_type": method,
                "error": None,
                "result": {"settled": self.settled},
            }
        elif method == "get_balance":
            body = {
                "result_type": method,
                "error": None,
                "result": {"balance_msat": 21_000_000_000},
            }
        elif method == "make_invoice":
            body = {
                "result_type": method,
                "error": None,
                "result": {
                    "invoice": "lnbc10u...",
                    "payment_hash": "cd" * 32,
                    "created_at": 1763136000,
                },
            }
        elif method == "get_info":
            body = {
                "result_type": method,
                "error": None,
                "result": {
                    "alias": "alice",
                    "color": "#f7931a",
                    "methods": ["pay_invoice"],
                    "network": "bitcoin",
                },
            }
        else:
            body = {
                "result_type": method,
                "error": {"code": "NOT_IMPLEMENTED", "message": "nope"},
                "result": None,
            }
        if self.result_type_override:
            body["result_type"] = self.result_type_override
        content = json.dumps(body, separators=(",", ":"))
        if self.encryption == "nip04":
            content = nip04.nip04_encrypt(content, self.wallet_sec, client_pub)
        else:
            content = nip44.encrypt(content, self._conv(client_pub))
        response = {
            "kind": 23195,
            "pubkey": self.wallet_pub,
            "content": content,
            "created_at": 1763136000,
            "tags": [["p", client_pub], ["e", request["id"]]],
        }
        # AUDIT-SEC: the backend now verifies 23195 sigs — sign like a real
        # wallet service so the round trip exercises the verified path.
        response = nostr_utils.sign_event(response, self.wallet_sec)
        self._on_event(response)


def _backend(vectors, wallet):
    return NWCBackend(
        vectors["v4_nwc_uri"], transport_factory=wallet.transport_factory, timeout_s=2.0
    )


def test_backend_nip44_roundtrip(vectors):
    wallet = FakeWallet(vectors)
    be = _backend(vectors, wallet)
    be._encryption = "nip44"
    be._capabilities = ["pay_invoice", "get_balance", "lookup_invoice"]
    assert be.get_balance() == {"balance_msat": 21_000_000_000}


def test_get_balance_normalizes_wire_key(vectors):
    # Real NIP-47 wallets (LNbits/Alby/Coinos) answer get_balance with
    # "balance" (msat), not the internal "balance_msat" DTO key.
    wallet = FakeWallet(vectors)
    be = _backend(vectors, wallet)
    be.call = lambda method, params=None: {"balance": 5_000}
    assert be.get_balance() == {"balance": 5_000, "balance_msat": 5_000}


def test_get_balance_prefers_explicit_msat_key(vectors):
    wallet = FakeWallet(vectors)
    be = _backend(vectors, wallet)
    be.call = lambda method, params=None: {"balance": 9, "balance_msat": 7}
    assert be.get_balance()["balance_msat"] == 7


def test_backend_pay_invoice(vectors):
    wallet = FakeWallet(vectors)
    be = _backend(vectors, wallet)
    be._encryption = "nip44"
    be._capabilities = ["pay_invoice", "lookup_invoice"]
    bolt11 = vectors["bolt11_hrp_21000_sats"] + "1q" + "0" * 500
    result = be.pay_invoice(bolt11)
    assert result["preimage"] == "ab" * 32
    assert wallet.paid == [bolt11]


def test_backend_error_mapping(vectors):
    wallet = FakeWallet(vectors, fail="INSUFFICIENT_BALANCE")
    be = _backend(vectors, wallet)
    be._encryption = "nip44"
    be._capabilities = ["pay_invoice", "lookup_invoice"]
    with pytest.raises(InsufficientBalanceError):
        be.call("pay_invoice", {"invoice": "lnbc..."})


def test_backend_capability_gate(vectors):
    wallet = FakeWallet(vectors)
    be = _backend(vectors, wallet)
    be._capabilities = ["get_balance"]
    with pytest.raises(WalletCapabilityError):
        be.call("pay_invoice", {"invoice": "lnbc..."})
    with pytest.raises(WalletCapabilityError):
        be.call("rebrand", {})  # not even a v1 method


def test_backend_timeout(vectors):
    wallet = FakeWallet(vectors, silent=True)
    be = _backend(vectors, wallet)
    be.timeout_s = 0.2
    be._encryption = "nip44"
    be._capabilities = ["get_balance"]
    with pytest.raises(WalletTimeoutError):
        be.get_balance()  # fake wallet never responds


def test_backend_info_event_sets_encryption(vectors):
    wallet = FakeWallet(vectors, encryption="nip04")
    be = _backend(vectors, wallet)
    info = be.fetch_info_event()
    # fixture info event advertises "nip44_v2 nip04" -> nip44 preferred
    assert be._encryption == "nip44"
    assert "pay_invoice" in (info or {}).get("methods", [])


def test_backend_no_info_event_falls_back_nip04(vectors):
    wallet = FakeWallet(vectors, publish_info=False)
    be = _backend(vectors, wallet)
    assert be.fetch_info_event() is None
    assert be._encryption == "nip04"


# -- AUDIT-SEC: forged relay events must be rejected ----------------------------


def test_forged_response_sig_never_settles(vectors):
    """A 23195 whose sig fails verification is ignored even though its
    pubkey matches — the call times out rather than trusting a forged
    "settled": true from a compromised NWC relay."""
    wallet = FakeWallet(vectors)
    wallet.respond = lambda request: wallet._on_event(
        {
            "kind": 23195,
            "pubkey": wallet.wallet_pub,
            "content": "forged",
            "created_at": 1763136000,
            "tags": [["p", request["pubkey"]], ["e", request["id"]]],
            "id": "11" * 32,
            "sig": "22" * 64,
        }
    )
    be = _backend(vectors, wallet)
    be.timeout_s = 0.3
    be._encryption = "nip44"
    be._capabilities = ["get_balance"]
    with pytest.raises(WalletTimeoutError):
        be.get_balance()


def test_forged_info_event_cannot_downgrade_encryption(vectors):
    """A forged 13194 (bad sig) must not be applied — otherwise a
    compromised relay could downgrade nip44_v2 -> nip04."""
    wallet = FakeWallet(vectors, publish_info=False)
    be = _backend(vectors, wallet)
    be._on_event(
        {
            "kind": 13194,
            "pubkey": wallet.wallet_pub,
            "content": "pay_invoice get_balance",
            "created_at": 1763136000,
            "tags": [["encryption", "nip04"]],
            "id": "33" * 32,
            "sig": "44" * 64,
        }
    )
    assert be._encryption is None
    assert be._capabilities is None


# -- double-pay guard (spec §3.3) -------------------------------------------------


def test_pay_twice_is_noop(vectors, db):
    wallet = FakeWallet(vectors)
    be = _backend(vectors, wallet)
    be.db = db
    be._encryption = "nip44"
    be._capabilities = ["pay_invoice", "lookup_invoice"]
    bolt11 = vectors["bolt11_hrp_1000_sats"] + "1q" + "0" * 500
    result = be.pay_invoice(bolt11)
    assert result["preimage"] == "ab" * 32
    assert wallet.paid == [bolt11]
    assert db.is_invoice_paid(bolt11)
    # second pay: short-circuits on the persisted set, wallet never sees it
    result = be.pay_invoice(bolt11)
    assert result.get("already_paid") is True
    assert wallet.paid == [bolt11]


def test_lookup_settled_skips_pay(vectors):
    wallet = FakeWallet(vectors, settled=True)
    be = _backend(vectors, wallet)
    be._encryption = "nip44"
    be._capabilities = ["pay_invoice", "lookup_invoice"]
    bolt11 = vectors["bolt11_hrp_1000_sats"] + "1q" + "0" * 500
    result = be.pay_invoice(bolt11)
    assert result.get("already_paid") is True
    assert wallet.paid == []  # pay_invoice never sent


# -- MONEY-NWC-PROTO: NIP-47 protocol conformance ------------------------------


def _request_events(wallet):
    """Kind-23194 request events the fake wallet received."""
    return [
        p[1]
        for p in wallet.events
        if isinstance(p, list) and p and p[0] == "EVENT"
        and p[1].get("kind") == 23194
    ]


def test_request_tags_carry_negotiated_encryption(vectors):
    """NIP-47: a nip44-encrypted request must carry ["encryption","nip44_v2"]
    — untagged requests default to NIP-04 and break spec-strict v2 wallets."""
    wallet = FakeWallet(vectors)
    be = _backend(vectors, wallet)
    be.get_balance()
    reqs = _request_events(wallet)
    assert reqs, "backend never published a 23194 request"
    tags = reqs[0]["tags"]
    assert ["p", wallet.wallet_pub] in tags
    assert ["encryption", "nip44_v2"] in tags


def test_request_tags_carry_nip04_when_legacy(vectors):
    wallet = FakeWallet(vectors, encryption="nip04")
    be = _backend(vectors, wallet)
    be._encryption = "nip04"
    be._capabilities = ["get_balance"]
    be.get_balance()
    reqs = _request_events(wallet)
    assert reqs
    assert ["encryption", "nip04"] in reqs[0]["tags"]


def test_persisted_nip44_blocks_silent_downgrade(vectors, db):
    """A relay withholding the info event must not force NIP-04 once nip44
    was negotiated; the negotiation is persisted per wallet pubkey."""
    wallet1 = FakeWallet(vectors)
    be1 = NWCBackend(
        vectors["v4_nwc_uri"],
        db=db,
        transport_factory=wallet1.transport_factory,
        timeout_s=2.0,
    )
    be1.get_balance()  # info event arrives -> nip44 negotiated + persisted
    assert be1._encryption == "nip44"
    assert db._kv_get(f"nwc-encryption:{be1.wallet_pubkey}") == "nip44"

    # "Reconnect" against a hostile relay that never delivers the info event.
    wallet2 = FakeWallet(vectors, publish_info=False)
    be2 = NWCBackend(
        vectors["v4_nwc_uri"],
        db=db,
        transport_factory=wallet2.transport_factory,
        timeout_s=2.0,
    )
    assert be2.fetch_info_event() is None
    assert be2._encryption == "nip44"  # NOT silently downgraded to nip04
    assert be2._nip04_raw_key is False
    assert be2.get_balance()  # calls still succeed over the kept nip44 cipher

    # Explicit opt-in re-enables the legacy fallback.
    wallet3 = FakeWallet(vectors, publish_info=False)
    be3 = NWCBackend(
        vectors["v4_nwc_uri"],
        db=db,
        transport_factory=wallet3.transport_factory,
        timeout_s=2.0,
        allow_nip04_fallback=True,
    )
    be3.fetch_info_event()
    assert be3._encryption == "nip04"


def test_response_result_type_mismatch_raises(vectors):
    """A response whose result_type doesn't match the request method must be
    rejected, not cross-matched into the wrong call site."""
    wallet = FakeWallet(vectors, result_type_override="pay_invoice")
    be = _backend(vectors, wallet)
    be._encryption = "nip44"
    be._capabilities = ["get_balance"]
    with pytest.raises(WalletError) as ei:
        be.get_balance()
    assert ei.value.code == "PROTOCOL_MISMATCH"
