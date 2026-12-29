# Release Pipeline v1 (`release-pipeline-v1`)

- **Status:** v1 — spec candidate. No code on this card; §8 checklists are the cut lines for impl cards.
- **Rev 2 (2026-12-21):** §3.1 gate amended to compare the tag *base* (`-rcN` stripped) against `__version__`; §2.2 clarified (mirror holds the base version only). Fixes the rev-1 contradiction between §2.1 rc promotion ("same commit, never re-cut") and the literal-equality gate, which reddened one leg of every rc→final promotion (REL-R1 review finding, kanban t_a2ee5be4 / t_30576030). No behavior change for plain `vX.Y.Z` tags.
- **Rev 3 (2026-12-28, VER-SYNC card t_072729e9):** §2.3 amended — the bundle-carried `/app/share/gnostr/VERSION` file is now the FIRST version source. The canonical `scripts/deploy_gnostr.sh` (copy landed in the repo) stamps the repo-root VERSION with `git describe --tags --always --dirty` before every lab build; the release workflow writes the exact tag; meson installs the file when present. `dialogs.app_version()` precedence: VERSION file → `get_application_version()` → `__version__`.
- **Author:** researcher (miku), 2026-12-21. Source: WATCH-RELEASES kanban card (James 2026-12-20, nostr-watch digest 2026-12-21).
- **Claim under test:** gnostr's distribution bottleneck is not store listings — it is *release consistency* (version truth, mirror parity, public reachability). The Android-native channels the digest celebrated (Zapstore, Obtainium) do not accept a Flatpak app; the mobile-Linux port of that pattern is a one-tap `.flatpakref` + a human-key-gated release train.

```json
{
  "spec_id": "gnostr-release-pipeline-v1",
  "domain": "release-infra",
  "claim": "A tag-gated release train (tag==__version__ CI gate, generated release notes, aggregate SHA256SUMS, human-approved GitHub mirror sync with assets) plus a public one-tap .flatpakref gives gnostr gatekeeper-free distribution on mobile Linux today; Zapstore and Obtainium are APK-only and stay parked behind an explicit APK-port checklist.",
  "citations": [
    "zapstore.dev/help/publish (zsp 2.x, NIP-C1 claim, arm64-v8a APK requirement, rate limits)",
    "Obtainium wiki pages/deep_links.en.md + lib/app_sources/ (no gitea source; APK-only installer)",
    "feather.dergigi.com/blog/speaking-feather-into-existence/ (human key-gate: laptop builds, Amber signs publication)",
    "Gitea 1.26.2 API: POST /repos/{owner}/{repo}/releases generate_release_notes, /releases/generate-notes",
    "flatpak(1): build-bundle --gpg-sign, .flatpakref / x-scheme-handler"
  ],
  "code_contract": {
    "api_or_abi": "§3 CI deltas to .gitea/workflows/release-flatpak.yaml; §8 R1-R6 impl cards; no app API changes except §2.3 version read",
    "test_vectors": ["§9 V1-V6"],
    "standardness_vs_consensus": "flatpakref/ostree is upstream flatpak standard; Zapstore claim (NIP-C1) and NIP-82 channels are Zapstore-specific; Obtainium deep links are Obtainium-specific."
  },
  "open_questions": [
    "§6.3: RESOLVED 2026-12-21 (James): GPG with a fresh dedicated release key — offline primary + signing subkey, uid 'LivingOnLinux Release Signing <releases@livingonlinux.tech>', cross-signed by an existing email key, published on keys.openpgp.org, fingerprint pinned in-repo. James generates the key and sets up custody at home after vacation.",
    "§4.2: RESOLVED 2026-12-21 (James): Cloudflare R2 bucket behind a custom domain (e.g. repo.livingonlinux.tech); zero egress. Bucket setup by James after vacation.",
    "§7: whether tag push itself gets a gated workflow_dispatch or stays a human `git tag && git push`"
  ]
}
```

