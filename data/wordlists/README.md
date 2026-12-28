# Curated preset wordlists (keyword-filter-v1 §6.1)

Shipped content-filter presets. Each preset is a plain sorted JSON array of
lowercase unique words; the manifest `presets.json` pins integrity and the
wizard copy. Nothing here is ever sent anywhere by the app — publishing the
matching NIP-51 sets is step 3 of the migration plan.

## Files

| File | Role |
| --- | --- |
| `presets.json` | Manifest: `{slug, title, plain_language_desc, curator_pubkey_hex, d, words_file, words_sha256}` (spec §6.1). `words_sha256` is sha256 over the raw bytes of `words_file`. |
| `sexual-content-v1.json` | Explicit sexual terms (EN + Arabic). |
| `slurs-v1.json` | Ethnic / homophobic / trans slurs (EN + Arabic). |
| `fp-allowlist.json` | Curator review record for accidental-substring overlaps (see below). Curator/CI data — NOT installed at runtime. |

## Curation policy (spec §3.4, §10)

Substring matching is locked (§3.1), so every word must pass two gates before
publication:

1. **Length**: >=5 letters, or a space anchor (multi-word phrase).
2. **FP probe**: `python3 scripts/fp_probe.py --strict-corpus` against a
   >=100k-word corpus (bundled frequency lists + system dict). A word with
   >=3 accidental substring hits fails. Inflections (English suffixes, Arabic
   ال/و/ب/… prefix chains) and preset-to-preset overlaps are not accidental.

`fp-allowlist.json` is the review record for the remaining reviewed overlaps
(e.g. `niggard` = archaic "miser" inside `nigga`; `snigger` inside `nigger`).
Every entry carries a `reason`. Keep it small; each entry is a known, accepted
false-positive family.

CI (`tests/test_keyword_presets.py`) re-runs the probe over the shipped
presets against the deterministic bundled corpus only, and verifies V7
(`words_sha256`), sorted/lowercase/unique, and the §3.4 length rule.

## Editing a wordlist

1. Edit the `.json` (keep it sorted, lowercase, unique).
2. Run `python3 scripts/fp_probe.py` (add `--strict-corpus` on a machine with
   `/usr/share/dict` for the publication gate).
3. Re-hash the manifest: `sha256sum data/wordlists/<slug>.json` → paste into
   `words_sha256`. CI fails on drift.

## TODO(curator-key)

`curator_pubkey_hex` is the all-zeros placeholder `0000…0000` until the ops
card provisions the curator signing key. When it lands: set the real 64-hex
pubkey in `presets.json` for both presets. Step 3 (wizard + set publishing)
signs the kind-30029 sets with that key's counterpart — until then the
presets are display-only data.
