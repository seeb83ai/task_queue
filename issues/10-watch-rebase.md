---
title: "Watch step: rebase and conflict agent"
status: open
type: AFK
labels: [needs-triage]
blocked_by: [08-watch-ci]
---

# Watch step: rebase and conflict agent

## What to build

When a PR branch is behind the default branch, the service rebases it deterministically and pushes. Only on a conflict does it start a `fix_rebase` agent.

## Acceptance criteria

- [ ] Behind, no conflict → rebase + `--force-with-lease` push, no agent
- [ ] Conflict → `fix_rebase` run in the worktree with the conflict left in progress
- [ ] Integration test with temporary git repos for both cases

## Blocked by

- [08-watch-ci](08-watch-ci.md)
