---
title: "Inbox: proposed tasks, accept and reject"
status: done
type: AFK
labels: [needs-triage]
blocked_by: [01-walking-skeleton]
---

# Inbox: proposed tasks, accept and reject

## What to build

Tasks from agents and producers start in `proposed`. The user accepts or rejects them in the CLI and on the dashboard.

## Acceptance criteria

- [x] `tq add <text> --proposed --source S` creates a `proposed` task; with `TQ_RUN_ID` set, source is `agent:<run_id>`
- [x] A second `--proposed` with the same source and title while the first is open is rejected (exit 1)
- [x] `tq accept|reject <id>` and `POST /api/tasks/{id}/accept|reject` move the task to `new` / `rejected`
- [x] The dashboard shows an inbox with accept/reject buttons; the input field on top adds tasks as `new`
- [x] Unit, JS unit and e2e tests cover the flow

## Blocked by

- [01-walking-skeleton](01-walking-skeleton.md)
