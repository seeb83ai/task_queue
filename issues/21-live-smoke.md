---
title: "Live smoke test and prompt tuning"
status: open
type: HITL
labels: [needs-triage]
blocked_by: [11-merge-step]
---

# Live smoke test and prompt tuning

## What to build

Run the full flow against real test repositories with real Claude sessions. Review plan and implement output with the user and tune the prompts.

## Acceptance criteria

- [ ] One idea goes from `tq add` to a merged PR on a real test repo
- [ ] Prompt changes are recorded in `prompts/` with the reason in the commit
- [ ] User signs off

## Blocked by

- [11-merge-step](11-merge-step.md)
