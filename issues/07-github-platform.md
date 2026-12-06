---
title: "GitHub platform: issues and pull requests"
status: open
type: AFK
labels: [needs-triage]
blocked_by: [06-implement-step]
---

# GitHub platform: issues and pull requests

## What to build

`platforms/github.py` implements `Tracker` and `Vcs` against the REST API (`https://api.github.com` or an Enterprise URL). Users can add GitHub issues, and the implement step opens real draft PRs. `tq repo add <path>` detects instance, project and default branch from git.

## Acceptance criteria

- [ ] `tq add owner/repo#42` and a GitHub issue URL import the issue
- [ ] Tracker events map to labels / close per config; failures go to `tasks.error` and do not stop work
- [ ] `open_pr`, `status`, `mark_ready`, `ci_log`, `reply`, `merge` work against `respx` fixtures
- [ ] `tq repo add <path>` writes the repo entry (instance by remote host, project, default branch)
- [ ] Live smoke test (`-m live`) is written but skipped by default

## Blocked by

- [06-implement-step](06-implement-step.md)
