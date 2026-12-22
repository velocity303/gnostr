#!/usr/bin/env bash
# mirror-release.sh — sync a Gitea release to the GitHub mirror with full parity.
#
# Spec: docs/specs/release-pipeline-v1.md §4.1 + §8 R2.
# A release is not shipped until the GitHub mirror carries the tag, the notes,
# and ALL assets (the v0.3.0 zero-asset drift on GitHub is the bug this kills).
#
# Steps:
#   1. Read the Gitea release for <tag> (name, notes, prerelease flag, assets).
#   2. Push <tag> to the GitHub mirror.
#   3. Create or update the GitHub release with identical name/notes/prerelease.
#   4. Upload ALL Gitea release assets (replace-by-name on the GitHub side).
#   5. Verify parity (§9 V4): asset name sets identical, notes non-empty on both.
#
# HUMAN GATE (spec §7): pushing to GitHub requires ALLOW_GITHUB_PUSH=1, set only
# by a human after James's audit. This script refuses without it — agents must
# never set the flag themselves. DRY_RUN=1 previews without writing anything.
#
# Usage:
#   tools/mirror-release.sh <tag>            # real run (needs ALLOW_GITHUB_PUSH=1)
#   DRY_RUN=1 tools/mirror-release.sh <tag>  # read-only preview + drift report
#
# Environment (defaults target this repo; every value is overridable so the
# script is testable against stub servers / a throwaway bare repo):
#   GITEA_URL        default http://192.168.5.134:3000
#   GITEA_REPO       default VelocityNet/gnostr
#   GITEA_TOKEN      optional (private repos / write scopes)
#   GITHUB_API       default https://api.github.com
#   GITHUB_REPO      default velocity303/gnostr
#   GITHUB_TOKEN     required for real runs (release write scope)
#   GITHUB_GIT_URL   default git@github.com:velocity303/gnostr.git
#   ALLOW_GITHUB_PUSH  must be 1 for real runs (human approval, spec §7)
#   DRY_RUN          1 = preview only; no pushes, no API writes
set -euo pipefail

