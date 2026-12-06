---
title: "Repo setup agent for `tq repo add`"
status: done
type: AFK
labels: [needs-triage]
blocked_by: [07-github-platform]
---

# Repo setup agent for `tq repo add`

## What to build

`tq repo add <path>` runs a one-off `repo_setup` agent that proposes the check commands from README, CLAUDE.md, build files and CI config. The user confirms or edits before the config is written.

## Acceptance criteria

- [x] The agent runs with `models.repo_setup` and returns check commands
- [x] The user sees the proposal and confirms or edits it before it is written
- [x] Fake claude test covers the flow

## Blocked by

- [07-github-platform](07-github-platform.md)
