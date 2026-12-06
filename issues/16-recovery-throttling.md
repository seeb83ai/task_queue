---
title: "Recovery, pause and usage throttling"
status: open
type: AFK
labels: [needs-triage]
blocked_by: [06-implement-step, 02-spike-claude-observability]
---

# Recovery, pause and usage throttling

## What to build

A restarted daemon adopts running sessions. Users can pause globally or per task. The service stops starting new sessions at the usage threshold or when rate limited.

## Acceptance criteria

- [ ] On start: running/waiting sessions are adopted, exited ones without `tq done` and unknown ones become `failed` and follow the retry rules
- [ ] Pipeline test: kill the daemon during implement, restart, the task completes
- [ ] `tq pause|resume [<id>]` and the dashboard buttons stop/allow new sessions
- [ ] `usage()` at or above `stop_new_sessions_at_pct` blocks new sessions; running ones continue
- [ ] A rate-limited run is resumed after the reset time and does not count as an attempt

## Blocked by

- [06-implement-step](06-implement-step.md)
- [02-spike-claude-observability](02-spike-claude-observability.md)