---

## §0 Scope and non-goals

**Scope (v1):** release cadence + versioning (§2), CI release-job hardening (§3), ranked distribution targets with per-target checklists (§4, §8), Librem 5 install story (§5), signing story (§6), human key-gate for agent-driven releases (§7).

**Non-goals (v1):** Flathub submission (explicitly out, revisit v2 — app id `tech.livingonlinux.gnostr` is already Flathub-shaped); Android APK port (Zapstore/Obtainium become live only if this happens; §4.4 checklist parked); any change to app runtime behavior beyond the one-line version read (§2.3).

## §1 Current state (verified 2026-12-21)

| Fact | Evidence |
|---|---|
| Tag-driven release workflow exists on main | `.gitea/workflows/release-flatpak.yaml`: `v*` tag → amd64+aarch64 bundles + per-file `.sha256` → Gitea release assets |
| It works | Gitea releases v0.1.0-rc1/v0.2.0/v0.3.0 each carry 4 assets (2 bundles + 2 sha256) |
| GitHub mirror is human-gated | global hook `~/.git-hooks/pre-push` prints "GITHUB PUSH BLOCKED: set ALLOW_GITHUB_PUSH=1 after James's audit"; agents may not set the flag (MIRROR-SYNC precedent) |
| **Mirror drift** | GitHub `velocity303/gnostr` v0.3.0 release has **zero assets** (v0.2.0 has all four) — mirror sync copies tags, not release assets |
| **Gitea is LAN-only** | `http://192.168.5.134:3000` — external users cannot download any release; GitHub mirror is the only public channel |
| **Version drift** | `src/gnostr/__init__.py` says `__version__ = "0.1.0"` while latest tag is `v0.3.0`; manifest has no `x-app-version` |
| Tag hygiene | a malformed bare `0.1` tag exists alongside `v*` tags |
| No changelog / notes | release name == tag; body empty; no CHANGELOG.md |
| No signing | bundles are sha256'd but cryptographically unsigned |
| Forge | Gitea 1.26.2 (release-notes generation API available) |

## §2 Versioning, cadence, changelog

### §2.1 Version scheme
- Semver `X.Y.Z`. Tags: `vX.Y.Z`; prereleases `vX.Y.Z-rcN` (created as `prerelease: true`).
- `vX.Y.Z` MUST be reachable from `main`. Retire bare-number tags (`0.1`); do not reuse that shape.
- Promote an rc by tagging the **same commit** `vX.Y.Z` after phone soak — never re-cut content between rc and final.

### §2.2 Single version truth
The **tag is authoritative**. `src/gnostr/__init__.py::__version__` is the in-repo mirror of it. The release PR (the commit the tag lands on) MUST bump `__version__` to match. CI enforces (§3.1). This is the shortest fix for the drift in §1 — no codegen, one assert.

**Rev 2 clarification:** the mirror holds the **base version** `X.Y.Z` and never carries a prerelease suffix — an rc tag (§2.1) does not change `__version__`. One release PR bumps it once to `X.Y.Z`; both `vX.Y.Z-rcN` and the final `vX.Y.Z` on that same commit pass the gate (§3.1). An rc-suffixed mirror value (e.g. `__version__ = "0.5.0-rc1"`) is a spec violation and reddens the gate for every tag shape.

### §2.3 App-visible version
Release job writes `"x-app-version": "<X.Y.Z>"` into the manifest copy it builds from (build-time only, not committed). About-dialog reads `Gio.Application.get_application_version()`, falling back to `__version__`. One-line app change; impl card R1.

**Rev 3 amendment (VER-SYNC):** precedence is now (1) the bundle file `/app/share/gnostr/VERSION` — meson installs the repo-root VERSION when present; `scripts/deploy_gnostr.sh` generates it with `git describe --tags --always --dirty` (e.g. `v0.3.0-245-gabd16a1`, `-dirty` suffix when unclean) so lab installs show the exact built commit, and the release workflow writes the exact tag so a tagged release shows exactly `X.Y.Z`; (2) `Gio.Application.get_application_version()`; (3) `__version__`. Missing/empty/unreadable VERSION files fall through cleanly. Single source of truth = git describe at build time.

