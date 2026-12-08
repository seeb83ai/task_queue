# tq – Specification

Based on `CONCEPT.md` (the why and the behaviour). This document defines the **contracts**: layout, schema, states, CLI, agent interface, module interfaces, HTTP API, tests. Config reference: `src/tq/config.example.yaml`.

Development is TDD: every behaviour below starts with a failing test.

## 1. Project layout

```
pyproject.toml                 # package "tq", console script "tq", Python >= 3.12
src/tq/
  cli.py                       # argparse, no logic
  actions.py                   # user/agent actions shared by cli and web (add, accept, approve, ...)
  config.py                    # load + resolve (repo -> instance -> defaults)
  models.py                    # dataclasses: Ticket, PR, PRStatus, Comment, Plan
  store.py                     # SQLite: schema, migrations, state machine, claim, recovery
  plan.py                      # plan file parse + validate
  git.py                       # worktrees, push, rebase, per-repo lock
  agents.py                    # the only code that calls `claude`
  usage.py                     # usage() -> Usage | None
  steps/{sync,plan,implement,watch,merge}.py
  daemon.py                    # `tq serve`: asyncio loops + web server
  web.py                       # HTTP API + static files
  prompts/{plan,implement,fix_ci,fix_review,fix_rebase,repo_setup}.md
  platforms/__init__.py        # REGISTRY = {"github": GitHub, ...}
  platforms/{github,gitlab,jira,files,fake}.py
  static/{index.html,dashboard.js}
tests/{unit,integration,e2e}/  tests/js/  tests/bin/claude (fake claude)
```

Dependencies: `httpx`, `pyyaml`. Dev dependencies: `pytest`, `pytest-asyncio`, `respx`, `playwright`. The web server uses the stdlib (`http.server` in a thread) unless that proves too weak.

## 2. Paths and environment

| What | Default | Override |
|---|---|---|
| Config | `~/.config/tq/config.yaml` | `TQ_CONFIG` |
| DB | `service.db` | `TQ_DB` |
| Worktrees | `service.worktrees`; a session folder `<worktrees>/<session>/` holds one worktree per repo (`<session>/<repo>/`), so Claude Code trusts the session through its parent | – |
| Agent run id | – | `CLAUDE_CODE_SESSION_ID` (set by Claude Code in every agent shell; its first 8 characters = `runs.session_id`) |

## 3. Schema

```sql
CREATE TABLE tasks (
  id INTEGER PRIMARY KEY,
  parent_id INTEGER REFERENCES tasks(id),
  kind TEXT NOT NULL CHECK (kind IN ('epic','task')),
  title TEXT NOT NULL,
  body TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL,                 -- 'user' | 'agent:<run_id>' | 'producer:<name>' | 'dependency:<task_id>'
  instance TEXT,                        -- tracker instance; NULL = idea without ticket yet
  ext_ref TEXT,                         -- e.g. 'PROJ-123', 'group/api#42'
  repo TEXT,                            -- target repo hint for ideas / single-repo tickets
  priority TEXT NOT NULL DEFAULT 'P2' CHECK (priority IN ('P0','P1','P2','P3')),   -- new tasks without an explicit or tracker priority get `priority.default` (P2)
  state TEXT NOT NULL,
  attention TEXT,                       -- NULL or needs_user reason
  reassigned_to TEXT,                   -- foreign assignee seen at the last sync (reassign needs two syncs)
  tracker_priority TEXT,                -- tracker priority seen at the last sync; a change overrides priority
  paused INTEGER NOT NULL DEFAULT 0,
  plan_mode TEXT NOT NULL DEFAULT 'light' CHECK (plan_mode IN ('full','light','none')),
  plan_md TEXT,
  content_hash TEXT,
  error TEXT,                           -- last non-fatal error (e.g. tracker event failed)
  run_floor INTEGER NOT NULL DEFAULT 0,  -- runs.id at the last `tq retry`; limits.max_runs_per_task counts runs above it
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE (instance, ext_ref)
);
CREATE TABLE deps (task_id INTEGER NOT NULL REFERENCES tasks(id), blocked_by_id INTEGER NOT NULL REFERENCES tasks(id), dropped INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (task_id, blocked_by_id));
CREATE TABLE prs (
  id INTEGER PRIMARY KEY,
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  key TEXT NOT NULL, repo TEXT NOT NULL, branch TEXT,
  number INTEGER, url TEXT,
  state TEXT NOT NULL DEFAULT 'planned' CHECK (state IN ('planned','draft','ready','mergeable','merged','closed')),
  ci TEXT, review TEXT,
  depends_on TEXT NOT NULL DEFAULT '[]',   -- JSON list of sibling keys
  last_seen_comment TEXT,                  -- inclusive cursor for new comments; handled ones are deduped by id via runs.comment_ids
  fix_rounds INTEGER NOT NULL DEFAULT 0,
  head_sha TEXT,                           -- the commit that state and ci refer to
  head_sha_at TEXT,                        -- when head_sha became the head (starts the no-CI grace period)
  ci_rerun_at TEXT,                        -- when tq re-ran startup_failure CI for head_sha
  pushed_sha TEXT,                         -- head SHA of the last tq push; force-push lease
  rebases INTEGER NOT NULL DEFAULT 0,      -- rebases tq pushed: deterministic plus fix_rebase pushes
  rebase_agents INTEGER NOT NULL DEFAULT 0, -- fix_rebase runs started for the PR
  UNIQUE (task_id, key)
);
CREATE TABLE runs (
  id INTEGER PRIMARY KEY,
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  pr_id INTEGER REFERENCES prs(id),
  role TEXT NOT NULL,                      -- plan | implement | fix_ci | fix_review | fix_rebase | repo_setup
  session_id TEXT,                         -- short id (first 8 chars of the UUID)
  session_uuid TEXT,                       -- full session UUID; --resume takes it; NULL for runs from before this column or when the list call failed
  started_at TEXT NOT NULL, ended_at TEXT,
  result TEXT NOT NULL DEFAULT 'running' CHECK (result IN ('running','done','failed','rate_limited','stopped')),
                                           -- done = agent reported, service still has to act; stopped = handled by the service
  attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE notes (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id),
  run_id INTEGER REFERENCES runs(id), text TEXT NOT NULL, created_at TEXT NOT NULL,
  untrusted INTEGER NOT NULL DEFAULT 0);   -- 1: from an untrusted author; shown, never put in a prompt
CREATE TABLE posted_comments (instance TEXT NOT NULL, comment_id TEXT NOT NULL, PRIMARY KEY (instance, comment_id));
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);   -- schema_version, global pause, rate-limit pause until
CREATE TABLE failures (                  -- one failing item of a tick (common.guarded): backoff, then needs_user
  kind TEXT NOT NULL, item_id TEXT NOT NULL, task_id INTEGER REFERENCES tasks(id),
  count INTEGER NOT NULL, next_at TEXT NOT NULL, error TEXT NOT NULL,
  PRIMARY KEY (kind, item_id)
);
```

