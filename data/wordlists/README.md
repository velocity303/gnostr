# Curated preset wordlists (keyword-filter-v1 §6.1 + curator-key-ops-v1)

Content-filter presets. **The word files are NOT in this repo** (§7): they
are generated at build time from the pinned upstream, so no offensive words
ever live in the git tree. What is committed here is metadata only.

## Files

| File | Role |
| --- | --- |
| `presets.json` | Metadata-only manifest: `{slug, title, plain_language_desc, curator_pubkey_hex, d, words_file}` (spec §6.1). No `words_sha256` — the generated build manifest (flatpak module / `make wordlists`) adds hashes of the generated files. |
| `upstream-pin.json` | `{repo, commit, file, sha256, fetched}` — the exact upstream `en.json` the build fetches (dsojevic/profanity-list, MIT). |
| `fp-allowlist.json` | Curator review record for accidental-substring overlaps. Curator data — NOT committed (§7: keys are real words), fetched alongside `make fp-corpus`. |
| `*-v1.json` | GENERATED (gitignored). Sorted JSON arrays of lowercase unique words, produced by `scripts/build_wordlists.py`. |

## Generation (spec §1/§2)

`python3 scripts/build_wordlists.py --upstream <en.json> [--local-additions
<file>] --out <dir>` maps the upstream entries (severity >= 2) to presets:

- `slurs-v1` <- tags `racial | lgbtq | religious`
- `sexual-content-v1` <- tag `sexual`
- `shock-content-v1` <- tags `shock | general` (OFF by default)

Pipe-separated `match` alternatives expand into separate words; `*`
elongation patterns collapse to the canonical `id`. Entries with
`allow_partial: false` or non-empty `exceptions` are dropped with a printed
reason (never silently). Every word passes the §3.4 length rule (>= 5 letters
unless a multi-word phrase); per-preset and overall unions must stay within
`WORD_CAP_B4 = 2000` or the build fails. `local-additions.json` (LoL curation)
lives OUTSIDE this repo and is merged after the generator output, same gates.

Dev builds: `make wordlists` (fetches the pinned upstream if needed; the
generator verifies its sha256 against `upstream-pin.json` and generates into
this directory). Flatpak builds: the `gnostr-wordlists` module in
`tech.livingonlinux.gnostr.json` fetches the pinned upstream as a sha256-pinned
source and installs the generated files to `/app/share/gnostr/wordlists`.
CI never runs the generator (no network) and never sees real words.

## Curation policy (spec §3.4, §10)

Substring matching is locked (§3.1), so every word must pass two gates before
publication:

1. **Length**: >=5 letters, or a space anchor (multi-word phrase). The
   generator enforces this at build time.
2. **FP probe**: `python3 scripts/fp_probe.py --strict-corpus` against a
   >=100k-word corpus (bundled frequency lists + system dict). A word with
   >=3 accidental substring hits fails. Inflections (English suffixes, Arabic
   ال/و/ب/… prefix chains) and preset-to-preset overlaps are not accidental.
   This is the curator publication gate (run on a machine with a system
   dictionary), not a flatpak-build gate.

`fp-allowlist.json` is the review record for the remaining reviewed overlaps
(e.g. archaic words that contain a slur as a substring). Every entry carries a
`reason`. Keep it small; each entry is a known, accepted false-positive family.

## Re-pinning the upstream

1. Fetch the new `en.json` from `dsojevic/profanity-list` at a chosen commit.
2. Update `upstream-pin.json` (`commit`, `sha256`, `fetched`) and the
   `gnostr-wordlists` module source url/sha256 in the flatpak manifest.
3. `make wordlists` and review the generator report (counts, drops, union vs
   cap). The generated files are gitignored — the diff that matters is the
   pin + manifest diff.

## TODO(curator-key)

`curator_pubkey_hex` is the all-zeros placeholder `0000…0000` until the ops
card provisions the curator signing key (spec §3). When it lands: set the real
64-hex pubkey in `presets.json` for all presets. Publishing the matching
kind-30029 sets with that key's counterpart is the migration plan's step 3 —
until then the presets are display-only data.
