# curator-key-ops-v1 — Curator key lifecycle & wordlist publishing (APPROVED: 2026-12-29, James)

Status: approved ops contract. Client side is DONE (keyword-filter-v1 §6 +
shield_sync); this spec covers ONLY the ops half: the curator signing key,
the upstream-sourced generator, and the publish/rotate procedure.

## 0. Source decision (why dsojevic is primary)

| | dsojevic/profanity-list | Surge AI obscenity list (Kaggle konradb mirror) |
| --- | --- | --- |
| License | MIT (verified LICENSE) | "Other" — unspecified; original repo `surge-ai/profanity` is **deleted** (404, 2026-12-29) |
| Fetch | raw.githubusercontent, commit-pinnable | Kaggle account auth required; no version pin |
| Content | 434 entries, tags (sexual/lgbtq/racial/religious/shock/general), severity 1–4 (mostly defaulted 3 — self-admitted) | 1598 rows, human-rated severity 1–3 (5 labelers), 10 categories, leet variants |
| CI re-fetch | trivial | impossible without secrets |

**Decision:** dsojevic is the primary upstream (MIT, reproducible, CI-safe).
The Surge list may be mined ONCE as a manual seed for extra variants AFTER
James clears its licensing; until then it is not an integration source.
Upstream content never lives in Python — it is build-time input; the shipped
wordlists stay plain sorted JSON data files under `data/wordlists/`.

## 1. Preset policy (James' mapping, 2026-12-29)

Generator maps upstream tags -> shipped presets:

- `slurs-v1`        <- tags `racial` + `lgbtq` + `religious` (sexual-orientation slurs live here per James), severity >= 2
- `sexual-content-v1` <- tag `sexual`, severity >= 2 (">1.5" on the integer scale)
- `shock-content-v1`  <- tags `shock` + `general`, severity >= 2 — **default DISABLED** (opt-in "shock content" preset)

