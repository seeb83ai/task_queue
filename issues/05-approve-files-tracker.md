---
title: "Approve or replan a plan; files tracker"
status: open
type: AFK
labels: [needs-triage]
blocked_by: [04-plan-step]
---

# Approve or replan a plan; files tracker

## What to build

The user approves a plan (CLI or dashboard). The service then creates the tickets, the subtasks, the PR rows and the deps. The first tracker is `files`: one markdown file per ticket with YAML frontmatter.

## Acceptance criteria

- [ ] `platforms/files.py` implements `Tracker` (`fetch`, `search`, `create`, `comment`, `emit`) on a directory; `tq add file:<name>` imports a ticket
- [ ] `tq approve <id>`: an idea gets a ticket, every subtask gets a ticket and a task in `approved` with its own `plan_md`, `prs` and `deps` rows exist, the plan is commented on the ticket
- [ ] `tq replan <id> --reason X` moves the task back to `new` and stores the reason as a note
- [ ] `tq note <text>` (agent) stores a note; notes appear in `tq show` and the task detail
- [ ] Integration test: plan with 2 PRs and 1 subtask → correct rows and files

## Blocked by

- [04-plan-step](04-plan-step.md)
