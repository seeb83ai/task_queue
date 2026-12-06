---
title: "Epics, subtasks and dependencies from trackers"
status: open
type: AFK
labels: [needs-triage]
blocked_by: [03-inbox, 11-merge-step]
---

# Epics, subtasks and dependencies from trackers

## What to build

Adding an epic or a ticket with children imports the children. Unknown blockers are pulled in as `proposed`. `blocked` is derived and visible.

## Acceptance criteria

- [ ] An epic is never planned or implemented; its state is derived from its children
- [ ] Children of an added ticket are imported as `new` with `parent_id`
- [ ] Unimported `blocked_by` tickets become `proposed` with `source=dependency:<id>`
- [ ] Blocked tasks are not claimed by implement and not merged; dashboard shows a badge; tracker event `blocked` is emitted

## Blocked by

- [03-inbox](03-inbox.md)
- [11-merge-step](11-merge-step.md)
