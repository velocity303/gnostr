# Orchard Listing v1 (`orchard-listing-v1`)

- **Status:** v1 — spec candidate. No code on this card; §6 is the cut line (R7). Companion to `release-pipeline-v1.md` (supersedes its §4 ranking for distribution; cross-linked there at §4.6).
- **Author:** researcher (miku), 2026-12-21. Source: ORCHARD kanban card (James 2026-12-21: Orchard is the distribution focus).
- **Claim under test:** Orchard (github.com/Letdown2491/orchard, v0.6.0) is a viable primary distribution target for `tech.livingonlinux.gnostr` today: gnostr's existing tag-driven flatpak CI already produces the exact tree Orchard consumes, so the delta is one OCI push + one Nostr signing step — but the trust story (publisher key, app-id proof, registry reachability) must be decided by James before R7 cuts, and Orchard's single-maintainer v0.6.x maturity must be hedged by keeping R3 (flatpakref) alive.

```json
{
  "spec_id": "gnostr-orchard-listing-v1",
  "domain": "release-infra/nostr",
  "claim": "gnostr publishes to Orchard by adding two CI steps to release-flatpak.yaml (assemble app tree from the existing flatpak-builder output; orchard-publish --upload-only per arch + one combined signing job), signing catalog events with a James-gated brand Nostr key, pushing OCI artifacts to a public registry; discovery is kind-32267/30063/3063 events on the rendezvous relay wss://relay.orchard.rocks.",
  "citations": [
    "orchard@v0.6.0 PUBLISHING.md (manifest schema, event flow, flags, key rotation, 0.5.5/0.5.6/0.6.0 upgrade notes)",
    "orchard@v0.6.0 DESIGN.md (rendezvous relay, runtime pre-flight, app-id ownership issue #10 ships 0.8.0, NIP-46 publisher planned #44 0.8.0, milestone table M0–M8)",
    "NIP-82 (kind 3063 software assets; Orchard's proposed T=flatpak-oci target field)",
    "release-pipeline-v1.md §2 (tag-is-version-truth), §6 (release signing), §7 (human key-gate)"
  ],
  "code_contract": {
    "api_or_abi": "§5 CI deltas to .gitea/workflows/release-flatpak.yaml + new app.publish.toml; §6 R7 impl card; no app code",
    "test_vectors": ["§7 V7.1–V7.5"],
    "standardness_vs_consensus": "OCI image layout and flatpak OCI refs are upstream standards; the event set (32267 listing / 30063 release / 3063 assets with T=flatpak-oci) is Orchard's own proposal on top of NIP-82 — consensus outside Orchard clients is not established. The rendezvous relay is single-operator infrastructure."
  },
  "open_questions": [
    "§4.2: public OCI registry choice (ghcr.io via GitHub mirror account vs StartOS .176 — LAN+.onion only, not publicly pullable)",
    "§4.4: brand-key vs agent-key custody for ORCHARD_NSEC (brand key is James-gated per release-pipeline §7; NIP-46 signing for the publisher only lands in Orchard 0.8.0, so until then the CI secret is a raw nsec)",
    "§4.5: exact /.well-known/ app-id proof path — spec says 'a /.well-known/ path', file name/format ships with Orchard 0.8.0; re-verify before R7 executes",
    "§3.4: flatpak branch naming — gnostr bundles deploy on branch `master`; Orchard's channel/branch coupling needs one agreed value (spec proposes channel=stable/branch=stable)"
  ]
}
```

---

## §1 What Orchard is (verified against the repo, 2026-12-21)

