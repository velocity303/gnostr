"""EVP (libcrypto) fast paths must be byte-identical to the pure cores.

VID-FLX1-FREEZE: nip44.chacha20_xor and wallet/nip04.aes_cbc_* prefer
OpenSSL through ctypes; these tests pin the fast path against the
pure-Python fallback so a loader or IV-layout mistake can never silently
change ciphertext.
"""

import os

import ecdsa

from gnostr import nip44
from gnostr.libcrypto import LIBCRYPTO
from gnostr.wallet import nip04


def test_chacha20_evp_matches_pure():
    if nip44._LIBCRYPTO is None:
        import pytest

        pytest.skip("no libcrypto in this environment")
    rng = os.urandom
    key, nonce = rng(32), rng(12)
    for size in (1, 63, 64, 65, 5000):
        data = rng(size)
        fast = nip44.chacha20_xor(key, 7, nonce, data)
        orig = nip44._LIBCRYPTO
        nip44._LIBCRYPTO = None
        try:
            slow = nip44.chacha20_xor(key, 7, nonce, data)
        finally:
            nip44._LIBCRYPTO = orig
        assert fast == slow, f"chacha20 mismatch at size {size}"


def test_aes_cbc_evp_matches_pure():
    if LIBCRYPTO is None:
        import pytest

        pytest.skip("no libcrypto in this environment")
    rng = os.urandom
    key, iv = rng(32), rng(16)
    for size in (16, 240, 4096):
        data = rng(size)
        orig = nip04.LIBCRYPTO
        ct_fast = nip04.aes_cbc_encrypt(key, iv, data)
        nip04.LIBCRYPTO = None
        try:
            ct_pure = nip04.aes_cbc_encrypt(key, iv, data)
            pt_fast = nip04.aes_cbc_decrypt(key, iv, ct_pure)
        finally:
            nip04.LIBCRYPTO = orig
        assert ct_fast == ct_pure, f"AES encrypt mismatch at size {size}"
        assert pt_fast == data, f"AES decrypt mismatch at size {size}"


def test_nip04_roundtrip_still_works():
    priv = os.urandom(32)
    sk = ecdsa.SigningKey.from_string(priv, curve=ecdsa.SECP256k1)
    pub = sk.get_verifying_key().pubkey.point.x()
    priv_hex, pub_hex = priv.hex(), "%064x" % pub
    msg = "hello nip-04 " + "x" * 300
    payload = nip04.nip04_encrypt(msg, priv_hex, pub_hex)
    assert nip04.nip04_decrypt(payload, priv_hex, pub_hex) == msg
