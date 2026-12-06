---
title: "Plan step (light) with a fake claude"
status: done
type: AFK
labels: [needs-triage]
blocked_by: [01-walking-skeleton]
---

# Plan step (light) with a fake claude

## What to build

The daemon picks up `new` tasks and starts a planning session. The agent submits a plan with `tq plan submit`, and the task becomes `planned`.

Includes `agents.py` (`start`, `status`, `resume`, `stop`, `list_sessions`, command line and env cleaning per SPEC §7), `git.worktree(detached=True)` with the per-repo lock, `plan.py` (parse + validate per SPEC §5), `prompts/plan.md`, the plan loop with `limits.plan`, and the fake `tests/bin/claude`.

## Acceptance criteria

- [x] A `new` task is claimed (run row with `session_id`) up to `limits.plan` in parallel
- [x] The planning session runs in a detached worktree on `origin/<default>`, never in the user's checkout
- [x] `agents.start` removes token variables from the environment and sets `TQ_RUN_ID`, `TQ_DB`, `TQ_CONFIG` (unit test on the built command and env)
- [x] `tq plan submit` reports every validation error at once (exit 1); a valid plan moves the task to `planned` and stores `plan_md`
- [x] A session that ends without a valid submit is retried once, then the task gets `needs_user`
- [x] The dashboard shows the plan run and the `planned` task

## Blocked by

- [01-walking-skeleton](01-walking-skeleton.md)
