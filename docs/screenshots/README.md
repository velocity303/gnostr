# Vocabulary toggle — run evidence (NIPW-UA Pick 1)

Captured with `tools/vocab_evidence.sh` (the `docs/evidence/vocab_evidence_runs_v5_v6.sh`
copies are the exact invocations that produced these frames) on isolated Xvfb
displays — 1280×800 for desktop, 540×1170 for Librem-5-width phone — running the
Flatpak from `flatpak-builder --run` with a throwaway data home per run
(`HOME=/tmp/run`, `GSETTINGS_BACKEND=keyfile`), so no real account or keyring is
touched.

| frame | display | GSettings state | what it proves |
|---|---|---|---|
| `desktop_first_install_technical_*` | 1280×800 | default (desktop → technical on) | fresh install keeps technical names |
| `desktop_friendly_*` | 1280×800 | `show-technical-names false` | app runs healthy in friendly mode |
| `desktop_back_to_technical_*` | 1280×800 | flipped back to `true` | toggle-off state restores technical copy |
| `phone_first_install_friendly_*` | 540×1170 | unset → `ensure_defaults` writes `false` | mobile first install defaults to friendly |
| `phone_technical_*` | 540×1170 | `show-technical-names true` | technical names on at phone width |

`docs/evidence/probe_phone_display_detect.log` is the in-app detection proof at
540px: `form factor: mobile`, `show_technical_names(): False`, and the resolved
strings `Servers`, `Sync log`, `Copy handle (npub)`, `Recovery key`, `Support`,
`Show technical names`.

## Librem 5 device frames (`librem5-*.png`)

Captured on a real Librem 5 (PureOS, phosh, 720×1440, `grim`) with the
`feat/nipw-ua-vocabulary` Flatpak installed as `tech.livingonlinux.gnostr`.
The rig restores itself after every run (key removed from the keyring,
`~/.var/app/tech.livingonlinux.gnostr` and the GSettings tree wiped), so each
run starts from a true fresh install. Reproduce with
`tools/vocab_device_evidence.sh` (welcome/menu), `vocab_device_evidence6.sh`
(login + Settings), `vocab_device_evidence3.sh` (Servers/Relays tab),
`vocab_device_evidence4.sh` (Network tab), `vocab_device_evidence5.sh`
(Advanced group); all drive the UI through `tools/vocab_device_atspi.py`
(scoped AT-SPI clicks — unscoped name matches hit labels *behind* dialogs).
Raw per-run logs: `docs/evidence/librem5_run*.txt`.

| frame | toggle state | what it proves |
|---|---|---|
| `librem5-friendly-welcome.png` | fresh install → `false` (mobile default) | `ensure_defaults` fires on device; welcome copy friendly |
| `librem5-technical-welcome.png` | `true` | same screen, technical default |
| `librem5-friendly-menu.png` / `librem5-technical-menu.png` | logged in, both states | main-window chrome in both modes |
| `librem5-friendly-login.png` | `false` | key field reads **"Recovery key"**, password field **"Password (for a protected recovery key)"** |
| `librem5-technical-login.png` | `true` | byte-identical pre-change strings: **"Private Key"**, **"Password (ncryptsec only)"** |
| `librem5-friendly-settings-account.png` | `false` | Settings tab label **"Servers"** (not "Relays") |
| `librem5-technical-settings-account.png` | `true` | Settings tab label **"Relays"** |
| `librem5-friendly-settings-servers.png` | `false` | "Servers" page: "Add new server", **"Sync log"** collapsible |
| `librem5-technical-settings-relays.png` | `true` | "Relays" page: technical twin of the same page |
| `librem5-friendly-settings-network.png` | `false` | proxy/Tor copy says "servers", no "relay" outside URLs |
| `librem5-technical-settings-network.png` | `true` | technical twin of the Network page |
| `librem5-friendly-settings-advanced.png` | `false` | **Advanced → "Show technical names" switch, off** |
| `librem5-technical-settings-advanced.png` | `true` | same switch **on**, tab bar back to "Relays" |

## Limits, stated plainly

- The sandbox frames above are the **logged-out welcome screen**: the sandboxed
  app has no account, and libsecret answers `g-io-error-quark: user interaction
  failed` inside `flatpak-builder --run` (no secrets service on its bus). The
  device frames close that gap — they include logged-in main-window surfaces.
- `docs/screenshots/relay-log-*.png` are pre-existing frames from earlier
  work, kept for context.
