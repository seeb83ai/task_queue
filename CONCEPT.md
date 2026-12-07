# tq – Task Queue Service: Concept

Status: concept agreed, input for spec and plan. Config reference: `src/tq/config.example.yaml`.

## 1. Goal

A local service that takes ideas and tickets and moves them through **plan → implement → review → merge**. Claude Code agents do the work in parallel. The service does every step that does not need an LLM deterministically (polling, status, pushing, opening PRs, merging, rebasing) to save tokens. Each agent gets only the context and model it needs.

The service and the UI use English. It runs on one machine and handles many repos.

## 2. Terms

| Term | Meaning |
|---|---|
| **Epic** | Container only. Never planned or implemented. Its state is derived from its children. |
| **Task** | A unit of work. It is planned and implemented and has 1..n PRs, possibly in several repos. It can have subtasks. |
| **Subtask** | A task with `parent_id`. Same lifecycle as a task. |
| **PR** | A pull or merge request that belongs to exactly one task and one repo. It is the unit of work for step 4. |
| **Run** | One agent session (role, Claude session id, start/end, result). The active run of a task is its owner. |
| **Note** | Task memory: decisions, learnings and answers that are not in the ticket. They are added to every new session of the task. |
| **Instance** | A configured server (GitHub, GitLab cloud or self-hosted, Jira cloud or DC, files). |

## 3. Data model (SQLite, WAL)

- `tasks(id, parent_id, kind[epic|task], title, body, source, ext_ref, instance, priority[P0..P3], state, attention, plan_mode[full|light|none], plan_md, content_hash, created_at, updated_at)`
- `deps(task_id, blocked_by_id, dropped)`: also across repos and trackers
- `prs(id, task_id, key, repo, branch, number, url, state, ci, review, depends_on)`
- `runs(id, task_id, pr_id?, role, session_id, started_at, ended_at, result[running|done|failed|rate_limited|stopped])`
- `notes(id, task_id, run_id?, text, created_at)`

The SQLite DB is the queue. There is no separate message queue. Each step selects tasks in its input state, ordered by `priority`, then by age. It claims a task atomically: it creates a run in a `BEGIN IMMEDIATE` transaction, but only if the task has no active run.

## 4. Task lifecycle

```mermaid
stateDiagram-v2
  [*] --> proposed: agent / producer / implicit dependency
  [*] --> new: user (CLI, dashboard)
  proposed --> new: user accepts
  proposed --> rejected: user rejects
  new --> planning: plan step claims
  new --> planned: plan_mode none
  planning --> planned: tq plan submit (valid)
  planned --> approved: user approves (or auto_approve)
  planned --> new: user requests replan
  approved --> implementing: implement step claims (deps merged)
  implementing --> in_review: checks green, PRs opened
  in_review --> mergeable: all PRs approved + CI green
  mergeable --> done: all PRs merged + all subtasks done
  in_review --> done: user merged manually
  done --> [*]
```

Orthogonal to `state`:
- **blocked** (derived): an entry in `blocked_by` is not `done` and not dropped. A cancelled, rejected or failed blocker never becomes `done`: the dependent gets an attention, and `tq unblock <id>` drops the dependency. The task keeps its state. `implement` does not claim it, and `merge` does not merge it.
- **attention** (`needs_user` + reason): the task stays in its state. It continues when the user resolves the cause. Causes: invalid plan, retries used up, ticket changed after approval, agent waiting in its session, unknown repo.
- **cancelled / failed**: terminal, with a reason.

A task is **done** when all of its PRs are merged and all of its subtasks are done. Cancelled and rejected subtasks do not count. At least one PR or one done subtask must exist. A container whose subtasks are all cancelled or rejected becomes `cancelled`. Only a done task stops blocking other tasks.

Tracker events (mapping per instance in the config): `new`, `in_progress`, `in_review`, `blocked`, `done`. If an event fails to apply, work does not stop. The error goes on the task and shows in the dashboard.

## 5. Steps

All steps are loops in one daemon `tq serve`. Concurrency limits: `limits.plan`, `limits.implement` (counts tasks), `limits.review` (counts PRs).

### 0. Sync (deterministic)
- Every `poll_interval_s`: import tickets that match the optional instance filter (`import_jql`, labels). These start as `new`.
- Refresh all imported tickets and compare `content_hash`:

| Change | Reaction |
|---|---|
| Ticket closed, deleted or assigned to someone else | `cancelled`, stop running agents. Open PRs stay open and are no longer watched or merged. PRs that tq opens after the cancel are closed. |
| Description changed before approval | Restart planning. A running session gets the diff by resume. |
| Description changed after approval | `needs_user` (ignore / replan) |
| Title/description edited by an untrusted user | text not used, untrusted note, `needs_user` (retry = ignore) |
| New comment | Store as a note |
| New `blocked_by` | Take it over. An unknown ticket goes to `proposed`. If implementation already started, only the merge waits. |
| Priority changed | Take it over (a manual priority stays until the tracker priority changes again) |
| PR closed by hand | PR `closed`. If it was the only PR, the task goes to `needs_user`. |
| PR merged by hand | Normal `merged` |