### §2.4 Cadence
- **Train:** release when a milestone on `main` completes, with a **monthly fallback** — if ≥4 weeks passed since the last release and ≥1 user-visible merged PR exists, cut a release.
- **rc first:** tag `vX.Y.Z-rc1`, install on the Librem 5 (`librem5-pm`), soak ≥1 day, then final tag. rc assets are published (prerelease-marked) so device testers get them.
- **Patch releases** any time for regressions; same pipeline, no rc required when the fix is mechanical.

### §2.5 Changelog
Generated, never hand-written. Release creation uses Gitea's `generate_release_notes: true` (1.26.2 supports it on `POST /repos/{owner}/{repo}/releases`), which builds notes from merged PR titles between tags. PR-title convention already in force (`feat(scope):`, `fix(scope):`, `docs(...):`) is the changelog vocabulary — no new convention. No CHANGELOG.md file in v1: the release page *is* the changelog (this is also what Zapstore/Obtainium-style tooling reads).

## §3 CI release job — v1 deltas to `release-flatpak.yaml`

1. **Version gate (hard fail):** first step. The gate compares the **base** of the tag (any `-rcN` suffix stripped) against `__version__`, so the §2.1 rc→final promotion — two tags, one commit — passes both legs:

   ```sh
   TAGV="${GITHUB_REF_NAME#v}"; BASE="${TAGV%-rc*}"; [ "$BASE" = "$(python3 -c 'import re;print(re.search(r"__version__ = \"(.*)\"", open("src/gnostr/__init__.py").read()).group(1))')" ] || exit 1
   ```

   Only the `-rcN` shape is stripped: other prerelease suffixes (`v0.5.0-beta1`) fail the gate, keeping §2.1's prerelease vocabulary closed. Closes §1 version drift permanently. *(Rev 2: rev-1's literal equality `[ "${GITHUB_REF_NAME#v}" = "$__version__" ]` was unsatisfiable across the rc lifecycle — see header amendment note.)*
2. **Notes + prerelease:** create-release call gains `"generate_release_notes": true` and `"prerelease": $([[ $GITHUB_REF_NAME == *-rc* ]] && echo true || echo false)`.
3. **Aggregate checksums:** after both arches upload, emit one `SHA256SUMS.txt` (both bundles) as a release asset; keep per-file `.sha256` for back-compat. Verification one-liner ships in the release body: `sha256sum -c SHA256SUMS.txt`.
4. **x-app-version injection:** sed the manifest copy before `flatpak-builder` (§2.3).
5. **No GitHub push from CI.** The workflow MUST NOT touch the `github` remote — mirror sync is human-gated (§7). CI's job ends at Gitea.
6. **Idempotent re-run** already handled (asset replace); keep.

## §4 Distribution targets, ranked

> **2026-12-21 re-rank (James):** **Orchard** (the permissionless Nostr/Flatpak store, github.com/Letdown2491/orchard) is now the **primary** distribution target — see `orchard-listing-v1.md` §9 for the superseding ranking and §4.6 below. §4.3/§4.4 (Zapstore/Obtainium) keep their parked-APK verdicts unchanged.

### §4.1 (a) Public forge releases — the only channel that exists today
Gitea releases are LAN-only (§1). Therefore **the GitHub mirror release is the public release surface**, and *a release is not shipped until the mirror carries the tag, the notes, and all assets*. The v0.3.0 asset gap (§1) is the bug this rule kills. Mirror sync stays human-approved (`ALLOW_GITHUB_PUSH`), but becomes a **defined release step** (R2), not an ad-hoc favor.

