# tq – Task Queue Service

Local service that moves ideas and tickets through plan → implement → review → merge with Claude Code agents.
See `CONCEPT.md` (behaviour), `SPEC.md` (contracts) and `issues/` (implementation slices).

## Install and set up

```bash
uv tool install .                      # provides the `tq` command
tq init                                # writes ~/.config/tq/config.yaml and the DB
$EDITOR ~/.config/tq/config.yaml       # instances, limits, models, permissions
tq repo add ~/code/my-repo             # detects instance, project and default branch
```

Agents work in `~/.tq/worktrees`. Run `claude` there once and accept the trust prompt, otherwise background sessions refuse to start.

Tokens come from environment variables named in the config (`token_env`). They are never written to the config, and agents never see them.

## Run

```bash
tq serve                               # daemon + dashboard on http://127.0.0.1:7878
tq add "Rate limiting for the API" --repo my-repo
tq add owner/repo#42                   # or a GitHub issue URL, or file:<name>
tq list
```

Planning sessions that wait for your answers show up in `claude agents`.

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
uv run playwright install chromium     # once, for e2e tests
uv run pytest                          # unit, integration, e2e (live tests: -m live)
node --test 'tests/js/*.test.js'       # dashboard unit tests
```
