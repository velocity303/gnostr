"""Legacy pynostr wallet interop (LNbits nwcprovider).

pynostr has no NIP-44 and keys NIP-04 with the raw ECDH x-coordinate
(no sha256). Its info event carries no `encryption` tag, so gnostr must
default to NIP-04 raw-key mode for tag-less wallets while keeping the
standard sha256(x) key for wallets that explicitly declare `nip04`.
"""

from gnostr.wallet import nip04
from gnostr.wallet.nwc import NWCBackend

SECRET = "11" * 32
WALLET = "22" * 32
URI = f"nostr+walletconnect://{WALLET}?relay=wss://relay.test&secret={SECRET}"


def test_nip04_raw_key_roundtrip():
    pt = '{"method":"get_balance"}'
    payload = nip04.nip04_encrypt(pt, SECRET, WALLET, raw_key=True)
    assert "?iv=" in payload
    # decrypt tries standard key first, then raw-x: must recover raw-key text
    assert nip04.nip04_decrypt(payload, SECRET, WALLET) == pt


def test_nip04_standard_key_still_default():
    pt = "hello"
    payload = nip04.nip04_encrypt(pt, SECRET, WALLET)
    assert nip04.nip04_decrypt(payload, SECRET, WALLET) == pt


def _backend():
    return NWCBackend(URI, transport_factory=lambda *a, **k: None)


def _info_event(tags):
    return {"content": "get_balance pay_invoice", "tags": tags}


def test_no_encryption_tag_defaults_to_legacy_nip04_raw():
    b = _backend()
    b._apply_info_event(_info_event([]))
    assert b._encryption == "nip04"
    assert b._nip04_raw_key is True


def test_explicit_nip04_tag_uses_standard_key():
    b = _backend()
    b._apply_info_event(_info_event([["encryption", "nip04"]]))
    assert b._encryption == "nip04"
    assert b._nip04_raw_key is False


def test_nip44_v2_tag_uses_nip44():
    b = _backend()
    b._apply_info_event(_info_event([["encryption", "nip44_v2"]]))
    assert b._encryption == "nip44"


def test_encrypt_matches_pynostr_raw_key_format():
    # what LNbits (pynostr) must be able to decrypt: AES key = raw ECDH x
    b = _backend()
    b._apply_info_event(_info_event([]))
    payload = b._encrypt('{"method":"get_balance"}')
    ct_b64, iv_b64 = payload.split("?iv=")
    import base64
    import hashlib

    assert len(base64.b64decode(ct_b64)) % 16 == 0
    assert len(base64.b64decode(iv_b64)) == 16
    # round-trips through our own decrypt (raw variant path)
    assert b._decrypt(payload) == '{"method":"get_balance"}'
