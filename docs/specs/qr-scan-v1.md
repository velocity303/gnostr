# QR Scan v1 — BOLT11 pay scan feasibility (spike)

spec_id: `lnw-qr-scan-v1` · status: **spike verdict** (feeds LNW-SPEC QR section)
date: 2026-12-21 · spike harness: `docs/specs/poc/`

## Verdict (TL;DR)

**Decode stack: `zxing-cpp` (Python bindings) + Pillow.** 16/16 decode on a
synthetic bolt11 test set (real spec vectors × size/rotation/contrast/blur/
invert transforms), avg **2.8 ms/image** on x86, Apache-2.0, 2 MB installed,
abi3 wheel (no ABI pinning to the runtime's Python).

**Camera: desktop path proven headless (v4l2 capture → decode MATCH); Librem 5
camera marked *pending phone verification*** — phosh has no camera portal and
the L5 sensor needs libcamera; the fallback ladder (clipboard / file / paste)
is the guaranteed path on mobile and is fully proven headless.

Per the OPTIMISTIC PATH directive: QR does not block wallet work — the fallback
ladder ships first; live camera is additive.

## Q1 — Decode library

| Candidate | License | Flatpak/runtime story | Decode rate (16-case set) | Avg CPU (Ryzen 9 3950X) | Installed size |
|---|---|---|---|---|---|
| **zxing-cpp** (`zxing-cpp` PyPI) | Apache-2.0 | cp36-**abi3** wheel, no system lib needed | **16/16** | **2.8 ms** | **2.0 MB** |
| pyzbar + libzbar | MIT / LGPL-2.1 (lib) | pure-Python wheel but needs `libzbar.so` — **not in org.gnome.Platform**; new flatpak module + LGPL note | 15/16 (misses inverted) | 4.5 ms | 0.1 MB + lib |
| opencv (`cv2.QRCodeDetector`) | Apache-2.0 | cp314 wheels exist | 13/16 (misses inverted, low-contrast, blur) | 8.9 ms | **79 MB** |
| pure-Python (qreader etc.) | varies | qreader pulls PyTorch — non-starter | not benchmarked | — | huge |

Decision: **zxing-cpp**. Highest decode rate (its `try_invert`/rotation
heuristics caught the inverted + rotated cases both zbar and cv2 missed),
smallest footprint, permissive license, abi3 wheel decouples from the runtime's
Python version. Pillow (MIT-CMU, 6 MB, cp314 wheel) is needed only to hand
decoded PNG bytes to zxing-cpp (bindings accept PIL images / numpy arrays).
Test set: 16 cases from `docs/specs/bolt11-vectors.json` (26 real BOLT-11
spec vectors, payloads 114–585 chars) × transforms; generator + runner in
`docs/specs/poc/qr_decode_poc.py` (exit 0 = all byte-exact).

## Q2 — Camera on GNOME desktop

Note: GTK4 has no `Gtk.Camera` widget; real options are (a) GStreamer
`v4l2src` in a `Gtk.Picture`/`Gtk.GLArea`, or (b) the Freedesktop **Camera
portal** + PipeWire (`pipewiresrc`) — what GNOME Snapshot does.

Proven headless on this rig (no physical webcam; `/dev/video0` is an OBS
Virtual Camera / v4l2loopback per operator):

1. Feed: `ffmpeg -re -loop 1 -i qr.png -f v4l2 /dev/video0`
2. Capture one frame via **ffmpeg v4l2** → decode → **MATCH** (byte-exact bolt11)
3. Capture one frame via **`gst-launch-1.0 v4l2src ! videoconvert ! pngenc`**
   (the exact stack a GTK4 app would use) → decode → **MATCH**

Residual: a real sensor adds focus/noise; zxing-cpp's tolerance on blur/jpeg
cases (see Q1 table) suggests it copes, but mark *verify on real hardware*.

## Q3 — Librem 5 verdict (device down; docs-based + selftest)

- **Camera portal: not available.** `xdg-desktop-portal-phosh` does not
  implement `org.freedesktop.portal.Camera` (Arch portal-backend matrix; phosh
  2025 retrospective contains no camera-portal work). Portal path is dead on
  phosh until upstream implements it.
- **Direct v4l2: possible but unproven.** The manifest already grants
  `--device=all`, so `/dev/video*` is visible in the sandbox. **But** the L5
  main camera is a raw Bayer sensor needing libcamera (debayer/3A); naive
  `v4l2src` may yield unusable frames, and `libcamerasrc` inside flatpak needs
  the libcamera IPA daemon — impractical in a sandbox.
- **Verdict: L5 camera = pending phone verification.** Ship the fallback
  ladder as the L5 primary; run `docs/specs/poc/qr_selftest.py` on the phone
  (3 lines below) to settle v4l2-usability when convenient.

## Q4 — Fallback ladder (all proven headless)

1. **File-picker decode** — `Gtk.FileDialog` → path → zxing-cpp: **MATCH**
   (host + CI-style ubuntu:24.04 container).
2. **Clipboard-image decode** — `Gdk.Clipboard.set_content(provider)` →
   `read_value_async(GdkPixbuf.Pixbuf)` → `save_to_bufferv("png")` → zxing-cpp:
   **MATCH** (GTK 4.14 under Xvfb, ubuntu:24.04 container).
3. **Paste lnbc string** — existing bolt11 parser path, zero new code.

## Q5 — Flatpak permissions

| Path | Manifest change | Risk |
|---|---|---|
| v4l2 direct | **none** — `--device=all` already present | broad device access already granted; no finer flatpak device exists (`--device=video` was rejected upstream, flatpak/flatpak#1715) |
| Camera portal + PipeWire | add `--socket=pipewire` (portal talk is allowed by default; access is gated by the permission-store prompt — GNOME Snapshot's manifest carries **no** camera finish-args) | low; pipewire socket is standard on GNOME runtimes |

## Recommended integration (for LNW-SPEC)

1. Ship decode stack (zxing-cpp + Pillow wheels as flatpak pip modules) with
   the fallback ladder: "Scan pays" dialog = [Paste invoice] [Pick image file]
   [Paste image from clipboard] — works everywhere, zero camera risk.
2. Desktop: add live camera preview via `v4l2src` (already permitted) decoding
   ~5–10 fps (2.8 ms/frame ≪ budget); L5: same code path, gated on
   `qr_selftest.py` result; portal path deferred until phosh ships it.
3. On decode: validate with existing bolt11 parser before showing pay sheet.

## Residual risks

- Real-camera optics (focus, glare, perspective) untested — loopback is a
  perfect-source proxy. Mitigation: zxing-cpp handled blur/rot45/low-contrast.
- L5 raw-sensor usability unknown until phone selftest (device down).
- zxing-cpp wheels are abi3 but C++ — pin version in manifest modules.
- Pillow addition (6 MB) is the only new runtime dep besides zxing-cpp (2 MB).

## Phone verification (Librem 5, when back up)

```
python3 -m pip install --user zxing-cpp pillow segno
python3 docs/specs/poc/qr_selftest.py     # [1] decode stack, [2] camera frame
# exit 0 = camera usable via v4l2src/libcamerasrc; exit 1 = use fallback ladder
```

## Evidence appendix

- Bench + test-set generator: this spike's `qr_decode_poc.py` (16/16, avg
  2.8 ms; pyzbar 15/16 @4.5 ms; opencv 13/16 @8.9 ms — full per-case table in
  PoC output).
- Loopback proof: `ffmpeg -re -loop 1 -i cam_qr.png -f v4l2 /dev/video0`
  feeder; capture via ffmpeg and via `gst-launch-1.0 v4l2src num-buffers=1 !
  videoconvert ! pngenc` → zxing-cpp decode → payload byte-exact MATCH.
- Clipboard/file proof: ubuntu:24.04 container (GTK 4.14, Xvfb):
  `file-picker decode: MATCH`, `clipboard-image decode: MATCH`.
- Portal matrix: Arch wiki Portal (backend) table — phosh backend lacks Camera;
  GNOME Snapshot flathub manifest — no camera finish-args; flatpak#1715 —
  `--device=all` is the sanctioned camera workaround.
