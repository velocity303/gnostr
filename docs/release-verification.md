# Verifying a gnostr release

Every gnostr release publishes a `SHA256SUMS.txt` asset next to the flatpak
bundles (spec: [docs/specs/release-pipeline-v1.md](specs/release-pipeline-v1.md)
§3.3). It lists the sha256 of every bundle in that release, as bare filenames —
run the check from the folder that holds the downloaded bundles.

## One command

Download the bundle(s) **and** `SHA256SUMS.txt` from the release page into the
same folder, then:

```bash
sha256sum -c SHA256SUMS.txt
```

Expected output (both bundles present):

```
gnostr-0.4.0-amd64.flatpak: OK
gnostr-0.4.0-arm64.flatpak: OK
```

Exit code 0 means the bytes match what the release page published.

## Downloaded only one bundle? (typical on a phone)

`SHA256SUMS.txt` lists *all* bundles of the release, so a plain `-c` run
reports the ones you don't have as `FAILED open or read`. To verify just the
bundle you downloaded, in one command (no separate sums download):

```bash
curl -sSL https://github.com/velocity303/gnostr/releases/download/v0.4.0/SHA256SUMS.txt \
  | grep ' gnostr-0.4.0-arm64.flatpak$' | sha256sum -c -
```

Expected: `gnostr-0.4.0-arm64.flatpak: OK`, exit code 0. A tampered or
corrupted bundle prints `FAILED` and exits non-zero.

Notes:

- Replace `v0.4.0` / `0.4.0` with the release tag / version, and `arm64` with
  `amd64` if that's the bundle you downloaded.
- On the LAN (Gitea instead of the GitHub mirror):
  `http://192.168.5.134:3000/VelocityNet/gnostr/releases/download/<tag>/SHA256SUMS.txt`
- macOS: use `shasum -a 256` in place of `sha256sum`.
- Per-bundle `.sha256` assets are also published for back-compat; the
  aggregate `SHA256SUMS.txt` is the one to use.

## What this proves — and what it doesn't

**Proves integrity:** the file you hold is byte-identical to what the release
page published (catches corruption and casual tampering in transit/storage).

**Does not prove authenticity:** v1 has no release signing (spec §6). An
attacker who can rewrite both the bundle *and* `SHA256SUMS.txt` on the same
host is undetectable by this check — the trust anchor is the forge account.
Release signing (GPG or minisign over the distribution repo) is the v2 step
(spec §6.3); this doc will gain a signature line when it lands.

## Release body template

Every release body MUST carry this block (the release job auto-generates
notes; append the block below them, substituting `<tag>` = `v0.4.0` and
`<ver>` = `0.4.0`):

```markdown
## Verify the download

Put the bundle(s) and `SHA256SUMS.txt` from this release in one folder and run:

    sha256sum -c SHA256SUMS.txt

Or verify just the arm64 bundle in one command:

    curl -sSL https://github.com/velocity303/gnostr/releases/download/<tag>/SHA256SUMS.txt | grep ' gnostr-<ver>-arm64.flatpak$' | sha256sum -c -
```
