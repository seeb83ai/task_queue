---
title: "Spike: usage, waiting state and session size from Claude Code"
status: open
type: HITL
labels: [needs-triage]
blocked_by: []
---

# Spike: usage, waiting state and session size from Claude Code

## What to build

Find out how the service can read, without an interactive session:
1. subscription usage (session % and weekly %),
2. whether a background session waits for the user (`claude agents --json`, `claude logs`),
3. the context size of a session (for resume vs. fresh session).

Write the findings to `docs/spikes/claude-observability.md` with a recommendation per point. A human decides which source `usage.py` and `agents.status` use.

## Acceptance criteria

- [ ] Findings document with tested commands and sample output for each point
- [ ] A recommendation per point, including the fallback if no source exists
- [ ] Decision recorded by the user

## Blocked by

None - can start immediately
