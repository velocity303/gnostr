#!/usr/bin/env python3
"""qr_selftest: verify this device can (1) decode bolt11 QRs and (2) capture a
camera frame that zxing-cpp can read. Run on the Librem 5 (or any Linux box).

    python3 -m pip install --user zxing-cpp pillow segno   # once
    python3 qr_selftest.py                                # then

Exit 0 = decode stack good AND camera frame decoded. Exit 1 = decode stack
good but camera frame failed (use the fallback ladder / report which camera
pipeline produced the frame). Exit 2 = decode stack broken.
"""

import subprocess
import sys
import tempfile

SAMPLE = (
    "lnbc100u1p3sjq0zpp5q9h28gqkx0l0h7q2v3n8m6x4z2c9d7f1a3e5g7i9k1m3o5q7s9u"
    "2v4x6z8b2d4f6h8j0l2n4p6r8t0v2x4z6b8d0f2h4j6l8n0p2r4t6v8x0z2q9v3xk"
)


def step_decode():
    import io

    import segno
    import zxingcpp
    from PIL import Image

    buf = io.BytesIO()
    segno.make(SAMPLE, error="M").save(buf, kind="png", scale=4, border=4)
    buf.seek(0)
    res = zxingcpp.read_barcodes(Image.open(buf))
    ok = bool(res) and res[0].text == SAMPLE
    print(f"[1] decode stack (zxing-cpp + pillow + segno): {'OK' if ok else 'BROKEN'}")
    return ok


def step_camera():
    import zxingcpp
    from PIL import Image

    dev = "/dev/video0"
    with tempfile.NamedTemporaryFile(suffix=".png") as tf:
        pipelines = [
            [
                "gst-launch-1.0",
                "-q",
                "v4l2src",
                f"device={dev}",
                "num-buffers=1",
                "!",
                "videoconvert",
                "!",
                "video/x-raw,format=RGB",
                "!",
                "pngenc",
                "!",
                "filesink",
                f"location={tf.name}",
            ],
            # L5 main camera is a raw sensor; if plain v4l2 yields garbage,
            # libcamera (if present on the host) does debayer/3A:
            [
                "gst-launch-1.0",
                "-q",
                "libcamerasrc",
                "num-buffers=1",
                "!",
                "videoconvert",
                "!",
                "video/x-raw,format=RGB",
                "!",
                "pngenc",
                "!",
                "filesink",
                f"location={tf.name}",
            ],
        ]
        for pipe in pipelines:
            try:
                r = subprocess.run(pipe, capture_output=True, timeout=20)
            except FileNotFoundError:
                print("[2] camera: gst-launch-1.0 not installed")
                return False
            if r.returncode != 0:
                continue
            res = zxingcpp.read_barcodes(Image.open(tf.name))
            label = pipe[1]
            if res:
                print(f"[2] camera frame via {label}: DECODED {res[0].text[:24]}...")
                return True
            print(
                f"[2] camera frame via {label}: captured but no QR in frame "
                "(point camera at a QR, or raw sensor needs libcamera)"
            )
    return False


if __name__ == "__main__":
    if not step_decode():
        sys.exit(2)
    sys.exit(0 if step_camera() else 1)
