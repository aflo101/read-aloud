#!/bin/bash
# /save — commit this repo's state with a real message, after a secret scan.
#
# Deterministic mechanics; the commit message is supplied by the caller (Claude
# composes it from the diff). Manual trigger by design: nothing leaves the machine
# until you ask. The secret scan below is the backstop for anything .gitignore misses.
#
# Usage: harness-save.sh "commit message"

set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO" || { echo "save: cannot reach $REPO"; exit 1; }

MSG="${1:-}"
if [ -z "$MSG" ]; then
  echo "save: refusing to commit without a message."
  exit 1
fi

if [ -z "$(git status --porcelain)" ]; then
  echo "save: nothing to commit — tree is clean."
  exit 0
fi

git add -A

# --- Secret scan -----------------------------------------------------------
# .gitignore is pattern-based and only catches what we anticipated; `git add -A`
# is unbounded. This is the backstop. Scans staged filenames + newly added lines.
# This script is excluded from the content scan (it contains the patterns itself).
SELF=':(exclude).claude/hooks/harness-save.sh'

NAME_HITS="$(git diff --cached --name-only \
  | grep -Ei '(\.pem|\.key|\.p12|\.pfx)$|(^|/)\.env($|\.)|(^|/)id_(rsa|ed25519)$|credentials\.json$' || true)"

CONTENT_HITS="$(git diff --cached -U0 -- . "$SELF" \
  | grep -E '^\+' \
  | grep -Ein 'sk-ant-[A-Za-z0-9_-]{20}|AKIA[0-9A-Z]{16}|BEGIN [A-Z ]*PRIVATE KEY|gh[pousr]_[A-Za-z0-9]{20}|github_pat_[A-Za-z0-9_]{20}|xox[abprs]-[A-Za-z0-9-]{10}|AIza[0-9A-Za-z_-]{30}' \
  | head -5 || true)"

if [ -n "$NAME_HITS" ] || [ -n "$CONTENT_HITS" ]; then
  echo "save: ABORTED — possible secret in the staged changes."
  [ -n "$NAME_HITS" ]    && { echo "  suspicious filenames:"; echo "$NAME_HITS" | sed 's/^/    /'; }
  [ -n "$CONTENT_HITS" ] && { echo "  suspicious content (staged additions):"; echo "$CONTENT_HITS" | cut -c1-120 | sed 's/^/    /'; }
  echo "  Changes are left STAGED for inspection. Unstage with: git reset"
  echo "  If this is a false positive, commit manually with --no-verify semantics (plain git commit)."
  exit 2
fi

# --- Commit ----------------------------------------------------------------
if ! git commit --quiet -m "$MSG"; then
  echo "save: commit failed."
  exit 1
fi
echo "save: committed — $(git log -1 --format='%h %s')"

# --- Sync ------------------------------------------------------------------
git remote get-url origin >/dev/null 2>&1 || { echo "save: no remote; committed locally only."; exit 0; }

export GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=5"
export GIT_TERMINAL_PROMPT=0
BRANCH="$(git branch --show-current)"

if ! git pull --rebase --autostash --quiet origin "$BRANCH" 2>/dev/null; then
  git rebase --abort 2>/dev/null
  echo "save: committed locally, but pull --rebase failed (conflict or remote unreachable). Not pushed — resolve, then: git push"
  exit 0
fi

if git push --quiet origin "$BRANCH" 2>/dev/null; then
  echo "save: pushed to origin/$BRANCH."
else
  echo "save: committed locally; push failed (remote unreachable?). Retry with: git push"
fi

exit 0
