#!/usr/bin/env python3
"""QR decode PoC for the gnostr bolt11 pay flow (spike: docs/specs/qr-scan-v1.md).

Headless by design: runs in CI with no display and no camera.

Modes:
  qr_decode_poc.py                 generate a synthetic bolt11 QR test set
                                   (real BOLT-11 spec vectors x size/contrast/
                                   rotation/degradation transforms) and assert
                                   zxing-cpp round-trips every image byte-exact
  qr_decode_poc.py IMG [IMG...]    decode the given image files (the file-
                                   picker / clipboard-bytes decode path)

Dependencies (all have cp314 wheels for the org.gnome.Platform runtime):
    zxing-cpp (Apache-2.0, ~2 MB installed)  - decode
    pillow    (MIT-CMU,    ~6 MB installed)  - image handling
    segno     (BSD-3,      already bundled)  - QR generation (test set only)
"""

import io
import json
import os
import sys
import time

import zxingcpp
from PIL import Image, ImageFilter, ImageOps

HERE = os.path.dirname(os.path.abspath(__file__))
VECTORS = os.path.normpath(os.path.join(HERE, "..", "bolt11-vectors.json"))

# (case name, vector index, QR module scale, degradation transform)
CASES = [
    ("clean_small", 0, 2, "none"),
    ("clean_tiny", 1, 1, "none"),
    ("clean_large", 2, 6, "none"),
    ("rot5", 3, 3, "rot5"),
    ("rot15", 4, 3, "rot15"),
    ("rot45", 5, 4, "rot45"),
    ("lowcontrast", 6, 4, "lowcontrast"),
    ("inverted", 7, 3, "invert"),
    ("gray_on_white", 8, 3, "grayfg"),
    ("jpeg40", 9, 4, "jpeg40"),
    ("downscaled", 10, 8, "downscale"),
    ("long_payload", 12, 3, "none"),
    ("rot15_lowcontrast", 13, 4, "rot15_lowc"),
    ("tiny_long", 18, 2, "none"),
    ("jpeg60_rot10", 14, 4, "jpeg60_rot10"),
    ("blur", 15, 5, "blur"),
]


def _degrade(img, kind):
    img = img.convert("RGB")
    if kind == "none":
        return img
    if kind.startswith("rot"):
        ang = int(kind[3:].split("_")[0])
        return ImageOps.expand(img, border=40, fill="white").rotate(
            ang, fillcolor="white"
        )
    if kind == "lowcontrast":
        return ImageOps.grayscale(img).point(lambda p: 90 + p * 100 // 255)
    if kind == "rot15_lowc":
        img = ImageOps.expand(img, border=40, fill="white").rotate(
            15, fillcolor="white"
        )
        return ImageOps.grayscale(img).point(lambda p: 80 + p * 110 // 255)
    if kind == "invert":
        return ImageOps.invert(ImageOps.grayscale(img))
    if kind == "grayfg":
        g = ImageOps.grayscale(img).point(lambda p: 0 if p < 128 else 255)
        return g.point(lambda p: 110 if p == 0 else 255)
    if kind.startswith("jpeg"):
        q = int(kind[4:].split("_")[0])
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=q)
        out = Image.open(buf).convert("RGB")
        if kind.endswith("rot10"):
            out = ImageOps.expand(out, border=30, fill="white").rotate(
                10, fillcolor="white"
            )
        return out
    if kind == "downscale":
        return img.resize((240, 240), Image.LANCZOS)
    if kind == "blur":
        return img.filter(ImageFilter.GaussianBlur(1.2))
    raise ValueError(kind)


def make_qr(payload, scale):
    import segno

    buf = io.BytesIO()
    segno.make(payload, error="M").save(buf, kind="png", scale=scale, border=4)
    buf.seek(0)
    return Image.open(buf)


def decode(img):
    """Decode one QR from a PIL image. Returns text or None."""
    res = zxingcpp.read_barcodes(img)
    return res[0].text if res else None


def run_selftest():
    vectors = [
        v
        for v in json.load(open(VECTORS))["vectors"]
        if isinstance(v, str) and v.startswith("lnbc")
    ]
    failures = 0
    times = []
    for name, vi, scale, kind in CASES:
        payload = vectors[vi]
        img = _degrade(make_qr(payload, scale), kind)
        t0 = time.perf_counter()
        got = decode(img)
        dt = (time.perf_counter() - t0) * 1000
        times.append(dt)
        ok = got == payload
        failures += 0 if ok else 1
        print(
            f"  {name:18s} {img.size[0]:4d}px len={len(payload):4d} "
            f"{'OK  ' if ok else 'FAIL'} {dt:6.1f} ms"
        )
    avg = sum(times) / len(times)
    print(f"\n{len(CASES) - failures}/{len(CASES)} decoded, avg {avg:.1f} ms/image")
    return 0 if failures == 0 else 1


def run_files(paths):
    rc = 0
    for p in paths:
        got = decode(Image.open(p))
        print(f"{p}: {got if got else 'NO QR FOUND'}")
        rc |= 0 if got else 1
    return rc


if __name__ == "__main__":
    sys.exit(run_files(sys.argv[1:]) if len(sys.argv) > 1 else run_selftest())
