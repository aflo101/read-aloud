---
description: Commit and push this repo's state with a real commit message
allowed-tools: Bash(git status:*), Bash(git diff:*), Bash(git log:*), Bash(.claude/hooks/harness-save.sh:*)
---

Commit the current state of this repo and sync it to GitHub (MacBook ↔ Mini).

1. Run `git status --short` and `git diff --stat`. If the tree is clean, say so and stop.
2. For substantive changes, skim `git diff` so the message reflects *what actually changed*.
3. Compose a **one-line commit message** (~72 chars) in this project's terms — the decision
   made or the thing built, not the file touched. `Lock draft order` beats `Update project.md`.
4. Run: `.claude/hooks/harness-save.sh "your message here"`
5. Report the result verbatim. **If it exits 2, a secret scan tripped** — do not bypass it,
   do not commit manually. Show the flagged lines and let Alex decide.

**This repo is PUBLIC** — everything committed is world-readable. Real data, client names and internal notes never go here.

$ARGUMENTS
