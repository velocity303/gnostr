#!/usr/bin/env bash
# scan-secrets.sh — scan git content for credential-shaped strings.
# Usage:
#   scan-secrets.sh --staged            scan staged diff (pre-commit)
#   scan-secrets.sh --revs <range>      scan commits in range (pre-push)
#   scan-secrets.sh --tree              scan working tree (CI)
#   scan-secrets.sh --all-history       scan every commit object (audit)
# Exit 0 = clean, 1 = findings. Patterns: ~/.git-hooks/secret-patterns (soft),
# secret-patterns-hard (GitHub gate: high-confidence only).
set -u
PAT_SOFT="${SECRET_PATTERNS:-$HOME/.git-hooks/secret-patterns}"
PAT_HARD="${SECRET_PATTERNS_HARD:-$HOME/.git-hooks/secret-patterns-hard}"
MODE="${1:---staged}"
PATS="$PAT_SOFT"
[ "${GITHUB_GATE:-0}" = "1" ] && PATS="$PAT_HARD"
[ -f "$PATS" ] || { echo "scan-secrets: pattern file missing: $PATS" >&2; exit 2; }

EXCLUDE='\.env$|secret-patterns|test[_-]secret|tests/|ncryptsec1qgg9947rlpvqu76pj5ecreduf9jxhselq2nae2kghhvd5g7dgjtcxfqt'
# ^ last entry = official NIP-49 spec test vector (public, published in the NIP)
findings=0
report() {
  # $1 = label, stdin = content
  local hits
  hits=$(grep -inE -f "$PATS" 2>/dev/null | grep -vE "$EXCLUDE" | head -5)
  if [ -n "$hits" ]; then
    echo "SECRET SCAN FINDING in $1:" >&2
    echo "$hits" | sed 's/^/  /' >&2
    findings=$((findings+1))
  fi
}

case "$MODE" in
  --staged)
    report "staged changes" < <(git diff --cached -U0)
    ;;
  --revs)
    range="$2"
    for sha in $(git rev-list "$range" 2>/dev/null); do
      report "commit $sha" < <(git show "$sha")
    done
    ;;
  --tree)
    hits=$(git grep -InE -f "$PATS" -- . 2>/dev/null | grep -vE "$EXCLUDE" | head -10)
    if [ -n "$hits" ]; then
      echo "SECRET SCAN FINDING in working tree:" >&2
      echo "$hits" | sed 's/^/  /' >&2
      findings=$((findings+1))
    fi
    ;;
  --all-history)
    for sha in $(git rev-list --all); do
      report "commit $sha" < <(git show "$sha" 2>/dev/null)
    done
    ;;
  *) echo "usage: scan-secrets.sh --staged|--revs <range>|--tree|--all-history" >&2; exit 2 ;;
esac

if [ "$findings" -gt 0 ]; then
  echo "scan-secrets: BLOCKED — $findings finding(s). Scrub before pushing." >&2
  exit 1
fi
echo "scan-secrets: clean ($MODE)"
exit 0
