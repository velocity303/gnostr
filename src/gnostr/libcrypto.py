"""Shared OpenSSL libcrypto handle for the ctypes crypto fast paths.

VID-FLX1-FREEZE: pure-Python crypto (ChaCha20, AES) proved to be a
main-loop / worker-thread hazard on mobile ARM. The Flatpak runtime ships
OpenSSL, so nip44 (ChaCha20) and wallet/nip04 (AES-256-CBC) route bulk
symmetric work through EVP via ctypes and keep their pure-Python cores
as fallbacks. One loader, one probe, shared by all consumers.
"""

import ctypes
import ctypes.util


def load_libcrypto():
    """Locate OpenSSL libcrypto and configure the EVP prototypes we use.

    Returns the CDLL, or None when OpenSSL is absent (callers must then
    use their pure-Python fallback)."""
    for name in (
        ctypes.util.find_library("crypto"),
        "libcrypto.so.3",
        "libcrypto.so.1.1",
        "libcrypto.so",
    ):
        if not name:
            continue
        try:
            lib = ctypes.CDLL(name)
            lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
            lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
            lib.EVP_CIPHER_CTX_set_padding.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
            ]
            lib.EVP_CIPHER_CTX_set_padding.restype = ctypes.c_int
            for fn in ("EVP_chacha20", "EVP_aes_256_cbc"):
                getattr(lib, fn).restype = ctypes.c_void_p
            for fn in ("EVP_EncryptInit_ex", "EVP_DecryptInit_ex"):
                f = getattr(lib, fn)
                f.restype = ctypes.c_int
                f.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                    ctypes.c_char_p,
                    ctypes.c_char_p,
                ]
            for fn in ("EVP_EncryptUpdate", "EVP_DecryptUpdate"):
                f = getattr(lib, fn)
                f.restype = ctypes.c_int
                f.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_char_p,
                    ctypes.POINTER(ctypes.c_int),
                    ctypes.c_char_p,
                    ctypes.c_int,
                ]
            ctx = lib.EVP_CIPHER_CTX_new()
            if not ctx:
                continue
            cipher = lib.EVP_chacha20()
            lib.EVP_CIPHER_CTX_free(ctx)
            if cipher:
                return lib
        except (OSError, AttributeError):
            continue
    return None


LIBCRYPTO = load_libcrypto()


def evp_crypt(lib, init_fn, update_fn, cipher_fn, key, iv, data):
    """One-shot EVP en/decrypt with padding disabled (callers own PKCS#7).

    Returns the plaintext/ciphertext bytes, or None on any OpenSSL failure
    so callers can fall back to their pure-Python path."""
    if lib is None or not data:
        return None
    ctx = lib.EVP_CIPHER_CTX_new()
    if not ctx:
        return None
    try:
        if init_fn(ctx, cipher_fn(), None, key, iv) != 1:
            return None
        lib.EVP_CIPHER_CTX_set_padding(ctx, 0)
        out = ctypes.create_string_buffer(len(data) + 16)
        outl = ctypes.c_int(0)
        if (
            update_fn(ctx, out, ctypes.byref(outl), data, len(data)) != 1
            or outl.value != len(data)
        ):
            return None
        return out.raw[: outl.value]
    except Exception:
        return None
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)
