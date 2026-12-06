---
title: "Watch step: CI status and CI fix agent"
status: done
type: AFK
labels: [needs-triage]
blocked_by: [07-github-platform]
---

# Watch step: CI status and CI fix agent

## What to build

The watch loop polls every PR in the `prs` table. Green CI on a draft marks it ready. Red CI starts a `fix_ci` agent in the PR worktree with the failed job log tail.

## Acceptance criteria

- [x] Only PRs from the `prs` table are polled
- [x] Draft + CI green → `mark_ready`, PR state `ready`
- [x] CI red → one `fix_ci` run per PR (resume implement session if available, otherwise fresh), up to `limits.review`
- [x] After the fix agent's `tq done` the service pushes; `fix_rounds_per_pr` exceeded → `needs_user`
- [x] Approved + CI green + no open threads → PR `mergeable`; all PRs mergeable → task `mergeable`

## Blocked by

- [07-github-platform](07-github-platform.md)