Rules:
- `PRAGMA journal_mode=WAL; foreign_keys=ON; busy_timeout=5000`.
- At most one run with `result='running'` per task (role implement/plan) and per PR (fix roles). `store.claim` enforces this inside `BEGIN IMMEDIATE`.
- Migrations: a list of SQL scripts, numbered by `meta.schema_version`.

## 4. State machine

States: `proposed, rejected, new, planning, planned, approving, approved, implementing, in_review, mergeable, done, cancelled, failed`.

| From | To | Trigger |
|---|---|---|
| – | `proposed` | `tq add --proposed`, implicit dependency, agent proposal |
| – | `new` | `tq add` (user), dashboard input, tracker import filter |
| `proposed` | `new` / `rejected` | `tq accept` / `tq reject` |
| `new` | `planning` | plan step claims (`plan_mode` full/light) |
| `new` | `planned` | plan step builds the plan itself (`plan_mode` none) |
| `planning` | `planned` | `tq plan submit` with a valid plan |
| `planned` | `approving` | `tq approve`, or `auto_approve_plans` (claim) |
| `approving` | `approved` | all tickets created, deps written |
| `planned` | `new` | `tq replan [--reason]` (the reason becomes a note) |
| `approved` | `implementing` | implement step claims (not blocked, not paused) |
| `approved` | `done` | container task without own PRs: all subtasks done |
| `implementing` | `in_review` | checks green, all PRs pushed and opened |
| `in_review` | `mergeable` | every PR of the task is `mergeable` or `merged` |
| `in_review`/`mergeable` | `done` | every PR `merged` and every subtask `done` |
| `planning` | `new` | recovery: plan run lost |
| `implementing` | `approved` | recovery: implement run lost |
| `mergeable` | `in_review` | approval or green CI lost (new push, dismissed review) |
| any non-terminal | `cancelled` | `tq cancel`, ticket closed/reassigned (reassigned: seen at two consecutive syncs, at most 3 per tick) |
| any non-terminal | `failed` | unrecoverable error (reason in `error`) |

- `store.transition(task, to)` raises an error on any transition that is not in the table. This table is the unit test.
- **blocked** is derived: there is a dep (not `dropped`) whose `blocked_by` task is not `done`. Implement does not claim a blocked task, and merge does not merge one. When the blocker is `cancelled`, `rejected` or `failed`, merge sets an attention `blocker <state>: task <id>; ...` on the dependent. `tq unblock <id>` sets `dropped=1` on those deps (the row stays, so sync does not re-add it).
- **attention** is set and cleared independently of `state`. While `attention` is set, no step claims the task.
- **epic** state is derived: `cancelled` if all children are `cancelled` or `rejected`; else the lowest open child state in lifecycle order; else `done` if all remaining children are done; else `failed`. Sync and merge both emit the tracker `done` event.
- Tracker events are emitted on: `new` (import), `implementing` → `in_progress`, `in_review`, blocked flag set → `blocked`, `done`. If emit fails, the error goes into `tasks.error` and the transition still happens.

## 5. Plan file

```markdown
---
prs:                                  # PRs of this task (may be empty if only subtasks)
  - key: api                          # [a-z0-9-]+, unique in the task
    repo: api                         # must exist in config.repos
    model: sonnet                     # optional, overrides models.implement
    depends_on: []                    # keys of PRs in this task; merge order only
subtasks:                             # optional
  - key: rl-config
    title: Migrate rate-limit config
    blocked_by: []                    # sibling subtask keys or ext refs ("PROJ-99")
    prs: [{ key: api, repo: api }]
---
## Spec
...
## PR api
...
## Subtask rl-config
...
```

Validation in `plan.parse(text, repos) -> Plan`: YAML frontmatter, unique keys, known repos, known `model` (opus, sonnet, haiku), correct value types, `depends_on` and `blocked_by` resolve, no cycles, and there is a `## PR <key>` section for each PR and a `## Subtask <key>` section for each subtask. On an error it raises `PlanError` with all problems listed, so the agent can fix them in one go.

