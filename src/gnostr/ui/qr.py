"""QR decode helpers (ln-wallet-ux-v1 §6.1).

Contract (stable regardless of library choice): ``decode_qr_bytes(data)``
and ``decode_qr_file(path)`` return the decoded string or ``None``.
They NEVER raise on garbage input — ``None`` means "no QR found" and the
caller toasts. Decode stack per the LNW-QR-SPIKE verdict (qr-scan-v1):
zxing-cpp + Pillow. Both are optional at runtime: ImportError collapses to
``None`` so the Wallet page degrades to the "No QR code found" toasts
instead of crashing (the flatpak ships both wheels; bare installs may not).
"""

from __future__ import annotations


def decode_qr_bytes(data: bytes) -> str | None:
    """Decode the first QR code in PNG/JPEG bytes; None if none/invalid."""
    if not data:
        return None
    try:
        import io

        import zxingcpp
        from PIL import Image
    except ImportError:
        return None
    try:
        img = Image.open(io.BytesIO(data))
        for result in zxingcpp.read_barcodes(img):
            text = (result.text or "").strip()
            if text:
                return text
    except Exception:
        return None
    return None


def decode_qr_file(path: str) -> str | None:
    """Decode the first QR code in an image file; None if none/invalid."""
    try:
        with open(path, "rb") as fh:
            return decode_qr_bytes(fh.read())
    except OSError:
        return None
