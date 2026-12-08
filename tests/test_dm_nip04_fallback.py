"""DM-NIP04 fallback tests (kanban t_82d1a66b).

Real-world gap: a kind-4 DM from a legacy-only (NIP-04) sender sat permanently
undecryptable in gnostr because the DM pipeline attempted NIP-44 only:

    evidence event e35b023660aa20d84e8dacda8d216a5f93912907438d247cdfec8841840f6e36
    kind 4, sender bd1364db5eb4dd3b9016488980c40dd65c150dfe547485acbbf795725e02c11a,
    recipient p-tag 9b7ae72f317720e734ab402c14433ba53792e016467861a73521fde467575316
    (livingonlinux account), created_at 1796016009,
    content shaped `<base64>?iv=<base64>` (NIP-04 legacy signature).

Verified out-of-band 2026-12-05 (nostrudel, relay-authenticated): both sender
and recipient keys are correct — the ONLY gnostr-side gap was the missing
NIP-04 decrypt route for kind-4 content. The decrypted sample is a spam DM;
rendering it as-is is the accepted outcome (spam filtering out of scope).

Gate criteria exercised here:
1. synthetic NIP-04 keypair round-trip (encrypt -> kind-4 event -> decrypt
   through the DM pipeline) returns plaintext AND lands it in dm_messages via
   the real SQLiteDMGateway (schedule_decrypt's update_content rewrite).
2. a `?iv=`-shaped kind-4 event is classified as a nip04 candidate and never
   reaches nip44.decrypt (tripwire) — INCLUDING when the event is authored by
   us: the live fixture 10007333...b16e is self-addressed (author ==
   recipient == our keypair) and nip04 self-decryption is valid.
3. NIP-44 stays primary: kind-4 with a NIP-44 payload, other kinds, and the
   verbatim own-echo guard for NIP-44-shaped payloads keep their existing
   behavior; the classifier is proven equivalent to
   ^[A-Za-z0-9+/=]+\\?iv=[A-Za-z0-9+/=]+$ by fuzzing against the reference
   regex.
4. a nip04 failure (wrong keypair) raises like any decrypt error — the row
   stays visibly encrypted (dm-decrypt-error contract unchanged).

Harness: same AST pattern as test_dm_service.py (mocked gi makes the GObject
subclass unconstructable, so real methods are extracted from source and bound
onto a fake self). The nip04 import inside DMService.decrypt is a local
package import and resolves through sys.modules in this harness too.
"""

import ast
import os
import random
import re
import string
import threading
import time
from unittest.mock import MagicMock, patch

import ecdsa
import pytest

from gi.repository import GLib  # noqa: E402 - resolves to the conftest mock
from gnostr import nip44  # noqa: E402 - real primitives + tripwire target
from gnostr.wallet import nip04  # noqa: E402 - the fallback being tested

_SRC_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..",
    "src",
    "gnostr",
    "service",
    "dm_service.py",
)

# Reference classifier exactly as written on the gate card.
_REF_RE = re.compile(r"^[A-Za-z0-9+/=]+\?iv=[A-Za-z0-9+/=]+$")


def _load_dm_service():
    src = open(_SRC_PATH, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "DMService"
    )
    return {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}


def _bind_methods(fake_self):
    """Bind every real DMService method onto fake_self (test_dm_service.py pattern).

    Each method runs in its own namespace; inject the module-level names it
    references (nip44, threading). The nip04 branch of decrypt() uses a local
    `from gnostr.wallet import nip04`, which resolves through sys.modules.
    """
    import functools

    for name, fn in _load_dm_service().items():
        mod = ast.Module(body=[fn], type_ignores=[])
        ns = {}
        exec(compile(mod, _SRC_PATH + ":bind:" + name, "exec"), ns)
        ns["nip44"] = __import__("gnostr.nip44", fromlist=["nip44"])
        ns.setdefault("threading", __import__("threading"))
        setattr(fake_self, name, functools.partial(ns[name], fake_self))


class FakeDM:
    """Minimal self for DMService method tests with a capturing signal bus."""

    def __init__(self):
        self._gateway = None
        self._gateway_our_pubkey_override = ""
        self._our_pubkey = ""
        self._our_privkey = None
        self._conv_cache = {}
        self._conv_lock = threading.Lock()
        self._idle_add = None
        self.signals = []

    def emit(self, *args):
        self.signals.append(args)


