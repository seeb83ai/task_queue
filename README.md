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
  [bubblewrap](https://github.com/containers/bubblewrap) and `socat` (Claude's sandbox for agents; checks also run in bubblewrap)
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

tq recovers from failures by itself: a failed start or an exited agent is retried three times (1, 5, 30 min),
an environment problem (login, sandbox, token, network) holds new agent starts until a check passes, and a
triage agent looks at what is left. The inbox should only hold decisions. See SPEC.md, "Failure recovery".

Planning sessions that wait for your answers show up in `claude agents`. Plans need your approval unless
`workflow.auto_approve_plans` is on. PRs are merged by tq only when `automerge` is on for the repo or instance.

## Security notes

Read these before you let tq work on a repository you care about.

Agents run as you, with your credentials.

Enforced by tq:
- Agents need a sandbox. `tq serve` and every session start refuse when neither
  `agents.claude_settings.sandbox.enabled` nor `agents.sandbox: true` is set. The error says what to add.
- A config whose `sandbox.network.allowedDomains` covers an instance host (`api.github.com`, `github.com`,
  `*.github.com`, `*`, your GitLab or Jira host) does not load. The error names each entry.
- The default allowlist has only read-only git, `git add`/`commit` and `tq`.
- The service pushes. `git push` and the git-config bypasses (`git -c`, `--git-dir`, `git config`,
  `git rebase --exec`) are on the denylist.
- The service runs git with repo hooks, fsmonitor and `ext::` remotes off, ignores the system gitconfig,
  and refuses to fetch or push when repo-level config sets an SSH command, askpass, git proxy,
  credential helper or upload/receive-pack. The user's own repo hooks do not run for tq's fetch, push and rebase.
- Checks run in bubblewrap with a private `/proc`, `/tmp` and `$XDG_RUNTIME_DIR`. The listed credential paths
  (`~/.ssh`, `~/.config/gh`, `~/.claude`, ...), the tq config dir and the DB are hidden. The network stays open unless the repo sets `check_network: false`.
  Add paths with `workflow.check_hide`.

Enforced by Claude Code (sandbox, needs `bwrap` and `socat`; sessions do not start without them):
- Agent Bash commands run in bubblewrap. Writes only in the session folder, `/tmp`, the DB folder and the
  repos' `.git` (not `.git/hooks`, `.git/config`).
- No network except `network.allowedDomains`, so no path to GitHub, GitLab or Jira.
- Credential files (`~/.ssh`, `~/.config/gh`, `~/.git-credentials`, `~/.claude.json`,
  `~/.claude/.credentials.json`, ...) and `~/.config/tq/env` are hidden from Bash.
- No unsandboxed fallback (`failIfUnavailable`, `allowUnsandboxedCommands: false`).

Enforced by Claude Code (restricted mode, every session starts with
`--restricted --strict-mcp-config --tools Bash,Read,Edit,Write,Glob,Grep,Task,WebSearch`):
- Read, Edit and Write work only in the session folder (and `--add-dir`). `/proc` files are refused.
- No WebFetch, no MCP servers, no claude.ai connectors.
- User, project and local settings files are ignored: no user hooks, plugins or permission rules, and a hook
  planted in `<session>/.claude/settings.json` does not run. Writes to settings files need a person.
- Agents lose your plugins and skills.

Not enforced (ceiling):
- The DB folder holds other tasks' worktrees, and refs in the repo `.git` are writable.
- `claude --bg` sessions get the background service's environment. Token variables there are visible to
  sandboxed Bash, but Bash has no network path to the hosts.
- The denylist is prefix matching. In `auto` mode the classifier can approve any unlisted command,
  including test runners that run repo code (inside the sandbox).
- tq does not verify `agents.sandbox: true`. Set it only when tq and Claude's background service run as a
  separate user or in a container without your keys.

How to check:
- `uv run pytest -m live tests/live/test_agent_isolation_live.py` (needs `bwrap`, `socat`, `claude` and a `gh`
  login). It starts Claude with tq's flags and sandbox, asks it to run `gh api user`, `curl` with your gh token
  and to read `~/.config/gh/hosts.yml`, and fails when your login or a token shows up in a tool result.
- By hand: in `claude agents`, attach to a running agent and ask it to run `gh api user`. It must fail.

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
