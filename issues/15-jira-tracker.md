---
title: "Jira tracker (cloud and data center)"
status: open
type: AFK
labels: [needs-triage]
blocked_by: [13-sync-changes]
---

# Jira tracker (cloud and data center)

## What to build

`platforms/jira.py` implements `Tracker` for Jira Cloud and Data Center: transitions, priorities, `project_repos` routing and `import_jql`.

## Acceptance criteria

- [ ] `tq add PROJ-123` imports the ticket; the repo comes from `project_repos`, no match → `needs_user`
- [ ] Events run the configured transitions; a missing transition records an error and does not stop work
- [ ] Jira priorities map to P0..P3
- [ ] Subtasks, epics and issue links (blocks) are read
- [ ] `respx` tests for cloud and DC flavors

## Blocked by

- [13-sync-changes](13-sync-changes.md)