def _keypair():
    """A fresh on-curve secp256k1 keypair as {"priv": hex, "pub": hex}."""
    sk = ecdsa.SigningKey.generate(curve=ecdsa.SECP256k1)
    return {
        "priv": sk.privkey.secret_multiplier.to_bytes(32, "big").hex(),
        "pub": sk.get_verifying_key().pubkey.point.x().to_bytes(32, "big").hex(),
    }


@pytest.fixture(scope="function")
def alice():
    return _keypair()


@pytest.fixture(scope="function")
def bob():
    return _keypair()


@pytest.fixture(scope="function")
def carol():
    return _keypair()


def _svc(keypair):
    svc = FakeDM()
    _bind_methods(svc)
    svc._our_privkey = bytes.fromhex(keypair["priv"])
    svc._our_pubkey = keypair["pub"]
    return svc


def _event(content, sender, kind=4, event_id="a" * 64, ts=1796016009, recipient=None):
    """A DM-shaped event (kind 4 rumor skeleton, like the evidence event)."""
    tags = [["p", recipient or sender]]
    return {
        "id": event_id,
        "kind": kind,
        "pubkey": sender,
        "created_at": ts,
        "content": content,
        "tags": tags,
    }


# --- criterion 3a: classifier == reference regex ------------------------------


def test_looks_like_nip04_matches_reference_regex_fuzz(alice):
    """The hand-rolled classifier must agree with the gate-card regex exactly."""
    svc = _svc(alice)
    rng = random.Random(20261205)
    alphabet = string.ascii_letters + string.digits + "+/=" + "?iv!"
    for _ in range(3000):
        s = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 30)))
        assert svc._looks_like_nip04(s) == bool(_REF_RE.match(s)), repr(s)
    for s in ("", "?iv=", "?iv=a", "a?iv=", "a?iv", "a?iv=b"):
        assert svc._looks_like_nip04(s) == bool(_REF_RE.match(s)), repr(s)


def test_shape_examples_real_payloads(alice, bob):
    """Real-world shapes: standard b64, legacy all-hex, and a genuine nip44 blob."""
    svc = _svc(alice)
    # Standard NIP-04 shape (what nip04_encrypt actually emits).
    standard = nip04.nip04_encrypt("ping", bob["priv"], alice["pub"])
    assert svc._looks_like_nip04(standard)
    # Legacy all-hex variant (old generators / our zap vectors) — base64 subset.
    assert svc._looks_like_nip04("deadbeefcafe?iv=0123456789abcdef")
    # Double separator / empty halves — reject (matches regex).
    assert not svc._looks_like_nip04(standard + "?iv=eA==")
    assert not svc._looks_like_nip04("?iv=" + standard)
    # A genuine NIP-44 v2 payload NEVER matches — base64 of the blob has no '?'.
    conv = nip44.get_conversation_key(
        bytes.fromhex(bob["priv"]), bytes.fromhex(alice["pub"])
    )
    nip44_payload = nip44.encrypt("gnostr-native DM", conv)
    assert not svc._looks_like_nip04(nip44_payload)


# --- criterion 1: round-trip through the DM pipeline --------------------------


def test_nip04_roundtrip_through_decrypt(alice, bob):
    """bob (legacy client) nip04-encrypts to alice; alice's DMService decrypts."""
    plaintext = "yo, still alive? check the flatpak build"
    payload = nip04.nip04_encrypt(plaintext, bob["priv"], alice["pub"])
    evt = _event(payload, sender=bob["pub"], recipient=alice["pub"])
    assert _svc(alice).decrypt(evt) == plaintext


