---
title: "Merge step and task completion"
status: done
type: AFK
labels: [needs-triage]
blocked_by: [08-watch-ci]
---

# Merge step and task completion

## What to build

Mergeable PRs are merged when automerge is on (repo, otherwise instance), in `depends_on` order, natively or by the service. Manual merges are detected. After the merge the service cleans up, completes the task and unblocks dependents.

## Acceptance criteria

- [x] Merge only when all conditions of CONCEPT §5.5 hold; `merge_via` native/service and `merge_method` from config
- [x] PRs of one task merge in `depends_on` order
- [x] Manual merge by the user is detected by watch and handled the same way
- [x] After merge: worktree removed, branch deleted; task `done` when all PRs merged and all subtasks done; tracker event `done`
- [x] Dependent tasks become unblocked; their existing worktrees are rebased
- [x] Pipeline test: `tq add` → `done` with automerge on the fake platform

## Blocked by

- [08-watch-ci](08-watch-ci.md)