### §4.2 (a′) One-tap install — the mobile-Linux Obtainium analogue
Obtainium's `obtainium://add/<url>` pattern (deep link pre-fills Add App; one tap + confirm) is the UX bar. gnostr's equivalent, no Android required:
- Publish a **`.flatpakref`** file (points at the arm64 bundle URL, `IsRuntime=false`, app id, runtime refs). Tapping it on Librem 5 / Plasma Mobile opens Discover's install sheet via `x-scheme-handler` — one tap, no terminal.
- Publish a **`.flatpakrepo`** + ostree HTTP repo (flatpak-builder's `--repo` output, rsynced to a static host) so `flatpak remote-add` once → `flatpak update` forever. This is the continuous-update half of the Obtainium story.
- Static host for both: **Cloudflare R2** (decided James 2026-12-21) — public bucket behind a custom domain (e.g. repo.livingonlinux.tech), zero egress fees, no file-size limits. Requirements: serve `repo/*` verbatim (no auth/redirects), `Content-Type: text/plain` on `.flatpakref`/`.flatpakrepo`, ostree `repo/config` remote-name must match. Gitea raw-release URLs remain fine for per-release `.flatpakref` but not for a stable ostree repo path.

### §4.3 (b) Zapstore — **not applicable to a Flatpak-only app; parked with checklist**
Verified against zapstore.dev/help/publish (2026-12-21): Zapstore distributes **Android APKs** — the catalog relay requires one complete **arm64-v8a APK per release**, a strictly increasing `versionCode`, and an active **claim** (NIP-C1 proof signed by the APK signing keystore naming a Zapstore pubkey). A Flatpak cannot satisfy any of these. Honest statement: **gnostr cannot list on Zapstore without an Android port.** What gnostr adopts from Zapstore anyway is the *process* (§7). The parked checklist (R5) activates only if an APK port ships: `zsp` wizard → claim with James's best pubkey (web-of-trust gate — a fresh key fails admission), `zapstore.yaml` committed, CI publishes via a **delegate** nsec (`SIGN_WITH`), never James's primary; rate limits 3 new apps/day, 10 releases/hour/IP.

### §4.4 (c) Obtainium — same verdict
Obtainium is an Android APK installer/tracker (sources: GitHub, GitLab, Forgejo, Codeberg, F-Droid, direct APK links — **no Gitea source type**, verified against `lib/app_sources/`). No APK → no Obtainium. If an APK ever exists: publish it on the **GitHub** mirror release (Obtainium's first-class source) and ship a one-tap `obtainium://add/https://github.com/velocity303/gnostr` link on the LivingOnLinux site (R6, parked).

### §4.5 (d) Flathub — out of scope v1 (per card). Note only: manifest is already Flathub-shaped; v2 decision.

### §4.6 (a‴) Orchard — **primary** (added 2026-12-21; full spec in `orchard-listing-v1.md`)
Orchard distributes Flatpaks as OCI artifacts on the publisher's own registry, pinned by digest in Nostr-signed catalog events (kind 32267 listing / 30063 release / 3063 assets, rendezvous relay `wss://relay.orchard.rocks`). gnostr's existing tag-driven flatpak CI already builds the exact tree it consumes; the delta is one OCI push + one brand-key signing step per release. Publisher key is a **new, James-gated Nostr identity** (§7 key-gate applies unchanged). R7 (§8) is the cut line; R3 stays scheduled as the zero-dependency hedge.

## §5 Librem 5 install story

| Step | Today | After v1 |
|---|---|---|
| Find it | know the Gitea LAN URL, or find GitHub mirror | one link: `gnostr.flatpakref` (public URL, QR-able) |
| Download | browser → release page → pick `gnostr-X.Y.Z-arm64.flatpak` | tap link → Discover opens install sheet |
| Verify | none (or manual sha256 in terminal) | Discover shows app id + publisher; `SHA256SUMS.txt` one-liner documented (§3.3); v2: GPG/minisign (§6) |
| Install | `flatpak install --user gnostr-*.flatpak` (terminal) or open file in Discover | tap Install |
| Update | re-download new bundle manually | `flatpak update` from the added remote (§4.2), or re-tap flatpakref |

## §6 Signing story — honest gaps

### §6.1 Today
No signing of any kind. Bundles are sha256'd (integrity, not authenticity). Transport is HTTPS. Anyone who can write a Gitea release asset can ship a payload — the trust anchor is the forge login, nothing more.

### §6.2 What the stores demand
- **Zapstore:** APK signing certificate is mandatory (Android's update rule) + NIP-C1 claim binding cert ↔ pubkey; the *listing* is signed by the publishing pubkey (or CI delegate). N/A while Flatpak-only.
- **Obtainium:** demands nothing; Android verifies the APK cert at install. N/A likewise.
- **Flatpak upstream standard:** ostree/GPG commit signing (`flatpak build-bundle --gpg-sign`, `ostree pull --gpg-verify`), remote declares `gpg-verify=true` + key. This is the channel gnostr should adopt.

### §6.3 v1 minimum + v2 target
- **v1 (do now):** publish `SHA256SUMS.txt` (§3.3) + a `docs/release-verification.md` one-liner. Zero new key ceremony.
- **v2 (decided 2026-12-21, James):** **GPG** — chosen over minisign because GPG is the flatpak-native path (`--gpg-sign` is built into ostree/flatpak). One **release signing key** held by James (not CI), used to GPG-sign the ostree commits in the §4.2 repo; pubkey published on livingonlinux.tech and in-repo. **Fresh dedicated key, not a repurposed email key** (separate revocation blast radius): primary uid `LivingOnLinux Release Signing <releases@livingonlinux.tech>`, primary key offline, a signing subkey does release work, cross-signed by one existing email PGP key to bootstrap trust, published on keys.openpgp.org, fingerprint pinned in-repo + in verification docs. **Key generation and custody setup are James's tasks at home after vacation; agents never hold it** (§7).

## §7 Human key-gate — the Feather pattern, ported

Feather's loop (interview, 2026-10-21): the laptop builds and signs the APK, but **publication events are signed on the phone via Amber** — "I approve the signatures with my Nostr identity." Agents get scoped per-project tokens; the human keeps merges *and* releases.

gnostr mapping (normative for agent-driven releases):
1. Agents may: prepare the release PR (version bump + anything outstanding), open it, watch CI.
2. Agents may **not**: create/push the final `v*` tag without James's go-ahead, set `ALLOW_GITHUB_PUSH`, hold any signing key (§6.3), or create the final release's *public* mirror copy.
3. James's gate is two touches: **approve tag** (merge release PR + tag push — or a gated `workflow_dispatch`, open question) and **approve mirror sync** (`ALLOW_GITHUB_PUSH=1` per push, existing hook).
4. rc tags may be agent-pushed (prerelease, LAN-visible); final tags are human-pushed. This keeps the agent loop fast (rc → phone → iterate) while the *public* artifact stays human-gated — exactly Feather's shape.

## §8 Impl-card checklists (cut lines)

**R1 — Release job hardening** (parent: §3): version gate step; `generate_release_notes` + prerelease flag; `x-app-version` injection; `SHA256SUMS.txt` asset; app About-dialog version read (§2.3). *Accept:* tagging a commit whose `__version__` mismatches fails CI red; a green run's release shows generated notes + SHA256SUMS.
**R2 — Mirror sync with parity** (parent: §4.1): script `tools/mirror-release.sh <tag>`: pushes tag + creates/updates GitHub release with identical name/notes/prerelease flag + uploads all Gitea assets; runbook documents the `ALLOW_GITHUB_PUSH` approval step. *Accept:* GitHub v-next release carries the same asset set as Gitea (test V4).
**R3 — One-tap flatpakref + remote** (parent: §4.2): generate `gnostr.flatpakref` per release (CI artifact + asset); build ostree repo publish step; host both publicly; QR + link on LivingOnLinux site; verify on `librem5-pm` (Discover install from link, `flatpak update` after next release). *Accept:* phone installs via tap, no terminal.
**R4 — Verification docs** (parent: §6.3 v1): `docs/release-verification.md` (sha256sum -c flow); release body includes the one-liner. *Accept:* a fresh user can verify a bundle with one command.
**R5 — Zapstore (PARKED, APK-gated)** (parent: §4.3): activate only with an APK port: zsp wizard (James runs it, best pubkey); commit `zapstore.yaml`; CI delegate nsec as secret (`SIGN_WITH`), never primary; `versionCode` policy = monotonic from semver; claim renewal calendar (2-yr). *Accept:* `zsp check` green from CI.
**R6 — Obtainium (PARKED, APK-gated)** (parent: §4.4): APK asset on GitHub mirror release; `obtainium://add/https://github.com/velocity303/gnostr` link on site; optional listing in crowdsourced dir. *Accept:* one-tap add on an Android phone tracks releases.

**R7 — Orchard listing** (parent: §4.6 + `orchard-listing-v1.md`): full checklist in that spec §4/§6; acceptance = its V7.1–V7.6 green (listing on rendezvous relay with both platforms, digest-pinned, phone install+update proven, rc tags emit zero Orchard events).

Suggested order: R1 → R2 → R4 → R3 (R3 needs the host decision) → **R7** (needs registry + brand-key decisions, orchard-listing §4.2/§4.3). R5/R6 stay parked; do not schedule.

## §9 Test vectors

- **V1 (version gate):** commit with `__version__="0.4.0"`, tag `v0.4.0` → job green; tag `v0.4.1` on same commit → job red at step 1.
- **V1b (rc promotion, rev 2):** one commit with `__version__="0.5.0"`: tag `v0.5.0-rc1` → green **and** tag `v0.5.0` on the **same commit** → green (§2.1 promotion never re-cuts content). Negative legs: `v0.5.1-rc1` → red (wrong base); `v0.5.0-beta1` → red (only `-rcN` sanctioned); `v0.5.0` against `__version__="0.5.0-rc1"` → red (mirror never carries an rc suffix). All legs executed green against the amended §3.1 snippet on 2026-12-21 (bash, `GITHUB_REF_NAME` per leg).
- **V2 (aggregate sums):** `curl -s <release>/download/SHA256SUMS.txt | sha256sum -c -` (after download) exits 0 for both bundles.
- **V3 (flatpakref):** `flatpak remote-add --user --from test-ref gnostr.flatpakref && flatpak info tech.livingonlinux.gnostr` shows the release version on `librem5-pm`.
- **V4 (mirror parity):** for tag T: `set diff <(curl Gitea assets names) <(curl GitHub assets names)` empty; notes non-empty on both.
- **V5 (prerelease flag):** `v0.5.0-rc1` release JSON has `"prerelease": true`; `v0.5.0` has `false`.
- **V6 (Zapstore N/A assertion, doc test):** `zsp` wizard against the Gitea/GitHub repo reports no APK asset found — regression guard that the parked status is still true.

## §10 Open questions

1. ~~Signing tool + custody (GPG vs minisign; §6.3)~~ — **RESOLVED 2026-12-21**: fresh dedicated GPG release key (offline primary + signing subkey, cross-signed by an email key); James generates + sets up custody at home after vacation.
2. ~~Public static host for flatpakref/ostree (§4.2)~~ — **RESOLVED 2026-12-21**: Cloudflare R2 bucket + custom domain; James sets up after vacation.
3. Final-tag mechanics: human `git tag && git push` vs gated `workflow_dispatch` (§7.3).
4. Whether rc tags being agent-pushable (§7.4) is acceptable or too hot — default is yes (LAN-visible, prerelease-marked).
