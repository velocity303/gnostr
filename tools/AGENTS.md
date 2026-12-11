# DOX — tools/

## Purpose
Developer helper scripts for the two phone targets. Not shipped in the Flatpak.

## Devices
- `librem5` (phosh, SSH alias in ~/.ssh/config): screenshots via `grim` (works out of the box).
- `librem5-pm` (Plasma Mobile/postmarketOS, user@192.168.5.183): screenshots via `tools/pmshot`.

## Work Guidance
- `pmshot <local.png>` — Plasma Mobile capture. Pitfalls discovered 2026-09-17 (all must hold or frames come back frozen/identical bytes):
  1. grim fails: this KWin wlroots build exposes no zwlr-screencopy protocol.
  2. Legacy org.kde.kwin.Screenshot API is gone; portal Screenshot requests are accepted but never answered (interactive and non-interactive).
  3. Working path is `spectacle -b -n -o` on the session bus (`/tmp/dbus-*`, NOT /run/user/10000/bus — Plasma runs under dbus-run-session).
  4. The capture buffer FREEZES when the screen blanks/locks: identical bytes for any content. Screen lock AND screen blanking are disabled on the device; if shots go stale, check `/sys/class/backlight/backlight-dsi/bl_power` (0=on) and power settings.
- Plasma Mobile gotchas: pmOS does not autoreconnect Wi-Fi on reboot; FDE prompt blocks boot (keep FDE, prompt once per boot; no clean way to disable post-install — chosen at flash time).
- App deploy to PM: tarball the `repo` dir from librem5, `flatpak remote-add --user gnostr-local file:///home/user/lab/repo` (no-gpg-verify), `flatpak install --user --reinstall`.
- GNOME 50 runtime update removed `appstream-compose` from the SDK sandbox; flatpak-builder now fails on that final step only. Workaround: `flatpak build-export repo build-dir` manually (verify `build-dir/metadata` has `command=gnostr`, not pytest) + `flatpak install --reinstall`.
- On PM the app logged `Unable to create a GL context` (GTK fell back off GL); rendering works, watch for it if visuals regress. `GSK_RENDERER=cairo` forces the software renderer explicitly.
- `pm_onboarding_evidence.py` — drives the P1 create-account + backup-gate flow on the librem5 rig and collects the grim-shot acceptance evidence for `docs/onboarding-key-management.md` (issue #14). Stops before `_finish()`: never writes to the keyring, never touches the user's login.

## Live Nostr Probes
- `probe_article_goals.py` / `probe_article_goals2.py` — live NIP-75 goal
  probes against public relays: discover kind-9041 goals, test `#a` filter
  support on real relays, and confirm how goal receipts land (spec
  nipw2026-1210-article-goals-v1 open questions; the client-side `a` re-match
  makes relay filter behavior non-load-bearing).
- `probe_goal_zap_legA.py` — goal-zap live E2E leg A (settled 2026-12-10):
  zaps live goals through `zaps.lnurl.resolve_target` (`lud16` is the reliable
  identifier; raw `lnurl`/`l06` fields are often unpopulated) and verifies
  9735 receipts land on the goal's relays with the goal id in the top-level
  e tag — the evidence behind flipping `GNOSTR_GOALS_TALLY` default ON.

## Child DOX Index
None.
