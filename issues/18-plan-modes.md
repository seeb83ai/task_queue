---
title: "Plan modes full and none, auto approve"
status: done
type: AFK
labels: [needs-triage]
blocked_by: [05-approve-files-tracker]
---

# Plan modes full and none, auto approve

## What to build

Support `--plan full|light|none` and `workflow.plan_mode` / `auto_approve_plans`.

## Acceptance criteria

- [x] `full` uses the grill-me instructions in the plan prompt
- [x] `none` creates the plan from the ticket without an agent (one PR in the task repo)
- [x] `auto_approve_plans: true` moves `planned` to `approved` without user action

## Blocked by

- [05-approve-files-tracker](05-approve-files-tracker.md)