def test_nip04_roundtrip_lands_plaintext_in_dm_messages(
    alice, bob, tmp_path, monkeypatch
):
    """End-to-end: raw row is ciphertext -> schedule_decrypt -> dm_messages holds plaintext."""
    monkeypatch.setattr(
        GLib, "get_user_data_dir", lambda: str(tmp_path / "data"), raising=False
    )
    from gnostr.gateway.dm_gateway import SQLiteDMGateway

    gw = SQLiteDMGateway()
    gw.set_our_pubkey(alice["pub"])

    plaintext = "legacy DM that used to sit encrypted forever"
    payload = nip04.nip04_encrypt(plaintext, bob["priv"], alice["pub"])
    evt = _event(payload, sender=bob["pub"], recipient=alice["pub"], event_id="c" * 64)
    gw.save_event(evt)

    rows = gw.get_thread(bob["pub"], 20, None)
    assert len(rows) == 1 and rows[0]["content"] == payload  # raw ciphertext row

    svc = _svc(alice)
    svc._gateway = gw
    svc.schedule_decrypt(evt)  # no callback -> direct emit (headless branch)

    deadline = time.time() + 5
    while not svc.signals and time.time() < deadline:
        time.sleep(0.01)
    assert svc.signals and svc.signals[0][0] == "dm-decrypted"
    assert svc.signals[0][2] == plaintext

    rows = gw.get_thread(bob["pub"], 20, None)
    assert rows[0]["content"] == plaintext  # update_content rewrite landed
    convs = gw.get_conversations(10)
    assert convs[0]["preview"] == plaintext  # inbox preview readable too


# --- criterion 2: nip04-shaped kind-4 never reaches nip44 ---------------------


def test_nip04_shaped_kind4_never_reaches_nip44(alice, bob):
    payload = nip04.nip04_encrypt("route me to nip04", bob["priv"], alice["pub"])
    evt = _event(payload, sender=bob["pub"], recipient=alice["pub"])
    svc = _svc(alice)
    assert svc._looks_like_nip04(evt["content"])  # classified as nip04 candidate

    tripwire = MagicMock(
        side_effect=AssertionError("nip44.decrypt ran on a nip04-shaped event")
    )
    with patch.object(nip44, "decrypt", tripwire):
        assert svc.decrypt(evt) == "route me to nip04"
    tripwire.assert_not_called()


def test_nip44_payload_kind4_stays_on_nip44_primary(alice, bob):
    """The old gnostr convention (kind 4 carrying a NIP-44 payload) is untouched."""
    conv = nip44.get_conversation_key(
        bytes.fromhex(bob["priv"]), bytes.fromhex(alice["pub"])
    )
    payload = nip44.encrypt("nip44 inside kind 4", conv)
    evt = _event(payload, sender=bob["pub"], recipient=alice["pub"])
    assert not _svc(alice)._looks_like_nip04(payload)

    tripwire = MagicMock(
        side_effect=AssertionError("nip04.decrypt ran on a nip44 payload")
    )
    with patch.object(nip04, "nip04_decrypt", tripwire):
        assert _svc(alice).decrypt(evt) == "nip44 inside kind 4"
    tripwire.assert_not_called()


def test_kind_gate_shape_only_fires_for_kind4(alice, bob):
    """A nip04-shaped payload on kind 14/44/1059 must NOT take the nip04 route."""
    payload = nip04.nip04_encrypt("wrong kind", bob["priv"], alice["pub"])
    tripwire = MagicMock(side_effect=AssertionError("nip04 route opened on kind 14"))
    for kind in (14, 44, 1059):
        svc = _svc(alice)
        evt = _event(payload, sender=bob["pub"], recipient=alice["pub"], kind=kind)
        raised = None
        with patch.object(nip04, "nip04_decrypt", tripwire):
            try:
                svc.decrypt(evt)
            except AssertionError:
                raise AssertionError(f"nip04 tripwire fired on kind {kind}") from None
            except Exception as e:  # nip44 path rejects the payload: expected
                raised = e
        assert raised is not None, f"kind {kind} unexpectedly decrypted"
    tripwire.assert_not_called()


def test_self_authored_nip04_echo_decrypts_like_the_live_fixture(alice):
    """Live-fixture semantics (10007333...b16e): author == recipient == us.

    NIP-04 self-decryption is valid (self-addressed ECDH shared secret), so a
    nip04-shaped kind-4 we authored decrypts to plaintext — it is NOT handed
    back verbatim by the NIP-44 own-echo guard (probe finding, E2E against
    wss://bywinhck…4id.local 2026-12-05). Tripwired: nip44.decrypt never runs.
    """
    msg = "nip04-selftest-e2e"
    payload = nip04.nip04_encrypt(msg, alice["priv"], alice["pub"])
    evt = _event(payload, sender=alice["pub"], recipient=alice["pub"])
    svc = _svc(alice)
    n44_trip = MagicMock(
        side_effect=AssertionError("self nip04 echo must take the nip04 route")
    )
    with patch.object(nip44, "decrypt", n44_trip):
        assert svc.decrypt(evt) == msg
    n44_trip.assert_not_called()