On approve (`actions.approve`), in three steps:
1. Claim, in one short `BEGIN IMMEDIATE` without network calls: re-read the task; if it is `planned`, set it to `approving` and insert its `prs` rows, the subtask rows (`approving`, no `ext_ref`, each with its own section as its `plan_md`) with their `prs` rows, and the deps between sibling subtasks.
2. Tickets, outside any transaction: create the ticket for an idea that has no ticket (tracker of the first PR's repo instance), then each subtask ticket that has no `ext_ref` yet. Each ref is written right after its ticket exists. Import unknown external blockers (`proposed`). Comment the plan on the ticket.
3. Finish, in one short `BEGIN IMMEDIATE`: insert the deps on external blockers and set the task and its subtasks to `approved`.

If step 2 or 3 fails, the task stays `approving` with `error` set; created tickets keep their refs. `tq approve` on such a task resumes: it creates only the missing tickets. While a task is `approving` with no `error`, approve refuses it, sync imports nothing from its instance, and the sync refresh skips it. A crash (kill) in step 2 leaves it in that state: `tq cancel` is the escape; it also cancels the `approving` subtasks.

`plan_mode: none`: the service builds `prs: [{key: main, repo: <task.repo>}]` and the body as `## Spec` / `## PR main`.

## 6. CLI

User commands:
```
tq init                                   # write config from example if missing, create DB
tq serve                                  # daemon
tq add <text|ref|url> [--repo R] [--priority P] [--plan full|light|none] [--parent ID]
                      [--proposed --source S]
tq list [--state S] [--json]
tq show <id> [--json]
tq accept|reject|approve|retry|unblock|cancel <id>
tq replan <id> [--reason TEXT]
tq priority <id> <P0..P3>
tq pause [<id>] | tq resume [<id>]        # without id: global
tq repo add <path> [--no-agent] [--yes --trust-checks] | tq repo list
# proposed checks are always shown and need an explicit `y`; commands outside the runner allowlist or with substitution/control characters are flagged, and `--yes --trust-checks` drops them
tq dashboard                              # prints the dashboard login link (user command)
tq install-service                        # writes systemd user unit, prints enable commands
```

An agent holds no tokens, so `tq add <ref>` there works only for instances without a token (`files`); for a token-backed instance it exits 1 with `<X> is not set`. In agent context (the first 8 characters of `CLAUDE_CODE_SESSION_ID` match `runs.session_id` of a run) these commands exit 1, except `add` and `list`/`show`/`repo list`. `tq add` there always makes a `proposed` task with source `agent:<run_id>`. It exits 1 when the text has no description line after line 1 (a single-line ticket ref is allowed).

Agent commands (the session id identifies the run, the task and the PR, so no ids are needed; the newest run with that `session_id` wins):
```
tq plan submit <file>                     # validate + store, planning -> planned; prints errors, exit 1
tq done                                   # run finished its job
tq note <text>                            # note on the run's task
tq pr reply <comment_id> <text>           # step 4: queue reply, service posts it; id must be one of the comments given to this run
tq add <text> --proposed                  # source = agent:<run_id> automatically
```

Ref formats for `tq add`: `PROJ-123` (Jira, the project key must be configured), `owner/repo#42` (GitHub/GitLab, the instance comes from `config.repos` or `--repo`), a full issue URL (instance matched by host), `file:<name>`. Anything else is free text, so an idea. Exit codes: 0 ok, 1 validation error, 2 not found.

## 7. Module interfaces

```python
# models.py
@dataclass class Ticket:  ref: str; instance: str; title: str; body: str; status: str
                          priority: str | None; assignee: str | None; url: str
                          parent: str | None; children: list[str]; blocked_by: list[str]
                          closed: bool; author: str | None; content_hash: str
@dataclass class Comment: id: str; author: str; is_bot: bool; body: str; path: str | None; line: int | None
@dataclass class PRStatus: state: Literal["open","merged","closed"]; draft: bool
                          ci: Literal["none","pending","green","red","infra"]; approvals: int
                          changes_requested: bool; open_threads: int; behind: bool; conflict: bool
                          new_comments: list[Comment]; sha: str | None   # head commit

# platforms: Tracker (GitHub, GitLab, Jira, Files, Fake)
class Tracker(Protocol):
    def fetch(self, ref: str) -> Ticket
    def search(self) -> list[str]                       # configured import filter
    def create(self, title: str, body: str, parent: str | None) -> str
    def comment(self, ref: str, text: str) -> None
    def emit(self, ref: str, event: str) -> None        # new|in_progress|in_review|blocked|done, mapping from config

# platforms: Vcs (GitHub, GitLab, Fake)
class Vcs(Protocol):
    def find_pr(self, repo, branch) -> tuple[int, str] | None   # open PR of the branch
    def open_pr(self, repo, branch, base, title, body, draft=True) -> tuple[int, str]
    def close_pr(self, repo, number) -> None
    def status(self, repo, number, since_comment: str | None) -> PRStatus   # since_comment is inclusive (created_at >= since)
    def ci_log(self, repo, number, max_lines=200) -> str            # failed jobs only, tail
    def rerun_ci(self, repo, sha) -> int                             # GitHub/Fake only: re-run startup_failure workflow runs; GitLab never returns infra
    def reply(self, repo, number, comment_id, text) -> str          # returns posted comment id
    def mark_ready(self, repo, number) -> None
    def merge(self, repo, number, method, native: bool, sha: str) -> bool   # the platform refuses if the head is not sha

# git.py
def worktree(repo: Repo, branch: str, base: str | None = None, detached=False) -> Path
def push(path: Path) -> None                     # --force-with-lease only on own tq/ branches
def rebase(path: Path, onto: str) -> bool        # False = conflict, left in progress for an agent
def remove(path: Path, delete_branch=False) -> None

# agents.py
def start(role: str, run_id: int, cwd: Path, add_dirs: list[Path], name: str, prompt: str, model: str, effort: str, resume: str | None = None) -> tuple[str, str | None]   # returns (short id, session UUID | None); resume is the full UUID and stops the old session first
def status(session_id: str) -> Literal["running","waiting","exited","unknown"]   # waiting = turn ended, session idle
def stop(session_id: str) -> None
def list_sessions() -> dict[str, str]           # session_id -> status, from `claude agents --json`

# usage.py
@dataclass class Usage: session_pct: float; weekly_pct: float
def usage() -> Usage | None
```

`agents.start` builds: `claude --bg --model M --effort E --permission-mode P --restricted --strict-mcp-config --tools Bash,Read,Edit,Write,Glob,Grep,Task,WebSearch [--resume ID] --allowed-tools a,b --disallowed-tools c --add-dir D ... [--settings JSON] -n NAME PROMPT`. The prompt comes last, after the single-value `-n`, so a variadic flag cannot swallow it. Prompts over `MAX_ARG` bytes go into `.tq-prompt-<run>.md` in the session folder, and argv carries a short pointer. Session states: see [Claude Code CLI facts](#claude-code-cli-facts), with `cwd` set and the environment cleaned (defense in depth: this has no effect on `--bg` sessions, see [Environment of background sessions](#environment-of-background-sessions); tq blanks the names below in the session through `--settings` `env`, passed on every start and resume): it removes every variable named in `instances.*.token_env` / `user_env` and every `*_TOKEN`, `*_SECRET`, `*_KEY`, `*_PASSWORD`, `*_PAT`, `*_CREDENTIALS` (`ANTHROPIC_*` and `CLAUDE_*` stay), and adds `TQ_DB`, `TQ_CONFIG`.

## 8. Prompts

The templates in `prompts/` are filled with the task id, the ticket ref and url, the plan sections, the notes (chronological), the worktree paths and the `tq` commands the role may use. Fixed rules in every run prompt (plan, implement, fix_ci, fix_review, fix_rebase): work only in the given worktrees, commit and never push, call `tq done` at the end, write decisions with `tq note`, and send improvement ideas outside the scope with `tq add --proposed`: line 1 a short title (max 80 characters), a blank line, then 1-3 sentences for a human reader (WHY, then WHAT). The CLI rejects an agent proposal without a description line. `repo_setup` is a one-off read-only ask (`claude -p` with Read, Glob, Grep) and has none of these rules.

- `plan`: research first (code, CLAUDE.md, ticket, linked tickets, notes), then ask only unresolved questions. `full` uses the grill-me approach. Produce the plan file in the format of §5 and run `tq plan submit` until it is valid. Sizing rule: 1–2 hours per task, otherwise subtasks.
- `implement`: implement the plan sections of this task in all worktrees, TDD, and run the checks before `tq done`.
- `fix_ci` / `fix_rebase` / `fix_review`: the narrow problem (log tail / conflict / comments), the PR's plan section and the diff. For review comments: change the code or reply with a question using `tq pr reply`. Never resolve threads.

## 9. Steps (daemon loops)

Each loop runs one tick every few seconds (sync/watch: every `poll_interval_s`). A tick does not start a new session when `meta.paused` is set, when rate-limit pause is active, when `usage()` is at or above `stop_new_sessions_at_pct`, when `usage()` is unknown (unless `limits.on_unknown_usage: allow`), or when `limits.max_runs_per_day` runs started in the last 24 h. The check uses usage that is at most 60 s old and runs before each single start, so one tick cannot overshoot a cap. A task with `limits.max_runs_per_task` runs that got a session since its last `tq retry` (`tasks.run_floor`) gets attention and starts no more runs. The plan step claims no `new` task while `limits.max_open_tasks` tasks are in `planning` … `mergeable`. Resumes of an existing run (check retry, plan resume, rate-limit resume) do not count.

- **sync**: import `search()` results as `new`. A ticket whose author (`Ticket.author`; Jira: `creator`) is not trusted is imported as `proposed`, with a note; this applies to every import except the user's own `tq add <ref>`. Trusted authors of an instance: the token owner (`me()`) plus `trusted_authors`. A ticket whose title or body was last edited by an untrusted user (`Ticket.editors`: last title and last body editor after creation; Jira `expand=changelog`, GitLab system notes, GitHub GraphQL `editor` and last rename actor; none for files) is imported as `proposed` too; on refresh such an edit is not applied: it becomes an untrusted note and attention (retry = ignore; a trusted user editing the ticket takes it over). Ticket comments become notes; a comment from an untrusted author becomes a note with `untrusted=1`, which the dashboard shows and no prompt gets. For each open imported task, `fetch` once per state it enters (and on every tick while a reassignment awaits its second look) and apply the change table of CONCEPT §5.0. Children of an epic or ticket are imported. Unknown `blocked_by` tickets are imported as `proposed` (`source=dependency:<id>`).
- **plan**: claim `new` tasks (not epics) up to `limits.plan`. Create a detached worktree on `origin/<default>` for each repo involved (task.repo, otherwise all repos of the instance, using `add_dirs`). Start the `plan` session. When a run ends without a valid submit: retry once, then `needs_user`.
- **implement**: claim `approved` tasks that are not blocked, up to `limits.implement`. Emit `in_progress`. Create worktrees on `tq/{key}-{slug}`. Start the `implement` session. On `tq done`: run the repo checks in each worktree (`stdin` from `/dev/null`, cleaned environment with the same filter but no `ANTHROPIC_`/`CLAUDE_` exception, `workflow.check_timeout` seconds per command; a timeout kills the process group and counts as a red check). Each check runs under `bwrap --dev-bind / / --unshare-pid --proc /proc --die-with-parent` (`workflow.check_sandbox`, default true), plus `--unshare-net` when the repo sets `check_network: false` (default true); that option with `check_sandbox: false` is a config error; the probe then includes `--unshare-net`. Hidden: credential paths (`config.CREDENTIAL_PATHS`), the tq config dir, the DB files, `/tmp`, `$XDG_RUNTIME_DIR` and `workflow.check_hide` (tmpfs over directories, `/dev/null` over files; missing paths skipped). Then the worktree and the main clone are bound back read-write. `tq serve` runs a `bwrap ... true` probe and exits `EXIT_INVALID` if it fails while a repo has checks; `check_sandbox: false` opts out. If they are red, resume with the tail (≤ 200 lines) up to `check_retries`. If they are green, push, reuse the open PR of the branch (`find_pr`) or run `open_pr(draft=workflow.pr_draft_until_ci_green)` (default true; false → row state `ready`) with `Closes <ref>` (a crash after `open_pr` must not open a second PR or fail on the platform's duplicate error), then `in_review`. A failed check gate or resume of one run (e.g. `claude stop` fails) backs off that run (`common.guarded`, kind `finish`) and leaves it `done`; the other runs of the tick go on.
- **watch**: for each PR in `draft|ready|mergeable`, for tasks in `in_review`/`mergeable`, call `status()` and record `merged`/`closed`; the other events of the table apply only to tasks without attention and not paused. `poll` checks the task again after it has stored merged/closed, a new head and CI: a task that has attention or is paused (for example set by another PR of the task in the same tick, or when sync polls) gets no fix, rebase, state change or new attention. A fix round counts when the agent starts. A fix run resumes the newest listed implement/fix session of the task only when its context is at most `agents.resume_max_tokens` (default 100000; `0` = always fresh; unknown size: resume); otherwise it starts fresh. Then apply the event table of CONCEPT §5.4. Comments are filtered: ids in `posted_comments`, bots that are not in `bot_allowlist`, and humans that are not trusted authors (token owner plus `trusted_authors`). A filtered human comment becomes an untrusted note once. Tracker, PR and CI text in prompts is wrapped in an `<untrusted-input note="…">` block (`common.untrusted`). A fix run needs a free `limits.review` slot. Events are batched per PR. The service stores the ids of the comments in a `fix_review` prompt in `runs.comment_ids`; `tq pr reply` accepts only those ids (other runs cannot reply). `tq pr reply` entries are posted by the service and recorded in `posted_comments`. PRs are polled in merge-queue order (`tasks.priority, tasks.id, prs.id`). In automerge repos tq also checks "behind" with local git (after a fetch, `origin/<default_branch>` must be an ancestor of `origin/<branch>`), because GitHub reports `behind` only when up-to-date branches are required. At most one `fix_rebase` agent runs per repo: another conflicted PR of the repo (or one without a free slot) aborts the rebase and waits, without using a fix round; the next poll rebases it again.
- **merge**: a merge queue per repo in merge-queue order, `depends_on` on top. For each `mergeable` PR whose conditions hold (CONCEPT §5.5): `merge(native=merge_via=='native')`. At most one merge (or native merge request) per repo per tick, and none while a native merge request of the repo is pending. Only an up-to-date PR merges (the same local git check); otherwise it goes back to `ready` and the watcher rebases it. A PR waits while an earlier PR of the repo has a running `fix_rebase` agent. Merges done by hand are detected by watch. PRs of cancelled tasks get the same cleanup, and an unmerged PR is closed on the platform. After a merge: remove the worktree, delete the branch, check whether the task is `done`, and check whether dependents are unblocked (rebase their existing worktrees).

**Recovery** at daemon start: for every `running` run, `agents.status(session_id)`. If it is `running` or `waiting`, adopt the run. If it is `exited` or `unknown`, count a miss; after `MAX_MISSES` (5) consecutive misses (watch calls, not seconds) with `tq done` never called, mark it `failed` (the retry rules apply) and run `claude stop` on its session. A `running` or `waiting` session resets the count. A run without a session is a failed start (synchronous or zombie) and follows the transient rules below; a failed fix start gives back its fix round. A task in `planning`/`implementing` without a running run returns to the claimable state of its step.

**Failure recovery** (`recovery.py`, `health.py`, `steps/triage.py`). Every failure gets a class; the user sees only decisions.
- **Transient** (`start_failed`, `agent_exited`, `no_session`): `recovery.fail` sets `tasks.cause`, `attempts` and `retry_at` (backoff `recovery.backoff_min`, default 1, 5, 30 min) and leaves `attention` empty. The claim queries of plan and implement and the PR watcher skip a task with `retry_at` in the future. A fourth failure with the same cause (`recovery.retries`, default 3) sets `attention` with "(tried 3x)". A different cause starts the count again. A task that reaches `planned`, `in_review`, `mergeable` or `done` resets cause, attempts and `retry_at` and clears the `error` that recovery wrote. `tq retry` resets them too.
- **Environment** (`env_sandbox`, `env_auth`, `env_token`, `env_network`): `recovery.classify` matches the error text of a failed start or a guarded step (`ENV_PATTERNS`). The match sets the meta key `env_hold` (cause list, reason, runs). `start_blocker` returns `environment: <reason>` while it is set, so no new agent starts; no try is counted. The `health` step (every 60 s) runs the check of each cause (`health.check`: the claude probe for sandbox and login, the token variables, a TCP connect to the instance hosts) and ends the hold when all pass. It then resumes the runs that waited on it with a message. An idle agent session (status `waiting`) is probed at most every 10 minutes (`health.on_waiting`): a failed probe sets the hold, so a sandbox that cannot start is found without an error text. `tq serve` clears an old hold and sets a new one when its start probe fails; it does not exit.
- **Decision**: push rejected, no CI, fix rounds used, checks failed, a PR closed by hand, and the like set `attention` at once.
- **Triage**: when the tries of a transient cause are used up, one triage agent runs (role `triage`, tools `Bash,Read,Glob,Grep`, one per episode since the last `tq retry`, `limits.triage` at a time, default 1). It reports with `tq diagnose <verdict> "<text>"`: `retry` (clears attention, one more round of tries), `env_*` (sets the hold) or `decision` (attention `needs you: <text>`). A run that goes idle or runs 15 minutes without a verdict fails and the attention stays. The agent may also file `tq add --proposed` defects for tq.
- **Dashboard**: a task in backoff shows `retrying n/3 at HH:MM: <cause>`; the hold shows as the reason for "no new sessions".

**Rate limit**: a session goes `waiting` (first time only) or `exited` without `tq done`, and the last `type: "assistant"` line of its transcript is a rate-limit error ([Rate limit signal](#rate-limit-signal)). Then the run gets `rate_limited` and `meta.rate_limited_until` is set to the `resetsAt` of that line (now + 15 min when it has none). An existing later `rate_limited_until` is kept. A `waiting` attention of the task is cleared. A rate-limited run is not a failure: no `failed`, no state change, no `needs_user`. Without that line, a stopped session is waiting for the user, also at 100 % usage. Until `rate_limited_until`, no session starts (start check after `paused`).
The `rate-limit` loop runs first in each daemon round, so resumes go before new claims. It takes the rate-limited runs of tasks that are not terminal, not paused and without attention, oldest first. It stops when a start is blocked; usage under `stop_new_sessions_at_pct` means the limit has reset. It resumes the session of the run with the message "You stopped at a rate limit. Continue where you stopped; run tq done when you are finished." The run row is reused (`running`, new session id), so a resume does not count against `max_runs_per_day` or `max_runs_per_task`. A failed resume leaves the run `rate_limited` and backs off. Cancel stops rate-limited runs; plan cleanup keeps their worktrees; a PR with a rate-limited fix run gets no second fix run.

## 10. HTTP API

`127.0.0.1:<port>`, JSON. A login cookie plus four guards block cross-site, DNS-rebinding and same-host (repo check) requests.
"Loopback" means `localhost`, `127.0.0.0/8` or `::1`.

1. **Loopback-only bind.** A non-loopback `service.dashboard.host` refuses to start: `tq serve` prints that you must bind to 127.0.0.1 and use an SSH tunnel, then exits with code 1.
2. **Host.** Every request needs a `Host` header whose hostname is loopback (the port is ignored). Else 403 `{"error": "forbidden"}`.
2b. **Login cookie.** Every request except `GET /?key=` needs the cookie `tq_<port>` equal to `meta.web_token` (compared in constant time; a malformed `Cookie` header counts as missing). Else 403 `{"error": "forbidden: open the link from `tq dashboard`"}`. Repo checks share the daemon's loopback but cannot read the DB, so they cannot get the value. `tq dashboard` prints `http://<host>:<port>/?key=<web_token>`; `tq serve` does not print it (the journal is readable from a check). The cookie name has the port because browsers share cookies across ports of `127.0.0.1`.
3. **POST.** Every POST needs `Content-Type: application/json` (a `charset` parameter is allowed), no `Origin` or a loopback `Origin` (`null` is foreign), and `X-TQ-Token` equal to the per-process token. Else 403 `{"error": "forbidden"}`, before the body is read.
4. **Token.** `web.token(db)` makes a random token once and keeps it in `meta.web_token`, so it survives restarts. `GET /` puts it into `<meta name="tq-token">`; `dashboard.js` sends it as `X-TQ-Token`.

| Method | Path | Body / result |
|---|---|---|
| GET | `/?key=<web_token>` | login: 303 to `/` with `Set-Cookie: tq_<port>=<token>; HttpOnly; SameSite=Strict; Path=/`; a wrong or empty key is 403 |
| GET | `/` | `index.html` with the token (cookie needed) |
| GET | `/dashboard.js` | static |
| GET | `/api/state` | `{tasks, prs, runs (running, rate_limited), rate_limited_until, limits: {step: [used, max]} (running runs only) plus `"runs/24 h": [runs started in 24 h, max_runs_per_day]`, usage, paused, repos (configured repo names)}` |
| GET | `/api/tasks/{id}` | task + plan + deps + prs + runs + notes |
| POST | `/api/tasks` | `{input, repo?, priority?, plan_mode?}` → same as `tq add` |
| POST | `/api/tasks/{id}/{action}` | action ∈ accept, reject, approve, replan, retry, unblock, cancel, pause, resume; `priority` with `{priority}` |
| POST | `/api/pause`, `/api/resume` | global |

Errors: 400 with `{error}` for an invalid transition or validation error, 403 when a guard fails, 404 for an unknown id.

## 11. Dashboard

- `dashboard.js` exports pure functions (`columns(state)`, `badges(task)`, `limitsText(state)`, `attachCommand(run)`, `filter(tasks, query)`) plus one `init()` that wires the DOM. `index.html` is markup plus CSS only. The page polls `/api/state` every 3 s.
- Views: board (columns = states; badges blocked / needs_user / failed / paused), agents (also rate-limited runs, with `rate_limited_until`), PRs, task detail (plan rendered as text, deps as a list, runs, notes), header (limits, daily run cap, usage, global pause).
- Actions as listed in §10. Input field on top.

## 12. Tests (definition of done for every issue)

- **Unit** (`tests/unit`, pytest): pure logic, no network, no `claude`, temporary SQLite.
- **JS unit** (`tests/js`, `node --test`): `dashboard.js` functions.
- **Integration** (`tests/integration`): platform modules against `respx` fixtures (GitHub, GitLab cloud and self-hosted base URL, Jira cloud and DC); `git` against temporary bare + clone repos; `agents` against `tests/bin/claude` (a fake that follows scripted behaviour, e.g. writes a file, commits, calls `tq done`, waits, or exits without done).
- **Pipeline** (`tests/integration/test_pipeline.py`): fake platform + fake claude, `tq add` → `done` with automerge. Kill the daemon during implement, restart it, and the run is recovered.
- **E2E** (`tests/e2e`, Playwright): `tq serve` with the fake platform. Input an idea → accept → approve the plan → the board reaches `in_review`.
- **Live** (`-m live`, skipped by default): real test repos.

An issue is done when its tests are written first, they pass, and `pytest` + `node --test` are green.

## Claude Code CLI facts

Measured with Claude Code v2.1.337 on a Pro subscription (December 2026). `src/tq/agents.py` and `src/tq/usage.py`
are the only modules that depend on them.

### Starting a background session
`claude --bg -n NAME --model M "prompt"` prints:
```
Starting background service…
backgrounded · 270c0c03 · tq-probe
  claude agents             list sessions
  ...
```
The short id is on the line `backgrounded · <id> · <name>`. `attach`, `logs`, `stop` and `rm` take that id. `--resume` takes the full UUID, not the short id (see [Resume and liveness](#resume-and-liveness)).

### Workspace trust
`claude --bg` refuses an untrusted directory:
`Workspace not trusted. Run \`claude\` in <dir> once and accept the trust prompt, then retry.`
Trust is inherited by plain subdirectories, **but not by a git worktree inside a trusted folder**: a worktree is its own git root, and the trust lookup stops there . So every session starts in a plain session folder `~/.tq/worktrees/<session>/` that contains the worktrees (`<session>/<repo>/`). **Setup step:** run `claude` once in `~/.tq/worktrees` and accept the prompt. `tq init` prints this hint. A start that fails this way sets `needs_user`.

### Session list: `claude agents --json --all`
```json
{"pid": 7333, "id": "270c0c03", "cwd": "...", "kind": "background", "startedAt": 1796592465309,
 "sessionId": "270c0c03-02ea-...", "name": "tq-probe", "status": "idle", "state": "done"}
```
| Observed | Meaning | `agents.status` |
|---|---|---|
| `status: busy` | the agent is working | `running` |
| `status: idle` | the turn ended, and the session waits for input | `waiting` |
| no `status` (after `claude stop` or exit) | no live process | `exited` (tq waits `MAX_MISSES` before it treats the session as ended) |
| id not listed | unknown or removed | `unknown` |

Also seen: `state` (`working`/`done`/`blocked`) and `waitingFor` (e.g. `"permission prompt"`). No value of either shows a rate limit.

A non-zero exit or an empty list `[]` means the background service does not answer. `list_sessions` raises `AgentError` and tq skips the watch for that tick.

**Rule for tq:** a session that is `waiting` while its run has not called `tq done` / `tq plan submit` is waiting for the user (a question, or the agent stopped early). The service shows `needs_user` and does not count it as a failure. After `tq done`, the service runs `claude stop <id>`, then `claude rm <id>` unless `agents.remove_finished` is `false`. `rm` only drops the session from `claude agents`; the conversation stays, and tq resumes it by `runs.session_uuid`, so a removed session does not need to be listed.

### Logs
`claude logs <id>` returns raw terminal output with ANSI codes. It is not useful for machine reading.

### One-off structured answers
`claude -p --output-format json --json-schema '<schema>' "prompt"` prints one JSON object; the answer is in
`structured_output`, errors set `is_error`. Used by `tq repo add` (read-only tools only). The model tends to add
explanations inside string values unless the prompt forbids it.

### Environment of background sessions
`claude --bg` hands the session to Claude's background service. The session does **not** get the environment
of the process that ran `claude --bg`. Consequences:
- `TQ_RUN_ID` never reached the agents; `tq plan submit` failed. A `.tq-run` file in the session folder also failed:
  two fix runs of one multi-repo task share that folder, so the second run overwrote the first run's id.
  Fix: an agent `tq` call finds its run by `CLAUDE_CODE_SESSION_ID[:8]` = `runs.session_id`, newest run first
  (measured: `claude --bg --resume` of a stopped session keeps the short id, so the implement run and a fix run that resumes it share `session_id`; the newest run wins). An id that matches no run (the user's own
  interactive session) is not agent context. Measured on Claude Code 2.1.337:
  - every agent shell, subagents included, has `CLAUDE_CODE_SESSION_ID` (full UUID); its first 8 characters are
    the short id that `claude --bg` prints;
  - after `cd` through a symlink the next Bash call starts in the resolved path, so per-run folders with
    symlinked worktrees cannot carry a run id either.
  - Race: tq stores `runs.session_id` after `claude --bg` returns; an agent that calls `tq` before that gets
    "not in a tq session" and can retry. In that window the user-command gate is also open (accepted: the window
    is the session's boot time).
  - Limits: an agent under the same uid can still set `CLAUDE_CODE_SESSION_ID` or open the DB. The goal is only
    that one agent's `tq done` never finishes another run by accident.
- **Removing tokens from the launcher's environment has no effect**: agents see the background service's
  environment. An `env` block in `--settings` does reach the session, and an empty value overrides the service's
  value. Measured 2026-12-07, Claude Code 2.1.339: `--settings '{"env":{"USER":"","LOGNAME":""}}'` gives the session's
  Bash `USER=` and `LOGNAME=` (set, empty). tq's `platforms.token()` treats an empty value as not set, and `gh` treats
  an empty `GH_TOKEN`/`GITHUB_TOKEN` as unset. So tq blanks its own names through `--settings` `env` (see "Rules tq
  applies"): every `instances.*.*_env` value plus `GITHUB_TOKEN`, `GH_TOKEN`, `GITLAB_TOKEN`, `JIRA_TOKEN`. It does
  not blank the generic `*_TOKEN`/`*_KEY`/`*_CREDENTIALS` pattern of `clean_env`: the settings env also reaches
  Claude Code's own process, and blanking `AWS_SECRET_ACCESS_KEY` or `GOOGLE_APPLICATION_CREDENTIALS` would break
  Bedrock/Vertex auth. `ANTHROPIC_*` and `CLAUDE_*` are never blanked.
  `gh` also uses its own stored login (`~/.config/gh/hosts.yml`), so an agent allowed to run `gh` can act on
  GitHub.
- **Decided model:** wrapping the launcher in bwrap or a container isolates nothing, because the session runs in
  the background service. Claude Code's own sandbox does isolate: it wraps each Bash call inside the session
  process (see "Claude sandbox" below). So:
  - The default allowlist is minimal (read-only git, `git add`/`commit`, `tq`). In `auto` mode, unlisted commands
    still go to the classifier, so this costs classifier calls, not function. tq runs the repo checks itself.
  - **The sandbox is mandatory.** `tq serve` (exit 1) and `agents.start` (`AgentError`) refuse when neither
    `agents.claude_settings.sandbox.enabled` nor `agents.sandbox: true` is set (`agents.isolation_error`). The
    shipped config turns the Claude sandbox on. The operator sets `agents.sandbox: true` only after isolating tq and
    the background service (container or separate user without `~/.config/tq`, `~/.ssh`, `gh` login). tq does not
    verify it.
  - The old allowlist check (refuse `uv`, `npm`, `git rebase`, ... entries) is gone: it only ran without a sandbox,
    and that case no longer starts agents.
  - `config.load()` refuses `sandbox.network.allowedDomains` entries that cover a host where an instance token works:
    the host of each instance `url` (GitHub default `api.github.com`; `type: files` skipped), plus `<x>` for an
    `api.<x>` host (git over https). An entry `d` is refused when `d == "*"`, `d == host`, or `d = *.<suffix>`
    matches the host or a subdomain. One error lists every bad entry.
  - Every session runs in restricted mode (see "Restricted mode" below), which closes the non-Bash paths.

### Claude sandbox

Measured on Claude Code 2.1.337 (WSL2, bwrap 0.11.1, socat 1.8.1):
- `--settings` reaches `claude --bg` sessions, as a JSON string and as a file path.
- Without `socat`, `sandbox.enabled: true` **fails open**: Bash runs unsandboxed. The warning shows only in `claude logs`.
- `sandbox.failIfUnavailable: true` fails closed. `claude --bg` still exits 0 and prints `backgrounded · <id>`.
  `claude agents` lists the session with a `pid` and `status: idle`, which tq reads as `waiting` → `needs_user`
  with no visible reason. `claude logs` shows "Refusing to start without a working sandbox".
- With socat installed the sandbox is enforced (Bash runs in its own mount namespace):
  - default: writes only in the cwd (session folder) and `/tmp`; reads everywhere (`~/.config/gh/hosts.yml`,
    `~/.ssh`, `~/.config/tq/env`, `~/.claude/.credentials.json`); network blocked (the proxy answers 403).
  - `filesystem.denyRead` hides paths: a denied folder shows up empty, a denied file cannot be read.
  - `network.allowedDomains` opens only the listed hosts.
  - `filesystem.allowWrite` on a path that does not exist yet does not allow creating it. SQLite creates
    `-wal`/`-shm` on demand, so tq allows the DB's **folder**.
  - Paths under `~/.claude` stay read-only even when listed in `allowWrite`.
  - `git commit` in a worktree needs `allowWrite` on the main repo's `.git`: the worktree's gitdir is
    `<repo>/.git/worktrees/<name>`, outside the session folder.
  - Seen once, not reproduced: bwrap failed setup ("Can't get type of source .../.mcp.json: No such file") for a
    missing file in a user `additionalDirectories` entry. Every Bash call then fails and the agent stops → `needs_user`.

`tq serve` probes the agent sandbox before it starts: one `claude -p --model haiku` call with the same `--settings` (Bash allowed) that must print the output of `printf 'tq-%s' probe`. Any other result (sandbox error, timeout) exits `EXIT_INVALID` with the reason. A bwrap probe is not enough: the sandbox helper `apply-seccomp` can fail on nested user namespaces where bwrap works. The probe runs only when `agents.claude_settings.sandbox.enabled` is true. Where the probe fails on `apply-seccomp` (nested userns), `sandbox.network.allowAllUnixSockets: true` skips Claude's Unix-socket filter; `agents.settings` then adds `denyRead` for the docker, containerd, D-Bus, ssh-agent, gpg and keyring sockets that exist (`agents.sockets`). Measured 2026-12-08: without the `denyRead`, a sandboxed `python3` connects to `docker.sock`; with it, `ConnectionRefused`.

Rules tq applies (`agents.claude_settings`, sandbox on in the shipped config; passed as `--settings '<json>'` on every start and resume):
- When `sandbox.enabled` is true, tq forces `failIfUnavailable: true` and `allowUnsandboxedCommands: false`.
- It appends to `filesystem.allowWrite`: the DB's folder and `<repo>/.git` of every configured repo that exists.
- It appends to `filesystem.denyWrite`: `<repo>/.git/hooks` and `<repo>/.git/config` where they exist (a planted
  hook would run in your own checkout).
- It appends to `filesystem.denyRead`: `config.CREDENTIAL_PATHS` (also hidden from repo checks: `~/.ssh`, `~/.gnupg`,
  `~/.netrc`, `~/.git-credentials`, `~/.config/gh`, `~/.claude.json`, `~/.aws`, ...), with `~/.claude` narrowed to
  `~/.claude/.credentials.json` (Claude itself needs `~/.claude`), and the tq env file. Defense in depth: Bash has
  no network to the token hosts anyway.
  The tq config folder stays readable: agent `tq` commands read `config.yaml` and `repos.yaml` there.
- `env`: tq sets to `""` every value of an `instances.*.*_env` key plus `GITHUB_TOKEN`, `GH_TOKEN`, `GITLAB_TOKEN`, `JIRA_TOKEN`, except names starting with `ANTHROPIC_`/`CLAUDE_`. These blanks override the same names in `agents.claude_settings.env`; other entries stay.
- Only existing paths go into allowWrite/denyWrite (a missing path can break bwrap setup). Config entries stay first.
- `agents.start` raises `AgentError` on Linux when `bwrap` or `socat` is not on PATH, so `fail_start` shows the reason.
- Ceiling: the DB folder (`~/.tq`) also holds other tasks' worktrees, so a sandboxed agent can write them and the DB.
  Agents can move refs in your repo's `.git`. The file tools are not in bwrap; restricted mode confines them.
- **Permission rules match from the start of the command** (prefix with `*` glob). A bare `--git-dir*` matches
  nothing. Every deny rule needs the full `Bash(git ...)` form plus a `Bash(git -C * ...)` twin, and
  `Bash(git -C *)` on the allowlist allows every git subcommand.

### Restricted mode
Every session starts with `--restricted --strict-mcp-config --tools Bash,Read,Edit,Write,Glob,Grep,Task,WebSearch`
(`agents.TOOLS`). `--settings` (tq's sandbox block) still applies. Measured on Claude Code 2.1.339, 2026-12-07
(WSL2, bwrap, socat; `claude -p --output-format stream-json` init event, then a real `claude --bg` session with
tq's flags and sandbox settings in a folder under `~/.tq/worktrees`, model haiku):
- `--tools default` under `--restricted` drops Bash and WebFetch, so the list must be explicit. The explicit list
  gives exactly the listed tools. `--strict-mcp-config` gives `mcp_servers: []`. Only builtin plugins stay.
- `--restricted` works with `--bg`: the session starts and runs normally (fallback from the plan not needed).
- Read tool on `~/probe-canary.txt` and `~/.bashrc`: refused ("outside <session>; --restricted confines the file
  tools to the working directory"). Read on `/proc/self/status`: refused ("device or process file").
- Bash `gh auth status` / `gh api user`: "not logged into any GitHub hosts" (`~/.config/gh` hidden by denyRead).
  `curl https://api.github.com/user` and `git ls-remote https://github.com/<private repo>`: proxy 403,
  `deny network-outbound`.
- Write tool, `git -C repo add && git commit` in a repo below the session folder, and Edit of `.gitignore` ran in
  `auto` mode without a human approval.
- Write of `<session>/repo/.claude/settings.json` stopped at a permission prompt (session `blocked`, tq shows
  `needs_user`): a planted project hook needs a person. Agents do not need to write settings files.
- haiku itself refused some steps of a prompt that read like a credential probe (`gh api user`, Read of
  `hosts.yml`); neutral wording ran them. The live test asserts that Bash ran at least once.
- Without the sandbox and restricted mode (negative control of the live test), `gh api user` in Bash returned
  the user's login.

### Resume and liveness
- `claude --resume <short id>` does not resume: it opens the session picker ("No sessions match").
  It needs the full UUID, the `sessionId` field of `claude agents --json --all`.
- `--resume` starts a NEW session (probe 2026-12-07, Claude Code v2.1.337). It has a new short id and a new `sessionId` UUID, and keeps the full earlier conversation.
  The CLI prints `note: session <old> is already running in the background, so this started a copy as <new>. ...` before `backgrounded · <new> · <name>`.
- Probe 2026-12-07, Claude Code 2.1.339: `claude --bg` ignores `--session-id`, so tq cannot choose the UUID. The new session is in `claude agents --json --all` with its `sessionId` right after `claude --bg` returns; the short id is its first 8 characters.
- After `claude stop` + `claude rm`, `claude --bg --resume <full UUID>` works, keeps the conversation, and reuses the same short id and UUID. Resuming a session that still runs makes a copy with a new id. Callers store whatever `start` returns.
- `claude --bg --resume <uuid>` without a transcript exits 0 and prints `backgrounded · …`; the session then crashes with "No conversation found" and restarts every 10 s (listed without `pid`). Claude deletes transcripts after `cleanupPeriodDays` (default 30). A transcript is `<CLAUDE_CONFIG_DIR or ~/.claude>/projects/<cwd slug>/<uuid>.jsonl`.
- **`session_uuid` rule:** `agents.start` reads the UUID from `claude agents` once, right after the start, and callers store it in `runs.session_uuid`. If that read fails it is NULL; a started session is never a failed start. Own resumes (check retry, plan resume, rate-limit resume, `resume_fix`) use `agents.resume_id(run)` = `session_uuid`, or for runs from before the column the `full_id(session_id)` lookup.
- `watch.start_fix` resumes the newest implement or fix run of the task that has a `session_uuid` and for which `agents.resumable(uuid)` finds a transcript. Otherwise it starts fresh. If Claude's file layout changes, the check returns False and the fix starts fresh.
- The old session stays in `claude agents --json --all` with its `sessionId` and without `pid` once stopped. Without a stop it stays alive and idle.
- **Rule:** `agents.start(resume=U)` runs `claude stop U[:8]` first. A nonzero exit of that `claude stop` raises `AgentError`, and no new session starts. `claude stop` exits 0 for a session that is already stopped. For a removed session (`claude rm`) it exits 1 with "No session matching"; `start` treats that as a good stop (probe 2026-12-07). Other stops and `claude rm` stay best-effort. Every caller (`implement.finish`, `plan.resume`, `watch.start_fix`) stores the returned short id as `session_id` and the UUID as `session_uuid`.
- A background session whose process exits unexpectedly (e.g. its daemon was killed) is restarted by Claude Code with the same short id and sessionId and a "Continue from where you left off ... automatically restarted" prompt. Until then it is listed without `pid`. Observed on 2.1.337/2.1.339, gap ~10 s. Hence the `MAX_MISSES` grace for `exited`.
- A session stuck in the picker has a `pid` but no `status`. Liveness is therefore "has a pid", not "has a status".
- A nonzero exit of `claude agents --json --all` raises `AgentError` with the exit code and stderr. It never reads as "no session" or "session removed".

### Subscription usage
`claude -p --output-format json /usage` answers locally, without a model call (`num_turns: 0`). Its `result` text has
`Current session: 70% used` and `Current week (all models): 24% used`. tq parses both lines and caches the answer for
5 minutes (60 s before a session start). Without a subscription the lines are missing, and the usage is unknown. Unknown
usage stops new sessions. With API-key billing, set `limits.on_unknown_usage: allow`; the run caps still apply.

### Context size
`claude agents --json --all` has no token field (Claude Code v2.1.339). The transcript is
`<config dir>/projects/<encoded cwd>/<sessionId>.jsonl`; `<config dir>` is `$CLAUDE_CONFIG_DIR` or `~/.claude`, and tq globs
`projects/*/<sessionId>.jsonl`. Each assistant line has `message.usage` with `input_tokens`, `cache_read_input_tokens`,
`cache_creation_input_tokens`. Context size = the sum of these three of the **last** assistant line that is not
`isSidechain` and has a `usage`: the prompt size of the latest turn, also right after compaction. No transcript or no such line: unknown.

### Rate limit signal
`claude agents --json` has no rate-limit field. The signal is in the session transcript. When the limit hits, Claude Code appends a synthetic assistant line (seen in Claude Code 2.1.325–2.1.327):
```json
{"type": "assistant", "error": "rate_limit", "apiError": "usage_limit_reached", "isApiErrorMessage": true,
 "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "You've hit your 5-hour limit · resets 7:10am (Europe/Berlin)"}]},
 "apiErrorParams": {"rate_limit_info": {"status": "rejected", "resetsAt": 1794723000, "rateLimitType": "five_hour"}},
 "quotaLimits": {"status": "rejected", "resetsAt": 1794723000, "rateLimitType": "five_hour"}}
```
Transcript: `<CLAUDE_CONFIG_DIR or ~/.claude>/projects/*/<first 8 chars of sessionId>-*.jsonl`. `agents.rate_limit_reset` reads its last 256 KiB. The run is rate limited when the last assistant line has `apiError == "usage_limit_reached"` or `error == "rate_limit"`. The reset is `apiErrorParams.rate_limit_info.resetsAt`, else `quotaLimits.resetsAt` (epoch seconds), else now + 15 min.

### Not known yet
- Whether a rate-limited background session shows `idle` or exits (tq handles both).