### 1. Intake
- Sources: user (`tq add`, dashboard), agents, external producers (cron + `tq add --proposed`).
- Input is free text (an idea) or a ticket reference or URL (`PROJ-123`, `gitlab:group/api#42`). The service detects which one from the format.
- An epic or a ticket with subtasks imports its children. Open `blocked_by` tickets that are not imported yet go to `proposed` (implicit pull).
- Only items the user adds start in `new`. Everything else goes to `proposed` (the inbox).
- Dedup: a `--proposed` item is rejected when an open item has the same `source` and the same title.
- Jira tickets map to a repo through `project_repos`. If there is no match, the task goes to `needs_user`.

### 2. Plan (agent, interactive)
- Session `claude --bg -n "tq#42 plan · PROJ-123 …"`, model `models.plan`, in a detached worktree on `origin/<default>`. Other repos are added with `--add-dir`.
- The planner first answers questions from code, CLAUDE.md, the ticket, linked tickets and notes. It asks the user only what is still open. The user answers in `claude agents`.
- `plan_mode`: `full` (grill-me, default for epics and large ideas), `light` (default, asks only when unclear), `none` (the service builds the frontmatter from the ticket, no agent).
- Output: `tq plan submit 42 plan.md`. The service validates the frontmatter. If it is invalid, the agent gets the error and corrects it. The planner writes decisions as notes (`tq note`).
- Gate: `planned → approved` by the user (`auto_approve_plans: false`).
- On approval, the service creates **all** subtasks as tickets in the tracker. An idea without a ticket becomes a ticket in the tracker of its repo. Then it creates the `prs` rows and the `deps` rows.

Plan format:
```markdown
---
prs:
  - { key: api, repo: api, model: sonnet }
  - { key: web, repo: web, depends_on: [api] }
subtasks:
  - key: rl-config
    title: Migrate rate-limit config
    blocked_by: []
    prs: [{ key: api, repo: api }]
---
## Spec
## PR api      (scope, files, acceptance criteria, test commands)
## PR web
## Subtask rl-config
```
`depends_on` between PRs only sets the **merge order**. Sizing rule: one task is at most 1–2 hours of focused human work. Anything larger becomes subtasks.

### 3. Implement (agent, one per task)
1. Claim (only `approved` and not blocked). Tracker gets `in_progress` and the assignee from the config.
2. One worktree per repo involved, `~/.tq/worktrees/<repo>/tq/<key>-<slug>`.
3. One session: the plan spec, the plan sections of this task, and the notes. Model from the plan or `models.implement`.
4. The agent commits locally and calls `tq task done 42`.
5. The service runs the repo `checks` (config, otherwise the test commands from the plan). If they are red, it resumes the same session with the shortened output, at most `check_retries` times, then `needs_user`.
6. Green: the service pushes and opens the PRs as **draft** with `Closes <ticket>`. Tracker gets `in_review`.

### 4. Watch (deterministic polling + agents per PR)
Watches only PRs from the `prs` table.

| Event | Reaction |
|---|---|
| CI red | Fix agent with the shortened job log |
| CI green and draft | Mark ready |
| Branch behind / conflict | The service rebases. Only on conflict does it start an agent. |
| New human comment (also from the user) | Fix agent. It replies with `tq pr reply`. Unclear comments get a question back. It never resolves threads. |
| Comment from the service itself, or from a bot not on `bot_allowlist` | Ignore |
| Approved + CI green + no open threads | Mark the PR mergeable |

- One fix agent per PR at a time. Events that arrive meanwhile are batched.
- Context: resume the implementation session while it exists and is small. Otherwise start a fresh session with the plan section, the diff, the problem and the notes.
- At most `fix_rounds_per_pr`, then `needs_user`.

### 5. Merge (deterministic, optional)
- Conditions: `automerge` (repo, otherwise the instance), CI green on the head SHA tq checked (`none` is pending for `ci_none_grace_s`, then a note; tq keeps polling. GitHub `startup_failure` is `infra`: re-run once, never a fix agent), `required_approvals`, no open threads, not blocked, up to date (otherwise rebase + CI), and the `depends_on` order.
- Every push records the new head SHA from local git, clears CI and sets a `mergeable` PR back to `ready`. Before the merge, tq reads the status again and sends the expected SHA to the platform.
- `merge_via: native` sets the VCS auto-merge flag. `service` makes tq merge itself. `merge_method` comes from the instance or repo.
- Without automerge the user merges, and the service detects it when it polls.
- After the merge: delete the branch, remove the worktree, and set the task to `done` if it is complete. Dependent tasks are unblocked, and their existing worktrees are rebased.

## 6. Agents