def test_self_echo_nip44_payload_stays_verbatim(alice):
    """The own-echo guard still protects NIP-44 self-echoes (the original bug)."""
    payload = "2" + "A1b2C3d4E5f6" * 22  # nip44-shaped: long base64, no '?iv='
    evt = _event(payload, sender=alice["pub"])
    svc = _svc(alice)
    n04_trip = MagicMock(
        side_effect=AssertionError("self nip44 echo must not take nip04 route")
    )
    n44_trip = MagicMock(
        side_effect=AssertionError("self nip44 echo must stay verbatim")
    )
    with patch.object(nip04, "nip04_decrypt", n04_trip), patch.object(
        nip44, "decrypt", n44_trip
    ):
        assert svc.decrypt(evt) == payload
    n04_trip.assert_not_called()
    n44_trip.assert_not_called()


# --- criterion 4: wrong keypair keeps the encrypted-row behavior --------------


def test_wrong_keypair_raises_like_any_decrypt_error(alice, bob, carol):
    """bob -> carol nip04 ciphertext cannot be decrypted by alice's keypair."""
    payload = nip04.nip04_encrypt("not for you", bob["priv"], carol["pub"])
    evt = _event(payload, sender=bob["pub"], recipient=alice["pub"])
    svc = _svc(alice)

    result = {}

    def on_result(plaintext, error):
        result["plaintext"] = plaintext
        result["error"] = error

    svc.schedule_decrypt(evt, callback=on_result)
    deadline = time.time() + 5
    while not result and time.time() < deadline:
        time.sleep(0.01)

    assert result  # the worker completed
    assert result["plaintext"] is None
    assert isinstance(result["error"], Exception)  # dm-decrypt-error contract intact


def test_nip04_wrong_key_leaves_gateway_row_encrypted(
    alice, bob, carol, tmp_path, monkeypatch
):
    """Failed nip04 decrypt must leave the stored raw payload in dm_messages."""
    monkeypatch.setattr(
        GLib, "get_user_data_dir", lambda: str(tmp_path / "data"), raising=False
    )
    from gnostr.gateway.dm_gateway import SQLiteDMGateway

    gw = SQLiteDMGateway()
    gw.set_our_pubkey(alice["pub"])

    payload = nip04.nip04_encrypt("unreadable for us", bob["priv"], carol["pub"])
    evt = _event(payload, sender=bob["pub"], recipient=alice["pub"], event_id="d" * 64)
    gw.save_event(evt)

    svc = _svc(alice)
    svc._gateway = gw
    svc.schedule_decrypt(evt)

    deadline = time.time() + 5
    while not svc.signals and time.time() < deadline:
        time.sleep(0.01)
    assert svc.signals and svc.signals[0][0] == "dm-decrypt-error"

    rows = gw.get_thread(bob["pub"], 20, None)
    assert rows[0]["content"] == payload  # visible-encrypted row behavior preserved


# --- publishing side unchanged -------------------------------------------------


def test_encrypt_stays_pure_nip44(alice, bob):
    """DMService.encrypt never gained a nip04 branch (publish-side invariant)."""
    svc = _svc(alice)
    tripwire = MagicMock(side_effect=AssertionError("publish-side nip04!"))
    with patch.object(nip04, "nip04_encrypt", tripwire):
        payload = svc.encrypt("outbound stays nip44", bob["pub"])
    tripwire.assert_not_called()
    # NIP-44 payload shape: base64 of (version byte 2 || nonce || ct || mac),
    # never nip04-shaped (no `?iv=`) and decryptable only on the nip44 path.
    assert "?iv=" not in payload
    assert not _svc(bob)._looks_like_nip04(payload)
    conv = nip44.get_conversation_key(
        bytes.fromhex(alice["priv"]), bytes.fromhex(bob["pub"])
    )
    assert nip44.decrypt(payload, conv) == "outbound stays nip44"
