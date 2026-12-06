---
title: "GitLab platform (cloud and self-hosted)"
status: open
type: AFK
labels: [needs-triage]
blocked_by: [11-merge-step]
---

# GitLab platform (cloud and self-hosted)

## What to build

`platforms/gitlab.py` implements `Tracker` and `Vcs` for gitlab.com and self-hosted instances, including native merge-when-pipeline-succeeds and scoped labels.

## Acceptance criteria

- [ ] All `Tracker` and `Vcs` methods pass `respx` tests for both a cloud and a self-hosted base URL
- [ ] `tq add group/project#42` and GitLab issue URLs resolve to the right instance
- [ ] `tq repo add` matches self-hosted hosts to their instance
- [ ] Live smoke test written, skipped by default

## Blocked by

- [11-merge-step](11-merge-step.md)