TAG="${1:-}"
if [ -z "$TAG" ] || [ $# -gt 1 ]; then
  echo "usage: $0 <tag>   (e.g. $0 v0.4.0; DRY_RUN=1 to preview)" >&2
  exit 64
fi

GITEA_URL="${GITEA_URL:-http://192.168.5.134:3000}"
GITEA_REPO="${GITEA_REPO:-VelocityNet/gnostr}"
GITHUB_API="${GITHUB_API:-https://api.github.com}"
GITHUB_REPO="${GITHUB_REPO:-velocity303/gnostr}"
GITHUB_GIT_URL="${GITHUB_GIT_URL:-git@github.com:velocity303/gnostr.git}"
DRY_RUN="${DRY_RUN:-0}"

log() { printf '[mirror-release] %s\n' "$*"; }
die() { printf '[mirror-release] ERROR: %s\n' "$*" >&2; exit 1; }

# --- human gate (spec §7): refuse before touching anything --------------------
if [ "$DRY_RUN" != "1" ] && [ "${ALLOW_GITHUB_PUSH:-0}" != "1" ]; then
  printf '[mirror-release] REFUSING: GitHub mirror sync is human-gated (spec §7).\n' >&2
  printf '[mirror-release] The public mirror copy needs James'\''s approval per sync.\n' >&2
  printf '[mirror-release] Re-run with ALLOW_GITHUB_PUSH=1 after the audit, or DRY_RUN=1 to preview.\n' >&2
  exit 2
fi
if [ "$DRY_RUN" != "1" ] && [ -z "${GITHUB_TOKEN:-}" ]; then
  die "GITHUB_TOKEN is required for a real mirror sync (GitHub API release writes)"
fi

gitea_auth=()
[ -n "${GITEA_TOKEN:-}" ] && gitea_auth=(-H "Authorization: token $GITEA_TOKEN")
gh_auth=(-H "Authorization: Bearer ${GITHUB_TOKEN:-none}")

gitea_get() { # <path> [extra curl args...]
  local path="$1"; shift
  curl -sfL "${gitea_auth[@]}" "$@" "$GITEA_URL$path"
}
gh_get() { # <path>
  curl -sf "${gh_auth[@]}" -H "Accept: application/vnd.github+json" "$GITHUB_API$1"
}

WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT

# --- 1. read the Gitea release -------------------------------------------------
log "reading Gitea release $GITEA_REPO $TAG ($GITEA_URL)"
RELEASE_JSON="$(gitea_get "/api/v1/repos/$GITEA_REPO/releases/tags/$TAG" -o "$WORKDIR/gitea_release.json" -w '%{http_code}')" \
  || die "could not read Gitea release for tag $TAG (is the tag released on Gitea?)"
[ "$RELEASE_JSON" = "200" ] || die "Gitea has no release for tag $TAG (HTTP $RELEASE_JSON)"

REL_NAME="$(python3 -c 'import json;print(json.load(open("'"$WORKDIR"'/gitea_release.json"))["name"])')"
REL_PRERELEASE="$(python3 -c 'import json;print("true" if json.load(open("'"$WORKDIR"'/gitea_release.json"))["prerelease"] else "false")')"
python3 -c 'import json,sys; sys.exit(0 if (json.load(open("'"$WORKDIR"'/gitea_release.json")).get("body") or "").strip() else 1)' \
  || die "Gitea release $TAG has empty notes; regenerate them (generate_release_notes, spec §2.5) before mirroring — V4 requires non-empty notes on both sides"
# asset lines: "<id> <name>"
python3 -c 'import json
for a in json.load(open("'"$WORKDIR"'/gitea_release.json"))["assets"]:
    print(a["id"], a["name"])' > "$WORKDIR/assets.txt"
ASSET_COUNT="$(wc -l < "$WORKDIR/assets.txt" | tr -d " ")"
log "Gitea release: name='$REL_NAME' prerelease=$REL_PRERELEASE assets=$ASSET_COUNT"

# --- 2. download every Gitea asset ---------------------------------------------
while read -r aid aname; do
  [ -n "$aid" ] || continue
  log "downloading asset: $aname"
  gitea_get "/api/v1/repos/$GITEA_REPO/releases/assets/$aid" -o "$WORKDIR/$aname" \
    || die "failed to download Gitea asset $aname (id $aid)"
done < "$WORKDIR/assets.txt"

# --- 3. push the tag to the GitHub mirror ---------------------------------------
git rev-parse -q --verify "refs/tags/$TAG" >/dev/null \
  || die "tag $TAG not found locally — run 'git fetch --tags' in this clone first"
if [ "$DRY_RUN" = "1" ]; then
  log "DRY-RUN: would push tag $TAG -> $GITHUB_GIT_URL"
else
  log "pushing tag $TAG -> $GITHUB_GIT_URL"
  git push "$GITHUB_GIT_URL" "refs/tags/$TAG:refs/tags/$TAG"
fi

# --- 4. create/update the GitHub release ----------------------------------------
export TAG REL_NAME REL_PRERELEASE
REL_BODY="$(python3 -c 'import json;print(json.load(open("'"$WORKDIR"'/gitea_release.json")).get("body") or "")')"
export REL_BODY
PAYLOAD="$(python3 -c 'import json,os
print(json.dumps({
    "tag_name": os.environ["TAG"],
    "name": os.environ["REL_NAME"],
    "body": os.environ["REL_BODY"],
    "prerelease": os.environ["REL_PRERELEASE"] == "true",
}))' )"

# 404 here is normal (release not created yet) — swallow it despite pipefail.
GH_ID="$( { gh_get "/repos/$GITHUB_REPO/releases/tags/$TAG" || true; } \
  | python3 -c 'import json,sys
try:
    print(json.load(sys.stdin).get("id", ""))
except Exception:
    print("")' )"

if [ "$DRY_RUN" = "1" ]; then
  action="create"
  [ -n "$GH_ID" ] && action="update"
  log "DRY-RUN: would $action GitHub release $GITHUB_REPO/$TAG (name='$REL_NAME' prerelease=$REL_PRERELEASE, body ${#REL_BODY} chars)"
  while read -r aid aname; do
    [ -n "$aid" ] || continue
    log "DRY-RUN: would upload asset $aname"
  done < "$WORKDIR/assets.txt"
else
  if [ -n "$GH_ID" ]; then
    log "updating existing GitHub release id=$GH_ID"
    curl -sf -X PATCH "${gh_auth[@]}" -H "Content-Type: application/json" \
      -d "$PAYLOAD" "$GITHUB_API/repos/$GITHUB_REPO/releases/$GH_ID" -o /dev/null \
      || die "GitHub release update failed for $TAG"
  else
    log "creating GitHub release for $TAG"
    GH_ID="$(curl -sf -X POST "${gh_auth[@]}" -H "Content-Type: application/json" \
      -d "$PAYLOAD" "$GITHUB_API/repos/$GITHUB_REPO/releases" \
      | python3 -c 'import json,sys;print(json.load(sys.stdin)["id"])')" \
      || die "GitHub release creation failed for $TAG"
    log "created GitHub release id=$GH_ID"
  fi

  # --- 5. upload all assets (replace-by-name) -----------------------------------
  gh_get "/repos/$GITHUB_REPO/releases/$GH_ID/assets" > "$WORKDIR/gh_assets.json" || echo "[]" > "$WORKDIR/gh_assets.json"
  while read -r aid aname; do
    [ -n "$aid" ] || continue
    stale_ids="$(python3 -c 'import json,sys
name = sys.argv[1]
print(" ".join(str(a["id"]) for a in json.load(open("'"$WORKDIR"'/gh_assets.json")) if a["name"] == name))' "$aname")"
    for sid in $stale_ids; do
      log "replacing existing GitHub asset $aname (id $sid)"
      curl -sf -X DELETE "${gh_auth[@]}" \
        "$GITHUB_API/repos/$GITHUB_REPO/releases/assets/$sid" -o /dev/null || true
    done
    enc_name="$(python3 -c 'import sys,urllib.parse;print(urllib.parse.quote(sys.argv[1]))' "$aname")"
    log "uploading asset to GitHub: $aname"
    curl -sf -X POST "${gh_auth[@]}" -H "Content-Type: application/octet-stream" \
      --data-binary "@$WORKDIR/$aname" \
      "$GITHUB_API/repos/$GITHUB_REPO/releases/$GH_ID/assets?name=$enc_name" -o /dev/null \
      || die "GitHub asset upload failed: $aname"
  done < "$WORKDIR/assets.txt"

  # drop GitHub-only assets: V4 demands identical sets, not supersets
  extra_ids="$(python3 -c 'import json,sys
wanted = {line.split(" ", 1)[1] for line in open("'"$WORKDIR"'/assets.txt") if line.strip()}
print(" ".join(str(a["id"]) for a in json.load(open("'"$WORKDIR"'/gh_assets.json")) if a["name"] not in wanted))')"
  for eid in $extra_ids; do
    log "removing GitHub-only asset not present on Gitea (id $eid)"
    curl -sf -X DELETE "${gh_auth[@]}" \
      "$GITHUB_API/repos/$GITHUB_REPO/releases/assets/$eid" -o /dev/null || true
  done
fi

# --- 6. parity verification (§9 V4) ----------------------------------------------
if [ "$DRY_RUN" = "1" ]; then
  log "DRY-RUN complete: no writes performed. Re-run with ALLOW_GITHUB_PUSH=1 after James's audit."
  exit 0
fi

gitea_get "/api/v1/repos/$GITEA_REPO/releases/tags/$TAG" > "$WORKDIR/gitea_final.json" || die "parity check: Gitea release vanished"
gh_get "/repos/$GITHUB_REPO/releases/tags/$TAG" > "$WORKDIR/gh_final.json" || die "parity check: GitHub release vanished"
gh_get "/repos/$GITHUB_REPO/releases/$GH_ID/assets" > "$WORKDIR/gh_final_assets.json" || echo "[]" > "$WORKDIR/gh_final_assets.json"

python3 - "$WORKDIR" <<'PY' || exit 1
import json, sys
w = sys.argv[1]
g = json.load(open(f"{w}/gitea_final.json"))
h = json.load(open(f"{w}/gh_final.json"))
g_assets = sorted(a["name"] for a in g["assets"])
h_assets = sorted(a["name"] for a in json.load(open(f"{w}/gh_final_assets.json")))
problems = []
if g_assets != h_assets:
    only_g = sorted(set(g_assets) - set(h_assets))
    only_h = sorted(set(h_assets) - set(g_assets))
    problems.append(f"asset sets differ: gitea-only={only_g} github-only={only_h}")
if not (g.get("body") or "").strip():
    problems.append("Gitea notes empty")
if not (h.get("body") or "").strip():
    problems.append("GitHub notes empty")
if g.get("name") != h.get("name"):
    problems.append(f"names differ: {g.get('name')!r} vs {h.get('name')!r}")
if bool(g.get("prerelease")) != bool(h.get("prerelease")):
    problems.append("prerelease flags differ")
if problems:
    print("[mirror-release] PARITY FAILED:", "; ".join(problems), file=sys.stderr)
    sys.exit(1)
print(f"[mirror-release] PARITY OK: {len(g_assets)} assets identical on both sides, notes non-empty on both")
PY

log "mirror sync of $TAG complete"
