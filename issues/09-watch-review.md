---
title: "Watch step: review comments"
status: open
type: AFK
labels: [needs-triage]
blocked_by: [08-watch-ci]
---

# Watch step: review comments

## What to build

New human comments on a PR start a `fix_review` agent. The agent changes code or replies with `tq pr reply`. The service posts the replies and never resolves threads.

## Acceptance criteria

- [ ] Comments from the service itself (`posted_comments`) and bots not on `bot_allowlist` are ignored; the user's own comments count
- [ ] Comments that arrive while a fix run is active are batched into the next round
- [ ] `tq pr reply <comment_id> <text>` queues a reply; the service posts it and records the id
- [ ] Fix rounds count against `fix_rounds_per_pr`

## Blocked by

- [08-watch-ci](08-watch-ci.md)