- Only `claude --bg`, with `--name`, `--model`, `--effort` and `--append-system-prompt` (task id + `tq` commands). The user works with them through `claude agents` / `claude attach`.
- **The agent interface is the `tq` CLI:** `tq plan submit`, `tq task done`, `tq note`, `tq pr reply`, `tq add --proposed --source agent:<id>`.
- An agent that has a question asks in its session. The service detects the waiting state and shows `needs_user`.
- Permissions are global (`agents.*`): `auto` mode (Claude Code's classifier; the live test showed that `acceptEdits` stops at nearly every chained shell command) + allowlist + denylist. **Agents never push**, and they have no API tokens: the service removes `*_TOKEN` and similar variables from their environment. **Known gap (live test):** `claude --bg` sessions run in Claude's background service and do not inherit this cleaned environment, and tools like `gh` use their own stored logins. Until this is solved, keep credentialed tools off the allowlist (see SPEC.md, Claude Code CLI facts). Claude Code's own sandbox (`agents.claude_settings.sandbox`) closes the Bash part of this gap. Claude Code's own sandbox (`agents.claude_settings.sandbox`) closes the Bash part of this gap.
- Liveness and recovery: the service matches `runs` against `claude agents --json`. When the daemon restarts, running sessions are adopted. A session that ended without `tq task done` gives a `failed` run, then a retry or `needs_user`.
- Usage limit (subscription): no new sessions when `max(session_pct, weekly_pct) >= limits.stop_new_sessions_at_pct` (90). Running sessions finish. Fallback: the service detects rate-limit errors and pauses globally. A run that hits the rate limit is resumed later. It does not count as a retry.
- Global pause/resume: `tq pause`, or the dashboard.

## 7. Git

- Every agent that writes works in its own `git worktree`. The user's main checkout is never touched.
- Operations on the shared `.git` (`fetch`, `worktree add/remove`, `push`) use a lock per repo.
- Branch: `tq/{key}-{slug}`.

## 8. Dashboard

A single page on `127.0.0.1` with no auth. It polls `/api/state`. It has no own logic and calls the same functions as the CLI.
- Board by state, with badges for blocked / needs_user / failed. Agents view (role, model, runtime, waiting, `claude attach <id>`). PRs (CI, review, mergeable). Task detail (plan, dependency graph, runs, notes, errors). Usage per step (`implement 3/5`) and subscription usage.
- Actions: input field (idea or ticket ref → `new`), accept/reject in the inbox, approve the plan, change priority, retry/cancel/pause per task, global pause.

## 9. Modules (deep modules)

| Module | Interface | Hides |
|---|---|---|
| `store` | `claim`, `transition`, `ready(step)`, `add_*` | Schema, migrations, state machine, blocked computation, recovery |
| `tracker` | `fetch`, `search`, `create`, `comment`, `emit(event)` | API variants, pagination, event mapping, transitions/labels |
| `vcs` | `find_pr`, `open_pr`, `status`, `ci_log`, `reply`, `mark_ready`, `merge` | REST differences, self-hosted, native auto-merge, bot filter |
| `git` | `worktree`, `push`, `rebase`, `remove` | Fetch, locks, cleanup, branch naming |
| `agents` | `start`, `status`, `resume`, `stop` | **Only place that knows the `claude` CLI**: flags, permissions, prompt + notes, env stripping |
| `usage` | `usage() → {session_pct, weekly_pct} \| None` | Reads `claude -p /usage`, cached for 5 minutes |
| `steps` | `sync`, `plan`, `implement`, `watch`, `merge` | Thin orchestration on top of the modules above |
| `cli`, `web` | `tq …`, dashboard | No own logic |

`platforms/` has one file per system. GitHub and GitLab implement `tracker` and `vcs`. Jira and Files implement only `tracker`. The registry is a dict `type → class`. Steps see only `Ticket`, `PR` and `PRStatus`.

## 10. Development and tests (TDD)

| Level | Tool | Scope |
|---|---|---|
| Backend unit | pytest | State machine, blocked, frontmatter, config resolution, event mapping, recovery |
| Frontend unit | `node --test` | Pure functions in `dashboard.js` (no build step) |
| Interface integration | pytest + respx; temporary git repos; fake `claude` script | Each platform (cloud/self-hosted, Jira cloud/DC), `git`, `agents` |
| Pipeline integration | pytest | Fake platform + fake agents, `new → merged`. Kill the daemon during a run, then recover. |
| E2E | Playwright (Python) | Browser: idea → inbox → approve plan → board shows progress |
| Live smoke | `pytest -m live` (manual) | Real test repos |

Stack: Python 3.12+, `sqlite3`, `asyncio`, `httpx`, `pyyaml`, a small HTTP server, one HTML file plus `dashboard.js`. Install with `uv tool install .`. Autostart is optional: a systemd user unit (`tq install-service`, `loginctl enable-linger`, on WSL2 `systemd=true` in `/etc/wsl.conf`). Without it, the user runs `tq serve` by hand.

## 11. Open questions

Settled in the live test: usage comes from `claude -p /usage`; `claude agents --json` shows waiting sessions
(`status: idle`/`waiting`). The rate-limit signal is the session transcript (`apiError: usage_limit_reached` + `resetsAt`). Still open: the context size of a session for the
decision between resume and a fresh session. Details: SPEC.md, Claude Code CLI facts.

## 12. Not included for now (YAGNI)

Dollar budgets, time windows, permission override per repo, launchd/Windows service, plugin system, separate repo memory (CLAUDE.md does that), dashboard user accounts, mirroring notes into tickets, stacked PRs, built-in producer scheduler, LLM dedup.
