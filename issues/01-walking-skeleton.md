---
title: "Walking skeleton: add, list and see a task"
status: open
type: AFK
labels: [needs-triage]
blocked_by: []
---

# Walking skeleton: add, list and see a task

## What to build

Set up the project and push one thin path through every layer: a user adds an idea with the CLI and sees it in `tq list`, `tq show` and on the dashboard board.

Includes `pyproject.toml` (console script `tq`), `config.py` (load + resolve), `store.py` (full schema from SPEC §3, migrations, state machine table from SPEC §4), `cli.py` (`init`, `add` for free text, `list`, `show`), `daemon.py` + `web.py` (`tq serve`, `GET /`, `/dashboard.js`, `/api/state`, `/api/tasks/{id}`), `static/index.html` + `dashboard.js` (board with columns per state). All test levels are set up.

## Acceptance criteria

- [ ] `tq init` creates the config from the example (if missing) and the DB
- [ ] `tq add "some idea"` creates a task in state `new` with `source=user`
- [ ] `tq list` / `tq show <id>` (also `--json`) show it
- [ ] `store.transition` rejects every transition not in SPEC §4 (unit test over the whole table)
- [ ] `tq serve` serves the board; the task shows in column `new`
- [ ] pytest (unit + integration), `node --test tests/js` and one Playwright e2e test run green

## Blocked by

None - can start immediately