Defaults (James, 2026-12-29 revision): slurs-v1 + sexual-content-v1 are
**auto-enabled at first run**; shock-content-v1 stays OFF — it catches
severity >= 2 words that are neither slurs nor sexual, i.e. not a
personalized attack on a group. **Welcome-wizard integration is CANCELLED**:
no filter step in onboarding; Settings -> Content filters is the only
toggle surface (follow-up code task: remove the filter step added by
PR #260 in `ui/onboarding.py`, apply the two defaults silently).
Every generated word still passes the existing gates: §3.4 length rule
(>=5 letters or multi-word), `scripts/fp_probe.py --strict-corpus`, dedupe,
WORD_CAP_B4=2000 budget check. Entries whose `allow_partial:false` or whose
`exceptions` cannot be honored by gnostr's substring matcher are DROPPED
with a report line (never silently kept). Pipe-separated `match` alternatives
expand to separate words; `*` elongation forms collapse to the canonical
spelling.

`data/wordlists/local-additions.json` — LoL-curated words merged AFTER the
generator output (survives upstream re-runs; same gates apply). This is where
"language evolved, add word X" goes between upstream syncs.

## 2. Generator: `scripts/build_wordlists.py`

1. Fetch pinned upstream: `en.json` at the commit recorded in
   `data/wordlists/upstream-pin.json` `{repo, commit, fetched, sha256}`.
2. Apply §1 mapping + gates; write the three `*-v1.json` files (sorted,
   lowercase, unique) + a stdout report (added/dropped-with-reason per preset,
   word_union count vs WORD_CAP_B4).
3. Re-hash `presets.json` `words_sha256` for changed files.
4. Human reviews `git diff` — the diff IS the curation review. Commit.

CI (`tests/test_keyword_presets.py`) keeps verifying shipped files only;
the generator is never run in CI (no network).

## 3. Curator key

- One dedicated keypair, NOT the LoL brand key (blast-radius rule from the
  multi-account/shield design). Signs ONLY kind 30029 under the fixed d tags
  in §1.
- Generation: offline machine, `python -c "from secp256k1 import PrivateKey; ..."`
  (or `nsec` CLI); store as NIP-49 encrypted nsec (gnostr's vendored
  `nip49.py`, strong passphrase) at `~/curator/curator.nip49` (mode 600) +
  one offline backup (paper or USB). Never in the repo, never in a cloud
  note, never on the phones.
- Brand endorsement: the LoL brand account posts one kind-1 note naming the
  curator npub ("gnostr community-filter sets are curated by npub1...").
  Recorded here once provisioned: curator npub = TBD, endorsement event id = TBD.

## 4. Publish procedure (`scripts/publish_curated_sets.py`)

Run from the repo after a generator commit:

1. Prompt passphrase (getpass), NIP-49-decrypt the curator nsec.
2. Build one kind-30029 per preset: d tag per §1, `word` tags = the shipped
   JSON, `title` from manifest, created_at = now.
3. Broadcast to `data/wordlists/publish-relays.txt` (>= 3 durable relays:
   the LoL relay on .176 + two community defaults). Verify by REQ-ing the
   coord back from each relay; print event ids.
4. newest-created_at-wins then propagates to every client that has the
   preset subscribed (client side already implemented —
   `fetch_subscribed_mute_sets`, opportunistic capture).

Nothing in this pipeline runs unattended with the key: it is always an
interactive, human-signed act (same consent posture as payments).

## 5. Rotation (compromise or key hygiene)

1. Generate a fresh key (§3), new endorsement note.
2. Republish all presets under the new coord (same d tags).
3. Ship a release bump: `presets.json` `curator_pubkey_hex` -> new key.
   Old-key events age out for updated clients; stale clients keep working
   against the old coord (harmless — content identical until rotation).
4. Record the retirement date + old npub here.

## 6. Periodic maintenance (see LoL notebook "Gnostr Wordlist Maintenance")

Cadence: once per release + a quarterly review even with no release
(language drift). Steps live in the notebook; this spec is the contract,
the notebook is the how-to.

## 7. No offensive words in the git tree (James, 2026-12-29)

Goal: the gnostr repo — and its public GitHub mirror — contains ZERO
offensive words; word content lives only in the upstream data source and
in build artifacts. (Words already in git history stay there; the goal is
a clean tree going forward.)

- DELETE `data/wordlists/sexual-content-v1.json` and `data/wordlists/slurs-v1.json`
  from the tree. `presets.json` keeps metadata only (title, desc, curator
  key, d, words_file) — no `words_sha256` and no word files in-repo.
- `scripts/build_wordlists.py --upstream <en.json> [--local-additions <file>]
  --out <dir>`: applies §1 mapping + gates, writes the word JSONs AND a
  build-time manifest carrying `words_sha256` into `<dir>`. Fails the build
  on any gate violation (length rule, fp_probe, WORD_CAP_B4).
- Flatpak: upstream `en.json` declared as a build source (sha256-pinned via
  `upstream-pin.json`); a build step runs the generator; output installs to
  `/app/share/gnostr/wordlists` (wordlist_dir() already resolves there).
- Dev builds: `make wordlists` generates locally into `data/wordlists/`
  (gitignored). Fresh clones without generated lists show no presets
  (loader already skips missing files fail-closed).
- First run: auto-enable slurs-v1 + sexual-content-v1 when present;
  shock-content-v1 OFF. Wizard filter step (PR #260) removed.
- Tests: synthetic fixtures only (fake words like `fakebadword`); no real
  words in tests/ or fixtures.
- `fp-allowlist.json` lives OUTSIDE the repo too (its keys are real words);
  `make fp-corpus`-style curator fetch, same class as `local-additions.json`.
- `local-additions.json` lives OUTSIDE this repo (LoL curation source);
  the generator takes a path so builds can supply it from wherever it is
  kept.


