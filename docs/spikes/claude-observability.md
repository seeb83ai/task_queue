# Spike: Claude Code observability (issue 02)

Tested with Claude Code v2.1.337, on a Pro subscription, 2026-12-06.

## Findings so far

### Starting a background session
`claude --bg -n NAME --model M "prompt"` prints:
```
Starting background service…
backgrounded · 270c0c03 · tq-probe
  claude agents             list sessions
  ...
```
The short id is on the line `backgrounded · <id> · <name>`. `--resume`, `attach`, `logs`, `stop` and `rm` take that id.

### Workspace trust
`claude --bg` refuses an untrusted directory:
`Workspace not trusted. Run \`claude\` in <dir> once and accept the trust prompt, then retry.`
Trust is inherited by plain subdirectories, **but not by a git worktree inside a trusted folder**: a worktree is its own git root, and the trust lookup stops there (found in the live test, 2026-12-06). So every session starts in a plain session folder `~/.tq/worktrees/<session>/` that contains the worktrees (`<session>/<repo>/`). **Setup step:** run `claude` once in `~/.tq/worktrees` and accept the prompt. `tq init` prints this hint. A start that fails this way sets `needs_user`.

### Session list: `claude agents --json --all`
```json
{"pid": 7333, "id": "270c0c03", "cwd": "...", "kind": "background", "startedAt": 1796592465309,
 "sessionId": "270c0c03-02ea-...", "name": "tq-probe", "status": "idle", "state": "done"}
```
| Observed | Meaning | `agents.status` |
|---|---|---|
| `status: busy` | the agent is working | `running` |
| `status: idle` | the turn ended, and the session waits for input | `waiting` |
| no `status` (after `claude stop` or exit) | no live process | `exited` |
| id not listed | unknown or removed | `unknown` |

**Rule for tq:** a session that is `waiting` while its run has not called `tq done` / `tq plan submit` is waiting for the user (a question, or the agent stopped early). The service shows `needs_user` and does not count it as a failure. After `tq done`, the service runs `claude stop <id>`. The conversation stays available for `--resume`. tq never calls `claude rm`.

### Logs
`claude logs <id>` returns raw terminal output with ANSI codes. It is not useful for machine reading.

### One-off structured answers
`claude -p --output-format json --json-schema '<schema>' "prompt"` prints one JSON object; the answer is in
`structured_output`, errors set `is_error`. Used by `tq repo add` (read-only tools only). The model tends to add
explanations inside string values unless the prompt forbids it.

### Environment of background sessions (live test, 2026-12-06)
`claude --bg` hands the session to Claude's background service. The session does **not** get the environment
of the process that ran `claude --bg`. Consequences:
- `TQ_RUN_ID` never reached the agents; `tq plan submit` failed. Fix: `.tq-run` in the session folder.
- **Removing tokens from the environment has no effect**: agents see the background service's environment.
  `gh` also uses its own stored login (`~/.config/gh/hosts.yml`), so an agent allowed to run `gh` can act on
  GitHub. Not solved yet: options are running the background service without tokens, a sandbox, or keeping `gh`
  and other credentialed tools off the allowlist (the denylist alone is not enough).

### Resume and liveness (live test, 2026-12-06)
- `claude --resume <short id>` does not resume: it opens the session picker ("No sessions match").
  It needs the full UUID, the `sessionId` field of `claude agents --json --all`.
- A session stuck in the picker has a `pid` but no `status`. Liveness is therefore "has a pid", not "has a status".

## Open
- Usage percentages (session/weekly): no CLI command found yet. tq reads
  `~/.tq/usage.json` = `{"session_pct": 42, "weekly_pct": 61, "updated_at": <unix seconds>}` and ignores it
  when it is older than 10 minutes. To decide: what writes it (statusline script, if its JSON input has
  rate-limit data; or the endpoint behind `/usage`).
- Rate limits: how a rate-limited background session looks in `claude agents --json`.
- Context size of a session for the resume-or-fresh decision.
