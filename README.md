# gnostr

gnostr is a native Linux Nostr client designed specifically for the GNOME Desktop environment. It leverages an adaptive user interface, providing a great experience on both desktop and mobile Linux devices, such as the Librem 5 or PinePhone.

## Features

[![Screenshot of gnostr](screenshot.png)](screenshot.png)

*   **Adaptive UI:** Utilizes `Adw.NavigationSplitView` for a sidebar layout on desktop and a navigation stack on mobile, ensuring a consistent and intuitive experience across different screen sizes.
*   **Secure Storage:** Private keys (nsec) are stored securely in the system keyring using `libsecret`, preventing exposure of sensitive data in plain text.
*   **Nostr Protocol:** Connects to relays via WebSockets to fetch and publish events — read and write: post, reply, like (NIP-25), repost (NIP-18), follow (kind-3 contact lists), and profile editing (kind-0), with NIP-01 OK-ack feedback per publish.
*   **Rich Content:** Inline images and video playback (`playbin3` + `gtk4paintablesink`), quote cards for `nostr:` references (NIP-19/NIP-21: npub, note, nevent, naddr long-form articles), thread view with reply trees.
*   **Profiles:** Full NIP-01/24 metadata (banner, bio, website), NIP-05 identity verification, LUD-16 lightning addresses, NIP-39 external identities, NIP-58 badges.
*   **GNOME Integration:** Built with GNOME technologies for seamless integration with the desktop environment.

## Getting Started

### Prerequisites

*   Python 3.11+
*   GTK4, libadwaita-1
*   GStreamer 1.0 with plugins (`playbin3`, `gtk4paintablesink`)
*   pytest, black, flake8 (for development)

### Building

Use Flatpak Builder to build this application.

```bash
flatpak-builder --force-clean --repo=repo build_dir tech.livingonlinux.gnostr.json
flatpak build-bundle repo gnostr.flatpak tech.livingonlinux.gnostr
```

Prebuilt flatpaks are available within the repo for Arm and x86. Each release
ships a `SHA256SUMS.txt` — verify a download with one command:
[docs/release-verification.md](docs/release-verification.md).

### Hardware-Accelerated Video (VA-API / V4L2)

**No environment variables are required in the default setup.** The Flatpak
manifest grants full device access (`--device=all`), which is what lets the
GNOME runtime's hardware codec plugins register their decoders:

- `va` plugin (VA-API): `vah264dec`, `vah265dec`, `vavp8dec`, `vavp9dec` — Intel/AMD/NVIDIA GPUs
- `v4l2codecs` plugin (V4L2 stateless): `v4l2slh264dec`, `v4l2slh265dec`, … — e.g. the Librem 5's i.MX8M VPU

(The legacy `gst-vaapi` element names `vaapih264dec`/`v4l2h264dec` no longer
exist in the GNOME 50 runtime.) `playbin3`/`decodebin3` prefer these by rank
and fall back to software (`avdec_h264` via `org.freedesktop.Platform.ffmpeg-full`)
automatically when no hardware decoder is available or the stream profile is
not supported in hardware (e.g. H.264 High 4:4:4).

At startup of the first video, gnostr logs which path it found:

```
🎬 [Video] HW decode available: vah264dec, vah265dec, ...
🎬 [PERF] <url> decoders=['vah264dec'] video_caps=...
```

If you see `decoders=['avdec_h264']`, GStreamer fell back to software decoding.
Capture both lines with `GNOSTR_VIDEO_LOG=1 flatpak run tech.livingonlinux.gnostr`.

You only need an environment variable when making a deliberate choice — hybrid
GPUs, an unusual driver stack, or a software-fallback problem you are diagnosing:

| Situation | What to set |
|---|---|
| Intel integrated (HD/UHD) or AMD on older Mesa: wrong driver picked | `LIBVA_DRIVER_NAME=i965` (Intel Gen7–9), `crocus` (Intel on older Mesa), `radeonsi` (AMD) |
| AMD RDNA2 or newer (RX 5000+) | Nothing — recent Mesa selects the Vulkan video path automatically; do **not** force `radeonsi` |
| NVIDIA | The Flatpak already bundles software decode (`org.freedesktop.Platform.ffmpeg-full`), so video always works; for NVDEC hardware decode install the optional extension `flatpak install flathub org.freedesktop.Platform.VAAPI.nvidia` (no env var) |
| Hybrid graphics (iGPU + dGPU): pin which GPU decodes | The `va` plugin auto-selects a render node; the modern plugin has no pin knob (`GST_VAAPI_DRM_DEVICE` is legacy gst-vaapi only — *from-source installs*) |
| gst-vaapi refuses to load a non-default driver (*from-source / distro install only* — the Flatpak manifest already bakes this in via `--env`) | `GST_VAAPI_ALL_DRIVERS=1` |

Because gnostr ships as a Flatpak, these must be passed through Flatpak, not your
shell:

```bash
flatpak run --env=GST_VAAPI_DRM_DEVICE=/dev/dri/renderD128 tech.livingonlinux.gnostr
# make it permanent:
flatpak override --user --env=GST_VAAPI_DRM_DEVICE=/dev/dri/renderD128 tech.livingonlinux.gnostr
```

### Tor / Privacy

gnostr can route its traffic (relays, LNURL, media) through a local
tor SOCKS5 proxy — you run the standard `tor` daemon, gnostr talks to it.
With the proxy enabled, `.onion` relays work and your IP is hidden from
clearnet relays.

> **Note — what the proxy is for:** routing *everything* through tor is not
> the goal. It exists so `.onion` relays and media work (their hostnames go
> to tor untouched and never hit your local resolver) and so clearnet relay
> connections hide your IP. Some clearnet traffic deliberately bypasses the
> proxy because tor exit nodes are blocked or heavily throttled there —
> most importantly YouTube downloads (yt-dlp), which fail outright when
> routed through tor. The proxy is a privacy route for onion/clearnet
> relays, not a blanket anonymizer for every media host.

Quick start:

```bash
sudo dnf install tor        # or: apt install tor / pacman -S tor
sudo systemctl enable --now tor
```

Then enable the proxy in Preferences (host `127.0.0.1`, port `9050`).
The Flatpak reaches a host-loopback tor out of the box (shared network
namespace — verified on the Librem 5). Full guide — distro install lines,
minimal `torrc`, verification one-liners, Librem 5 system-tor note (Orbot
does not apply under Phosh), and what the sidebar tor icon means:
[docs/tor-setup.md](docs/tor-setup.md).

### Running Tests

```bash
# Run with xvfb for headless display
xvfb-run pytest tests/

# Or run without xvfb (if display available)
pytest tests/
```

### Linting

```bash
# Format code
black src/ tests/
isort src/ tests/

# Check linting
flake8 src/ tests/ --max-line-length=120
```

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for build conventions, the test/lint
gate, and the DOX documentation contract.

## License

This project is licensed under the MIT License. See the LICENSE file for details.
