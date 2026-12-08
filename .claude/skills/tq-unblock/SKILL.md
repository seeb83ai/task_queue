---
name: tq-unblock
description: Find tq tasks that are stuck (attention set, planning or implementing for too long, failed plans) and unblock them. Then file a proposed follow-up task for every defect in tq itself. Use when the user says tasks are blocked or stuck, or asks to unblock the queue.
---

# Unblock stuck tq tasks

Work in the user's shell. Run `tq` commands yourself. Never push, never force-push, never edit the tq DB by hand.

## 0. What tq does by itself

tq retries transient failures three times (1, 5, 30 min), holds new agent starts while the environment is broken
(login, sandbox, token, network) and runs one triage agent per stuck task. A task with `attention` is
therefore one that already needs a decision, or whose triage found no cause. Read the `needs you:` text and the
notes first; they come from the triage agent. A task with `retry_at` in the future is waiting for its own retry: leave it.
`tq dashboard` shows the environment hold as the reason for "no new sessions".

## 1. Find the stuck tasks

```
tq list --json
```

A task is stuck when it is not `done` or `cancelled` and one of these is true:
- `attention` is set.
- `state` is `new` and the attention says `plan failed`.
- `state` is `planning` or `implementing` and its session waits (`claude agents` shows `idle`).

Read each one with `tq show <id>` (notes, PRs, runs, `error`). Group tasks that show the same text.

## 2. Check the host before you blame a task

Several tasks with the same error mean a host problem. Run the sandbox probe first:

```
uv run python -c "from tq import config, agents; c=config.load(); print(agents.probe_sandbox(c, config.db_path(c), config.path()))"
```

`None` = agents can run Bash. Anything else = fix the host or config first (see SPEC.md, "Claude sandbox"). Retries will fail until then.

## 3. Pick the action per cause

| Attention or symptom | Likely cause | Action |
|---|---|---|
| `plan failed 2x` | Agent start failed (sandbox, auth, `claude agents` down) | Fix the cause (step 2, `claude auth login`), then `tq retry <id>` |
| `waiting for you: claude attach <sid>` | Agent asked a question or is blocked | `claude attach <sid>` and read the last message. Answer it, or `tq retry <id>` |
| `push failed ... non-fast-forward` | Remote branch has commits tq did not push | Compare with `git -C <worktree> log origin/<branch>..`. Ask the user before any reset or force-push. Then `tq retry <id>` |
| `no CI on <sha> after 600s` | The repo has no CI for this branch, or CI did not start | Check the PR. If the repo has no CI, tell the user. Else `tq retry <id>` |
| `rebase still in progress` | A fix agent quit mid-rebase | `git -C <worktree> rebase --abort`, then `tq retry <id>` |
| `N fix rounds used` | The agent could not fix it | Read the notes. Fix by hand with the user, or `tq cancel <id>` |

`tq unblock <id>` drops dependencies on a cancelled, rejected or failed blocker task (it does not clear other attention). `tq retry`, `tq resume` and `tq cancel` are user commands: run them only after you know the cause. Do not retry the same task twice for the same unchanged cause.

## 4. File a follow-up for tq itself

For every cause that tq could have prevented or shown better, file one proposed task. Check for a duplicate first:

```
tq list | grep -i "<keyword>"
tq add --proposed --repo task_queue --source producer:tq-unblock "<title>

<body>"
```

Body = what happened (task ids, the exact attention text), the root cause, the fix idea, and where in `src/tq/` it belongs. One cause = one task. Leave host-only problems out (a missing package, a wrong sysctl).

Examples of good follow-ups: a missing probe, an attention text that hides the cause, a retry that repeats an identical failure.

## 5. Report

Give the user one table: task, cause, action taken, result. Then list the follow-up tasks you filed, with ids. Say what still waits for the user.
