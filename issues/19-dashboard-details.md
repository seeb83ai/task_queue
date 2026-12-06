---
title: "Dashboard: task detail, agents, PRs and actions"
status: done
type: AFK
labels: [needs-triage]
blocked_by: [06-implement-step]
---

# Dashboard: task detail, agents, PRs and actions

## What to build

Complete the dashboard views and actions of SPEC §11.

## Acceptance criteria

- [x] Task detail: plan, deps, PRs, runs, notes, errors
- [x] Agents view: role, model, runtime, waiting state, copyable `claude attach <id>`
- [x] PR view: CI, review, mergeable, link
- [x] Actions: approve, replan, priority, retry, cancel, pause/resume (task and global)
- [x] Header: limits per step and usage
- [x] JS unit tests for the pure functions and an e2e test for one action

## Blocked by

- [06-implement-step](06-implement-step.md)
