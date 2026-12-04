#!/bin/bash
# SessionStart hook — pull the repo so a session never opens on stale state.
#
# Closes the read half of the cross-device divergence window (Mac Mini vs laptop).
# Deliberately non-fatal: a missing network, an offline remote, or a rebase conflict
# must never block a session from starting. Worst case it prints a warning.
#
# Fires on: startup, resume (not clear/compact — those are mid-session).

set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO" 2>/dev/null || exit 0
NAME="$(basename "$REPO")"

# Only act on a real git repo with a remote.
git rev-parse --git-dir >/dev/null 2>&1 || exit 0
git remote get-url origin >/dev/null 2>&1 || exit 0

# BatchMode so a missing/locked ssh key fails fast instead of prompting and hanging
# the session start. ConnectTimeout keeps an unreachable remote to ~5s.
export GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=5"
export GIT_TERMINAL_PROMPT=0

if ! git fetch --quiet origin 2>/dev/null; then
  echo "$NAME: remote unreachable — working from local state (commits still safe)."
  exit 0
fi

BEHIND="$(git rev-list --count HEAD..@{u} 2>/dev/null || echo 0)"
AHEAD="$(git rev-list --count @{u}..HEAD 2>/dev/null || echo 0)"

if [ "$BEHIND" -eq 0 ]; then
  [ "$AHEAD" -gt 0 ] && echo "$NAME: up to date with origin; $AHEAD local commit(s) unpushed (/save to push)."
  exit 0
fi

# --autostash so a dirty tree doesn't block the rebase; uncommitted work is
# reapplied afterward.
if git pull --rebase --autostash --quiet origin "$(git branch --show-current)" 2>/dev/null; then
  echo "$NAME: pulled $BEHIND commit(s) from origin — state is current."
else
  # Leave the repo in a sane state rather than mid-rebase.
  git rebase --abort 2>/dev/null
  git stash pop 2>/dev/null
  echo "$NAME: WARNING — pull failed (likely a conflict with local edits). $BEHIND commit(s) behind origin; resolve manually before trusting local state."
fi

exit 0
