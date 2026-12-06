---
title: "Implement step to draft PR (fake VCS)"
status: open
type: AFK
labels: [needs-triage]
blocked_by: [05-approve-files-tracker]
---

# Implement step to draft PR (fake VCS)

## What to build

The daemon claims approved, unblocked tasks, creates branch worktrees in every repo of the task, starts one implement session, runs the repo checks after `tq done`, pushes, and opens draft PRs. A `fake` platform (VCS + tracker in memory or on disk, local bare repo as remote) is used.

## Acceptance criteria

- [ ] Claim up to `limits.implement`; tracker event `in_progress`
- [ ] One worktree per repo on `tq/{key}-{slug}`
- [ ] After `tq done`: checks run per worktree; red → the same session is resumed with the output tail, at most `check_retries` times, then `needs_user`
- [ ] Green → push, `open_pr(draft=True)` with `Closes <ref>`, PR rows get number/url, task `in_review`, tracker event `in_review`
- [ ] Pipeline integration test with fake platform + fake claude from `tq add` to `in_review`

## Blocked by

- [05-approve-files-tracker](05-approve-files-tracker.md)
