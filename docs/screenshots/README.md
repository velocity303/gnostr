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

## Limits, stated plainly

- These frames are the **logged-out welcome screen**: the sandboxed app has no
  account, and the main window (sidebar, Sync log, Copy handle, Support) is only
  reachable after login. Seeding the keyring inside the harness fails —
  libsecret answers `g-io-error-quark: user interaction failed` because
  `flatpak-builder --run` has no secrets service / portal on its session bus —
  so main-window frames require either a device or a harness with a keyring
  daemon.
- **No Librem 5 device frames yet**: both phones are unreachable from this host
  (`192.168.5.183`, `192.168.5.236`: no route) and the FLX1 (`192.168.5.167`)
  rejects our key. The 540×1170 frames + the detection probe are the substitute.
- `docs/screenshots/relay-log-*.png` are pre-existing frames from earlier
  work, kept for context.