Permissionless Flatpak app store on the Nostr trust model. Latest release **v0.6.0** (2026-12-14; the card's "v0.5.5" hardening items shipped and were extended by 0.5.6/0.6.0 — see §3.6). Publisher-side facts that bind our pipeline:

- **Orchard never hosts bytes.** The publisher pushes a deterministic OCI artifact (flatpak app tree as an OCI image) to *their own* registry; Nostr events pin it by digest; the client verifies the served manifest against the pinned digest before install. "What you sign is what installs."
- **Publisher CLI:** `orchard-publish`, built from the repo (`./scripts/build.sh build --release`, needs podman, pinned Fedora 43 build container — glibc floor: the runtime's glibc only goes backwards). Not on crates.io.
- **Discovery:** clients read signed events from a relay set; the catalog is small signed metadata (a few KB/app). Relays are mailboxes, not trust roots — events are signed, so relay choice affects availability only.
- **Install path:** flatpak's image (`oci:`) install path does not resolve runtimes from remotes, so the client reads `runtime=` from the artifact and pre-flights the deploy (user scope when a remote serves it, else system scope under polkit). User-scope installs only for Orchard apps.

## §2 The event contract (what a listing actually is)

| Event | Kind | `d` tag | Carries |
|---|---|---|---|
| Listing | **32267** (parameterized replaceable) | `<app-id>` | name, summary, description, categories, media URLs, platform coverage, license, links |
| Release | **30063** (parameterized replaceable) | `<app-id>@<version>` | version, channel/branch, notes; `a` tag → listing, `e` tags → every asset |
| Asset | **3063** (NIP-82) | — | per manifest/config/layer: `url`, `x` (hash), `size`, `m` (MIME), `f` (platform), `T=flatpak-oci` |
| Profile | 0 | — | when `author-name`/`nip05` set |
| Rotation | 30066 | app id | key migration/revocation (`migrate` tool) |
| Review | 30065 | app id | one per identity per app |

Normative details (all enforced by `orchard-publish`):

- **Relay set:** `[publish].relays` MUST include `wss://relay.orchard.rocks` (the project-run rendezvous relay, listed first); third-party relays (e.g. `wss://relay.primal.net`, `wss://nos.lol`) are redundancy and may drop Orchard events at any time. A manifest without the required relay is refused before anything builds.
- **Multi-arch:** one release per version (`d=<app-id>@<version>`) referencing per-arch assets; arch legs MUST NOT sign separate releases at the same address (they'd replace each other). CI shape: per-arch `--upload-only --arch <a>` jobs (no key loaded), then one combined signing job passing every `--asset`.
- **Digest pinning:** registry tags are `<tag>-<platform>` mutable, but signed URLs use immutable `@sha256:` manifest digests; publication fetches the manifest back by digest and refuses to sign unless the registry serves exactly the built bytes.
- **Categories are matched verbatim** by the client: only Games, Utilities, Audio & Video, Development, Network, Office, Graphics, Science, Education, System render as chips. **There is no "Social" chip** — gnostr lists under `Network` (closest fit; an unrecognized category still lists but only under All).
- **Media:** icon and screenshots are plain public `https://` URLs the publisher hosts (PNG, not SVG; icon 512² safe). Orchard proxies no bytes.
- **`repository` link:** a github.com URL enables `--prove` (writes `orchard.txt` naming the publisher npub to the repo default branch via GitHub API). **Gitea URLs cannot be proven** — the client shows the listing as unverified, never guesses. See §4.5 for our proof path.

## §3 aarch64 + runtime handling (the v0.5.5 hardening, current as of 0.6.0)

1. **Runtime arch rewrite:** the committed tree's `metadata` may name any arch in `runtime=`/`sdk=`; `orchard-publish --arch linux-aarch64` rewrites the arch in both refs (label and packed `metadata`) so one committed tree builds every platform. gnostr's runtime is `org.gnome.Platform//51` → each arch's artifact carries `org.gnome.Platform/<arch>/51`.
2. **Runtime pre-flight:** the client installs the runtime first from a remote that serves it (Flathub serves 51; users need Flathub enabled — same requirement as today's bundles). A runtime no enabled remote serves fails the install up front, before layer download.
3. **Symlinks (0.5.5):** trees with symlinks must be (re)published with ≥0.5.5 — earlier publishers shipped dangling links. gnostr's tree must be checked: `find tree -type l` non-empty ⇒ must use ≥0.5.5 (we start on 0.6.0, fine).
4. **Coverage claim:** `[release].platforms` must name every arch any CI leg builds and publication requires an asset for each. gnostr declares `["linux-x86_64", "linux-aarch64"]` — both legs already exist in `release-flatpak.yaml` (qemu cross-build verified on the runner).
5. **Channel/branch coupling:** `channel` is what the client shows, `branch` is what flatpak deploys; they must agree or publication fails. `stable`/`main`/absent all mean the stable branch. gnostr's classic bundles deploy on branch `master` — the Orchard artifact should standardize on **channel=stable, branch=stable** (open question §3.4 if James wants `master` continuity instead).
6. **0.5.5+ publisher hardening we inherit:** reusable workflow requires an explicit `orchard-ref` pin (never `main` — it built whatever the default branch held with your signing key); `key-file` resolves relative to the manifest; `--prove` + `--skip-relays` is now an error; ghcr packages start private and signing refuses until the package is public.

## §4 Publishing `tech.livingonlinux.gnostr` — concrete checklist

### §4.1 What CI must additionally build/push
`release-flatpak.yaml` already runs `flatpak-builder` + `build-export` per arch — Orchard consumes exactly that output. Deltas (full contract in §5):

1. Assemble the app tree from the build dir: `files/`, `export/`, `metadata` (skip `var/`).
2. Per arch: `orchard-publish app.publish.toml --upload-only --arch linux-<arch> --registry <registry> --out dist` (no key loaded in arch legs).
3. One signing job: `orchard-publish app.publish.toml --asset dist/*-linux-x86_64.asset.json --asset dist/*-linux-aarch64.asset.json` with `ORCHARD_NSEC` + `ORCHARD_PUBLISH_VERSION=${GITHUB_REF_NAME#v}` (reuses the §2.2 tag-is-truth rule from release-pipeline-v1).
4. Keep the existing `.flatpak` bundle assets + `SHA256SUMS.txt` (R3 stays — hedge, §8).

### §4.2 Registry (open question — James's call)
Requirements: public HTTPS pull by strangers (clients and the hosted remote `apps.orchard.rocks` proxy fetch from it), OCI push API, immutable digests.

| Candidate | Verdict |
|---|---|
| **ghcr.io/velocity303/gnostr** | Recommended. Works with a PAT even though the canonical forge is Gitea (push user = GitHub actor, password = PAT). Trap: new packages are **private by default** — first `--upload-only` succeeds with a warning, signing refuses until the package is flipped public. |
| **StartOS .176** | Fails the reachability test: LAN + `.onion` only. A registry that public clients cannot pull makes every install dead. Could serve as a *mirror* later (digest-addressed, cheap to mirror), never as the primary. |
| **Blossom (no registry)** | Spec'd alternative: upload manifest/config/layer blobs to any public HTTPS blob host, fill `url` fields, publish with `--asset` and no `--registry`. Keep as fallback if ghcr is rejected. |

### §4.3 Signing keys — three distinct keys, do not conflate
| Key | Purpose | Custody |
|---|---|---|
| **Brand Nostr key** (`ORCHARD_NSEC`) | signs listing/release/asset events — the publisher identity clients pin | **James-gated** (brand `livingonlinux.tech` identity). Generate once offline; never in chat/agent sessions; CI secret only. |
| Release signing key (§6 release-pipeline; **GPG decided 2026-12-21**, fresh dedicated key) | signs ostree commits / bundle files for the flatpakref channel | James (unchanged; R3 world; key generated at home after vacation) |
| Agent key | CI convenience identity | **must not** sign Orchard events — an agent-published listing means agents hold the brand's publisher key, which §7 of release-pipeline forbids |

Until Orchard 0.8.0 (#44), `orchard-publish` cannot use NIP-46/Amber — the CI secret is a raw nsec. That makes the §7 key-gate rule concrete: **tag push stays human** (release-pipeline §7 already mandates it), so the final tag *is* the James gate for Orchard publication; rc tags are agent-pushable and MUST NOT carry Orchard events (test V7.5). Rotation path: kind-30066 migration via the `migrate` tool; keep the old key archived (it's the only reclaim path).

### §4.4 Catalog event authorship
One identity authors listing + releases: the brand key (§4.3). `author-name = "LivingOnLinux"`, `nip05 = "james@livingonlinux.tech"` (requires `/.well-known/nostr.json` on the exact domain, no redirects — NIP-05 verification forbids them). Profile (kind 0) published once.

### §4.5 App-id ownership & proof (the honest gap)
`tech.livingonlinux.gnostr` is a reverse-DNS id on a domain we control → ownership proof (Orchard **0.8.0**, issue #10) is an **app-id file under `/.well-known/` on livingonlinux.tech** listing the id and its allowed publisher keys. The exact path/filename ships with 0.8.0 — re-verify then (open question). Until 0.8.0: **first-received wins**, so the first honest publish of the id by the brand key is the claim; publish early to plant it. `--prove` (repo `orchard.txt`) is GitHub-only and our canonical repo is Gitea — skip `--prove`; the listing shows unverified until the domain proof lands, which is honest, not broken. The GitHub mirror may still carry `orchard.txt` for belt-and-braces once 0.8.0 defines precedence.

### §4.6 Manifest content (committed as `app.publish.toml`)
```toml
[app]
id = "tech.livingonlinux.gnostr"
name = "gnostr"
summary = "A Nostr client for mobile Linux"
description-file = "docs/orchard-description.md"
icon = "https://livingonlinux.tech/gnostr/icon-512.png"   # PNG, public, ≤16 MiB
screenshots = ["https://livingonlinux.tech/gnostr/shot-1.png"]
categories = ["Network"]                                   # client chip spelling; no "Social" chip exists
license = "MIT"                                            # match SPDX in repo
repository = "https://github.com/velocity303/gnostr"       # public mirror; Gitea URL allowed but unprovable
homepage = "https://livingonlinux.tech"

[release]
channel = "stable"
arch = "linux-x86_64"                # per-leg override via --arch
platforms = ["linux-x86_64", "linux-aarch64"]
notes = "See the Gitea release page for full notes."        # ORCHARD_PUBLISH_VERSION sets version from tag

[artifact]
tree = "tree"

[publish]
relays = ["wss://relay.orchard.rocks", "wss://relay.primal.net", "wss://nos.lol"]
tag = "latest"
author-name = "LivingOnLinux"
nip05 = "james@livingonlinux.tech"
```
Media host (icon/screenshots URLs) = **Cloudflare R2** (release-pipeline §4.2 decided 2026-12-21; custom domain, zero egress).

## §5 CI contract (normative for R7)

Workflow: extend `release-flatpak.yaml` with one job per arch (`orchard-prepare-<arch>`) + one `orchard-publish` job gated on both, running only on final `v*` tags (not `-rc*`).

```
orchard-prepare-<arch>:
  needs: build-<arch>            # existing flatpak-builder leg; export build_dir as artifact
  steps:
    - assemble tree/ from build_dir {files,export,metadata}; assert `find tree -type l` handled (0.6.0 ok)
    - podman run --rm -v "$PWD:/work:Z" -w /work \
        -e ORCHARD_REGISTRY_USER -e ORCHARD_REGISTRY_PASSWORD \
        -e ORCHARD_PUBLISH_VERSION="${GITHUB_REF_NAME#v}" \
        <orchard-build-image>@v0.6.0 \
        target/release/orchard-publish app.publish.toml \
        --upload-only --arch linux-<arch> --out dist --registry <registry>
    - upload dist/*.asset.json

orchard-publish:
  needs: [orchard-prepare-x86_64, orchard-prepare-aarch64]
  if: github.ref_name does not contain '-rc'
  steps:
    - podman run --rm -v "$PWD:/work:Z" -w /work \
        -e ORCHARD_NSEC -e ORCHARD_PUBLISH_VERSION="${GITHUB_REF_NAME#v}" \
        registry.fedoraproject.org/fedora:43 \
        orchard-publish app.publish.toml \
        --asset dist/tech.livingonlinux.gnostr-linux-x86_64.asset.json \
        --asset dist/tech.livingonlinux.gnostr-linux-aarch64.asset.json
```

Secrets: `ORCHARD_REGISTRY_USER`/`ORCHARD_REGISTRY_PASSWORD` (ghcr PAT), `ORCHARD_NSEC` (brand key, James provisions). Pin the orchard build to tag `v0.6.0`; bump deliberately (0.5.5 lesson: never build the publisher from a moving branch while holding a signing key). Dry-run mode for PRs: `--prepare` (no key, no uploads) as a CI lint on manifest changes.

## §6 R7 cut line (added to release-pipeline §8)

**R7 — Orchard listing** (parent: this spec + release-pipeline §4.6): commit `app.publish.toml` + description + icon/screenshots on livingonlinux.tech; provision brand key + `/.well-known/nostr.json`; choose registry (§4.2) and provision CI secrets; extend `release-flatpak.yaml` per §5; first publish from a real tag; verify from the outside like a client. *Accept:* V7.1–V7.5 green; listing visible in an Orchard client on the rendezvous relay with both platforms; install + update flow proven on `librem5-pm`.

## §7 Test vectors

- **V7.1 (deterministic build):** two `--prepare` runs on the same tree produce byte-identical `tech.livingonlinux.gnostr-linux-x86_64.manifest.json` (same digest).
- **V7.2 (digest pin):** after publish, every asset `url` in the kind-30063 release contains `@sha256:<digest>` and `curl`-ing the registry manifest by that digest returns bytes whose sha256 equals the pinned hash.
- **V7.3 (relay presence):** `nak`/Nostr query on `wss://relay.orchard.rocks` for `kinds:[32267], "#d":["tech.livingonlinux.gnostr"]` returns a listing signed by the brand pubkey; the kind-30063 `d` tag equals `tech.livingonlinux.gnostr@<tag-version>`.
- **V7.4 (aarch64 runtime rewrite):** the aarch64 asset's packed `metadata` names `org.gnome.Platform/aarch64/51` while the committed tree names x86_64 (or vice versa) — proves §3.1 on our tree.
- **V7.5 (rc suppression):** pushing `vX.Y.Z-rc1` produces Gitea release assets but **zero** Orchard events on any relay (signing job skipped).
- **V7.6 (phone install):** on `librem5-pm`, install `tech.livingonlinux.gnostr` from an Orchard client (or `flatpak` via the hosted remote `oci+https://apps.orchard.rocks`), then update to the next tag without reinstall.

## §8 Maturity verdict — say it plainly

Orchard is **v0.6.0, ~10 weeks old (M0 spike 2026-10-10), single-maintainer**, with self-proposed protocol extensions (`T=flatpak-oci` on NIP-82) that no other client has adopted, and single-operator public infrastructure (`relay.orchard.rocks`, `apps.orchard.rocks`). GPUI is pinned to an exact version because its Linux backend churns. Milestones M0–M7 shipped and the self-update loop is proven live — this is real, working software, not vapor — but it is one person's software with our trust anchor on it.

**What breaks if Orchard stalls:**
- *Rendezvous relay dies:* new-listing discovery degrades to whatever third-party relays retained our events. Mitigation: publish to 3 relays (§4.6); our events live outside Orchard infra.
- *Hosted remote (`apps.orchard.rocks`) dies:* plain-`flatpak` users lose the update path through it; Orchard-GUI clients still install from our registry by digest (they don't need the indexer).
- *Client dies / maintainer walks:* installed apps keep updating only as long as *some* client reads the events; our artifacts stay pullable because **we** run the registry and **we** hold the brand key. The listing is metadata; the bytes and the identity are ours.
- *Protocol drift pre-1.0:* 0.5.5/0.6.0 already changed publisher behavior twice (workflow pin, manifest validation, release addressing). Mitigation: pin the publisher to a tag, re-read "Upgrading to X.Y.Z" before each publisher bump.

**Hedge (normative):** R3 (flatpakref + ostree repo) stays scheduled and is NOT superseded by R7 — it is the zero-dependency channel. If Orchard stalls, gnostr degrades to R3 + GitHub mirror with no user-visible loss beyond store discovery.

## §9 Distribution re-rank (supersedes release-pipeline §4 ranking)

| Rank | Channel | Status |
|---|---|---|
| 1 | **Orchard listing** (this spec, R7) | primary — permissionless, Nostr-native, mobile-Linux native, update flow built in |
| 2 | **GitHub mirror + flatpakref/ostree** (R2/R3) | secondary — zero-dependency hedge + one-tap install |
| 3 | Zapstore | parked — APK-only (NIP-C1, arm64-v8a), unchanged verdict |
| 4 | Obtainium | parked — APK-only, unchanged verdict |
