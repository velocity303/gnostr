"""pkcs7_unpad hardening (kanban t_1408fe25).

pkcs7_unpad runs on relay-supplied ciphertext: service/dm_service.py routes
kind-4 DM content through nip04.decrypt, so a hostile relay can feed
arbitrary bytes into the padding check. The padding compare is now
constant-time (hmac.compare_digest); these tests pin that the accept/reject
behavior is unchanged for valid and invalid padding.
"""

import pytest

from gnostr.wallet import nip04


@pytest.mark.parametrize("length", [0, 1, 5, 15, 16, 17, 31, 47])
def test_pad_unpad_roundtrip(length):
    data = (bytes(range(256)) * 2)[:length]
    padded = nip04.pkcs7_pad(data)
    assert len(padded) % 16 == 0
    assert nip04.pkcs7_unpad(padded) == data


def test_full_block_padding_added():
    padded = nip04.pkcs7_pad(b"0" * 16)
    assert padded == b"0" * 16 + bytes([16]) * 16
    assert nip04.pkcs7_unpad(padded) == b"0" * 16


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b"\x01" * 5, id="not-block-multiple"),
        pytest.param(b"0" * 15 + b"\x00", id="pad-byte-zero"),
        pytest.param(b"0" * 15 + b"\x11", id="pad-byte-over-block"),
        pytest.param(b"0" * 14 + b"\x01\x02", id="pad-bytes-disagree"),
        pytest.param(b"0" * 31 + b"\x02", id="pad-claims-two-sees-one"),
    ],
)
def test_invalid_padding_rejected(bad):
    with pytest.raises(ValueError):
        nip04.pkcs7_unpad(bad)


def test_valid_padding_accepted():
    assert nip04.pkcs7_unpad(b"hello" + bytes([11]) * 11) == b"hello"
