# Release mirror runbook (`tools/mirror-release.sh`)

Spec: `docs/specs/release-pipeline-v1.md` §4.1 + §8 R2, verified by §9 V4.

## Why this exists

Gitea is LAN-only, so the **GitHub mirror release is the public release
surface** — a release is not shipped until the mirror carries the tag, the
notes, and all assets. The old ad-hoc mirror sync copied tags only, which is
how GitHub `v0.3.0` ended up with zero assets while Gitea had four.
`tools/mirror-release.sh` makes the sync a defined, parity-checked step.

## The human gate (spec §7) — read this first

Pushing to GitHub requires `ALLOW_GITHUB_PUSH=1`. This is **James's approval
per sync** — the same flag the global `~/.git-hooks/pre-push` hook demands.
Agents must never set it. The script refuses (exit 2) before touching anything
when the flag is missing, so the gate holds even without the git hook installed.

The approval is two touches for James: (1) approve the release/tag itself,
(2) approve this mirror push. Only after (2) may the run below happen.

## Prerequisites

- Run from a clone of the repo that has the tag locally (`git fetch --tags`).
- `GITHUB_TOKEN` — GitHub API token with release write scope on the mirror.
- `GITEA_TOKEN` — optional; only needed if the Gitea API requires auth.
- `curl` and `python3` on PATH (both present in CI and on aihub).

Defaults: `GITEA_URL=http://192.168.5.134:3000`, `GITEA_REPO=VelocityNet/gnostr`,
`GITHUB_REPO=velocity303/gnostr`, `GITHUB_GIT_URL=git@github.com:velocity303/gnostr.git`.
All overridable via env (see the header of `tools/mirror-release.sh`), which is
also how the test suite runs it against stub servers and a throwaway bare repo.

## Procedure

1. **Preview (no writes, no gate needed):**

   ```bash
   DRY_RUN=1 tools/mirror-release.sh v0.4.0
   ```

   Prints the Gitea release summary (name, prerelease flag, asset list) and
   exactly what would be pushed/created/uploaded.

2. **Human approval:** show the dry-run output to James. He approves the
   mirror push (spec §7.3). Only he (or an operator explicitly acting for him)
   sets `ALLOW_GITHUB_PUSH=1`.

3. **Real run:**

   ```bash
   ALLOW_GITHUB_PUSH=1 GITHUB_TOKEN=*** tools/mirror-release.sh v0.4.0
   ```

   The script: pushes the tag → creates or updates the GitHub release with the
   **identical name, notes, and prerelease flag** → downloads every Gitea
   release asset and uploads it to GitHub (replace-by-name; GitHub-only extras
   are removed) → re-reads both sides and prints `PARITY OK` or fails.

4. **Independent verification (§9 V4):**

   ```bash
   diff <(curl -s "$GITEA_URL/api/v1/repos/VelocityNet/gnostr/releases/tags/v0.4.0" \
          | python3 -c 'import json,sys;[print(a["name"]) for a in json.load(sys.stdin)["assets"]]' | sort) \
        <(curl -s -H "Authorization: Bearer $GITHUB_TOKEN" \
          https://api.github.com/repos/velocity303/gnostr/releases/tags/v0.4.0 \
          | python3 -c 'import json,sys;[print(a["name"]) for a in json.load(sys.stdin)["assets"]]' | sort)
   ```

   Empty diff = identical asset name sets. Also eyeball that the notes render
   non-empty on both release pages.

## Failure modes

| Symptom | Cause / fix |
|---|---|
| exit 2, `REFUSING: GitHub mirror sync is human-gated` | `ALLOW_GITHUB_PUSH=1` not set — by design; get James's approval |
| `empty notes` error | Gitea release body is blank; re-create it with `generate_release_notes` (spec §2.5 / R1) before mirroring |
| `tag not found locally` | `git fetch --tags` in the clone you are running from |
| GitHub `404` on create | tag push and API are separate credentials — check `GITHUB_TOKEN` scope, and that the tag push succeeded first (the script orders it that way) |
| `PARITY FAILED: asset sets differ` | an upload raced or failed mid-run; re-run the script — it is idempotent (replace-by-name) |
| pre-push hook blocks even with the flag | the hook also runs a high-confidence secret scan on outgoing commits; fix the leak, do not bypass |

## Testing

`tests/test_mirror_release.py` runs the real script against an in-process stub
of both forge APIs plus a local bare repo standing in for the mirror: gate
refusal, dry-run read-only, full V4 parity, prerelease propagation, empty-notes
refusal, and update-in-place of a drifted release. No network access needed.
