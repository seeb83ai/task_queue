---
title: "Sync: detect external ticket changes"
status: open
type: AFK
labels: [needs-triage]
blocked_by: [07-github-platform]
---

# Sync: detect external ticket changes

## What to build

The sync loop imports tickets from the configured filter and refreshes imported tickets, applying the change table of CONCEPT §5.0.

## Acceptance criteria

- [ ] Import filter (`search()`) imports new tickets as `new`
- [ ] Closed / deleted / reassigned → `cancelled`, running agents stopped, open PRs flagged only
- [ ] Description changed before approval → replan; after approval → `needs_user` with diff
- [ ] New ticket comments become notes; priority changes are applied
- [ ] PR closed by hand → PR `closed`, only PR → task `needs_user`

## Blocked by

- [07-github-platform](07-github-platform.md)
