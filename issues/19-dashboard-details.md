---
title: "Dashboard: task detail, agents, PRs and actions"
status: open
type: AFK
labels: [needs-triage]
blocked_by: [06-implement-step]
---

# Dashboard: task detail, agents, PRs and actions

## What to build

Complete the dashboard views and actions of SPEC §11.

## Acceptance criteria

- [ ] Task detail: plan, deps, PRs, runs, notes, errors
- [ ] Agents view: role, model, runtime, waiting state, copyable `claude attach <id>`
- [ ] PR view: CI, review, mergeable, link
- [ ] Actions: approve, replan, priority, retry, cancel, pause/resume (task and global)
- [ ] Header: limits per step and usage
- [ ] JS unit tests for the pure functions and an e2e test for one action

## Blocked by

- [06-implement-step](06-implement-step.md)
