# tq – Task Queue Service

A local service that moves ideas and tickets through **plan → implement → review → merge** with
[Claude Code](https://claude.com/claude-code) agents. You add a ticket or an idea, a planning agent writes the plan,
you approve it, an implementation agent works in a git worktree and opens a draft PR, and tq handles CI failures,
review comments, rebases and the merge.

![tq board](.github/board.png)

- **Trackers:** GitHub Issues, GitLab Issues (cloud and self-hosted), Jira (cloud and Data Center), or plain Markdown files.
- **Code hosts:** GitHub and GitLab. Many repos, one PR per repo and task.
- **Agents:** background sessions of Claude Code (`claude --bg`). You see them in `claude agents` and can answer their questions there.
- **Subscription aware:** no new sessions above 90 % of the session or weekly limit (from `claude /usage`), or when the usage is unknown. Caps on runs per day, runs per task and open tasks.
- **Dashboard:** board, agents and PRs on `http://127.0.0.1:7878`.

How it works: `CONCEPT.md` (behaviour) and `SPEC.md` (contracts, including the measured Claude Code CLI behaviour).

## Requirements

- Linux or WSL2 (macOS should work but is untested), Python 3.12+, [uv](https://docs.astral.sh/uv/), git,
  [bubblewrap](https://github.com/containers/bubblewrap) (`tq serve` refuses to start without it when a repo has checks)
- Claude Code 2.1.x with a Claude subscription (Pro or Max), logged in
- A token for each code host or tracker: `GITHUB_TOKEN`, `GITLAB_TOKEN` or `JIRA_TOKEN` (for GitHub: `export GITHUB_TOKEN=$(gh auth token)`)

## Install and set up

```bash
uv tool install git+https://github.com/seeb83ai/task_queue   # provides the `tq` command
tq init                                # writes ~/.config/tq/config.yaml and the DB
$EDITOR ~/.config/tq/config.yaml       # instances, limits, models, permissions
tq repo add ~/code/my-repo             # detects instance, project, default branch; shows proposed check commands, you confirm (non-interactive: --yes --trust-checks)
```

Agents work in `~/.tq/worktrees`. Run `claude` there once and accept the trust prompt, otherwise background sessions
refuse to start.

Tokens come from environment variables named in the config (`token_env`). They are never written to the config.

## Run

```bash
tq serve                               # daemon + dashboard on http://127.0.0.1:7878
tq dashboard                           # login link for the dashboard
tq add "Rate limiting for the API" --repo my-repo
tq add owner/repo#42                   # or an issue URL, a Jira key, or file:<name>
tq approve 7                           # approve a plan (or use the dashboard)
tq list
```

Planning sessions that wait for your answers show up in `claude agents`. Plans need your approval unless
`workflow.auto_approve_plans` is on. PRs are merged by tq only when `automerge` is on for the repo or instance.

## Security notes

Read these before you let tq work on a repository you care about.

Agents run as you, with your credentials.

Enforced by tq:
- Without `agents.sandbox: true`, tq refuses a config whose allowlist has entries that run repository code or
  change git config. The error names each entry.
- The default allowlist has only read-only git, `git add`/`commit` and `tq`.
- The service pushes. `git push` and the git-config bypasses (`git -c`, `--git-dir`, `git config`,
  `git rebase --exec`) are on the denylist.
- The service runs git with repo hooks, fsmonitor and `ext::` remotes off, ignores the system gitconfig,
  and refuses to fetch or push when repo-level config sets an SSH command, askpass, git proxy,
  credential helper or upload/receive-pack. The user's own repo hooks do not run for tq's fetch, push and rebase.
- Checks run in bubblewrap with a private `/proc`, `/tmp` and `$XDG_RUNTIME_DIR`. The listed credential paths
  (`~/.ssh`, `~/.config/gh`, `~/.claude`, ...), the tq config dir and the DB are hidden. The network stays open.
  Add paths with `workflow.check_hide`.

Enforced by Claude Code when `agents.claude_settings.sandbox.enabled` (needs `bwrap` and `socat`; tq refuses to
start sessions without them):
- Agent Bash commands run in bubblewrap. Writes only in the session folder, `/tmp`, the DB folder and the
  repos' `.git` (not `.git/hooks`, `.git/config`).
- No network except `network.allowedDomains`.
- `~/.ssh`, `~/.config/gh`, `~/.config/tq/env` and `~/.claude/.credentials.json` are hidden.
- No unsandboxed fallback (`failIfUnavailable`, `allowUnsandboxedCommands: false`).
- Ceiling: the DB folder includes other tasks' worktrees, refs in the repo `.git` are writable, and the
  Read/Edit/WebFetch tools are not in bwrap.

Enforced by Claude Code when `agents.claude_settings.sandbox.enabled` (Linux: `apt install bubblewrap socat`):
- Agent Bash commands run in bubblewrap: writes only in the session folder, `/tmp`, tq's DB folder and the repos' `.git`.
- No network except `allowedDomains`.
- `~/.ssh`, `~/.config/gh`, `~/.config/tq/env` and Claude's credentials are hidden. `.git/hooks` and `.git/config` are read-only.
- Sessions refuse to start without bwrap and socat (no fail-open).

Not enforced:
- The denylist is prefix matching. Aliases, environment variables, scripts and hook files get around it.
- In `auto` mode, the classifier can approve any unlisted command, including test runners that run repo code.
- `claude --bg` sessions run with the background service's environment. tq blanks its own token variables there; other variables of that environment and your `gh` login stay visible.
- Agents can read `~/.config/tq/env` and `~/.ssh` through Bash. The `Read(...)` denies cover only the Read tool.
- tq does not verify `agents.sandbox: true`. Recommended: turn on the Claude sandbox (bwrap + socat), or run tq as
  a separate user or in a container.

Ceiling of the Claude sandbox: the DB folder includes other tasks' worktrees, refs in the repo `.git` are
writable, and the Read/Edit/WebFetch tools are not in bwrap.

Recommendation: for repositories you care about, turn on the Claude sandbox (bwrap + socat), or run tq as a
separate user or in a container without your keys and set `agents.sandbox: true`.

**Untrusted input.** Only text from trusted authors reaches agents as instructions: your token's user plus the
instance's `trusted_authors`. A PR comment from someone else does not start a fix run, a ticket comment from
someone else is a note that agents do not see, an edit to a ticket's title or body by someone else is shown to you, not used, and an auto-imported ticket from someone else waits as `proposed`.
Ticket bodies, review comments and CI logs go into prompts inside a marked `<untrusted-input>` block.

**The dashboard needs a login link from `tq dashboard`** (it sets an HttpOnly cookie); repo checks cannot read the cookie value because the DB is hidden from them. It binds to loopback only and refuses to start on another host (use an SSH tunnel).
It rejects foreign `Host` headers and blocks cross-site requests with a per-process token.

## Autostart (optional)

```bash
tq install-service                     # writes ~/.config/systemd/user/tq.service (KillMode=process: a tq restart does not kill running agents; after upgrading, run it and `systemctl --user daemon-reload` again)
echo "GITHUB_TOKEN=..." >> ~/.config/tq/env && chmod 600 ~/.config/tq/env
systemctl --user daemon-reload && systemctl --user enable --now tq
loginctl enable-linger $USER           # start at boot without login
```

On WSL2, systemd must be enabled: add `[boot]` / `systemd=true` to `/etc/wsl.conf` and restart WSL (`wsl --shutdown`).
Without autostart, start the service by hand with `tq serve`.

## Development

```bash
uv sync                                # install
uv run playwright install chromium     # once, for the browser tests
uv run pytest                          # unit, integration and browser tests (live tests: -m live)
node --test 'tests/js/*.test.js'       # dashboard unit tests
uvx pyflakes src tests                 # lint
```

The tests never call the real `claude`: `tests/bin/claude` is a fake CLI that follows the measured behaviour.

## License

MIT, see [LICENSE](LICENSE). Keep the copyright notice with a link to this repository when you use or copy the code.
