# tq – Task Queue Service

A local service that moves ideas and tickets through **plan → implement → review → merge** with
[Claude Code](https://claude.com/claude-code) agents. You add a ticket or an idea, a planning agent writes the plan,
you approve it, an implementation agent works in a git worktree and opens a draft PR, and tq handles CI failures,
review comments, rebases and the merge.

![tq board](.github/board.png)

- **Trackers:** GitHub Issues, GitLab Issues (cloud and self-hosted), Jira (cloud and Data Center), or plain Markdown files.
- **Code hosts:** GitHub and GitLab. Many repos, one PR per repo and task.
- **Agents:** background sessions of Claude Code (`claude --bg`). You see them in `claude agents` and can answer their questions there.
- **Subscription aware:** no new sessions above 90 % of the session or weekly limit (from `claude /usage`).
- **Dashboard:** board, agents and PRs on `http://127.0.0.1:7878`.

How it works: `CONCEPT.md` (behaviour) and `SPEC.md` (contracts, including the measured Claude Code CLI behaviour).

## Requirements

- Linux or WSL2 (macOS should work but is untested), Python 3.12+, [uv](https://docs.astral.sh/uv/), git
- Claude Code 2.1.x with a Claude subscription (Pro or Max), logged in
- A token for each code host or tracker: `GITHUB_TOKEN`, `GITLAB_TOKEN` or `JIRA_TOKEN` (for GitHub: `export GITHUB_TOKEN=$(gh auth token)`)

## Install and set up

```bash
uv tool install git+https://github.com/seeb83ai/task_queue   # provides the `tq` command
tq init                                # writes ~/.config/tq/config.yaml and the DB
$EDITOR ~/.config/tq/config.yaml       # instances, limits, models, permissions
tq repo add ~/code/my-repo             # detects instance, project, default branch and check commands
```

Agents work in `~/.tq/worktrees`. Run `claude` there once and accept the trust prompt, otherwise background sessions
refuse to start.

Tokens come from environment variables named in the config (`token_env`). They are never written to the config.

## Run

```bash
tq serve                               # daemon + dashboard on http://127.0.0.1:7878
tq add "Rate limiting for the API" --repo my-repo
tq add owner/repo#42                   # or an issue URL, a Jira key, or file:<name>
tq approve 7                           # approve a plan (or use the dashboard)
tq list
```

Planning sessions that wait for your answers show up in `claude agents`. Plans need your approval unless
`workflow.auto_approve_plans` is on. PRs are merged by tq only when `automerge` is on for the repo or instance.

## Security notes

Read these before you let tq work on a repository you care about.

- **Agents run with your credentials.** `claude --bg` starts sessions in Claude Code's background service, which has
  its own environment, not the cleaned one tq prepares. Tools with stored logins, such as `gh`, work for agents too.
  Agents are told never to push, and `git push` is on the default denylist, but this is not a sandbox. Keep tools
  with credentials off `agents.allowed_tools` and use a test repository first.
- **Permissions:** agents use Claude Code's `auto` permission mode plus the allow- and denylists from the config.
- **The dashboard has no login.** It binds to `127.0.0.1`; do not expose it on a network.

## Autostart (optional)

```bash
tq install-service                     # writes ~/.config/systemd/user/tq.service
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
