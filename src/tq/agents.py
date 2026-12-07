"""The only module that knows the `claude` CLI. Formats: SPEC.md, "Claude Code CLI facts"."""
import json
import os
import re
import subprocess
from pathlib import Path

SECRET = re.compile(r".*_(TOKEN|SECRET|KEY)$")
KEEP = ("ANTHROPIC_", "CLAUDE_")
MAX_ARG = 100_000   # bytes; Linux limits one argv element to 128 KiB (MAX_ARG_STRLEN)


class AgentError(RuntimeError):
    pass


def command(cfg, *, name, prompt, model, effort, add_dirs=(), resume=None):
    a = cfg.get("agents", {})
    argv = ["claude", "--bg", "--model", model, "--effort", effort,
            "--permission-mode", a.get("permission_mode", "auto")]
    if resume:   # --resume needs the full session UUID; the short id opens the session picker
        argv += ["--resume", full_id(resume)]
    if a.get("allowed_tools"):
        argv += ["--allowed-tools", ",".join(a["allowed_tools"])]
    if a.get("disallowed_tools"):
        argv += ["--disallowed-tools", ",".join(a["disallowed_tools"])]
    for d in add_dirs:
        argv += ["--add-dir", str(d)]
    # -n takes exactly one value, so the prompt after it cannot be swallowed by a variadic flag
    return argv + ["-n", name, prompt]


def environment(cfg, *, run_id, db, config):
    # Cleans only the launcher process: `claude --bg` sessions get the background service's environment
    # (SPEC.md, "Environment of background sessions").
    named = {v for inst in cfg.get("instances", {}).values() for k, v in inst.items() if k.endswith("_env")}
    env = {k: v for k, v in os.environ.items()
           if k not in named and (k.startswith(KEEP) or not SECRET.match(k))}
    return env | {"TQ_RUN_ID": str(run_id), "TQ_DB": str(db), "TQ_CONFIG": str(config)}


def parse_id(output):
    m = re.search(r"^backgrounded · ([0-9a-f]+) · ", output, re.M)
    if not m:
        raise AgentError(output.strip() or "claude --bg printed no session id")
    return m[1]


def map_status(entry):
    """No pid = no live process (live test: a session stuck in a picker has a pid but no status).
    Unknown statuses count as running: never fail a live session."""
    if "pid" not in entry:
        return "exited"
    status = entry.get("status")
    return "waiting" if status in ("idle", "waiting") else "running"


def start(cfg, *, cwd, run_id, db, config, **kw):
    """Start (or resume) a background session; returns the short session id.
    Resuming stops the old session; the CLI starts a new one, so callers must store the returned id.
    claude --bg runs the session in Claude's background service, which does not inherit our
    environment, so the run id also goes into .tq-run in the session folder."""
    # ponytail: one run file per session folder; two parallel PR fixes of one multi-repo task share it
    (Path(cwd) / ".tq-run").write_text(str(run_id))
    if kw.get("resume"):
        stop(kw["resume"])
    if len(kw["prompt"].encode()) > MAX_ARG:   # per run: two parallel PR fixes can share one folder
        f = Path(cwd).resolve() / f".tq-prompt-{run_id}.md"
        f.write_text(kw["prompt"])
        kw["prompt"] = f"Read {f} and follow the instructions in it."
    p = subprocess.run(command(cfg, **kw), cwd=cwd, env=environment(cfg, run_id=run_id, db=db, config=config),
                       capture_output=True, text=True)
    return parse_id(p.stdout + p.stderr)


def list_sessions():
    p = subprocess.run(["claude", "agents", "--json", "--all"], capture_output=True, text=True)
    try:
        # interactive sessions are listed too, without a short id
        return {e["id"]: map_status(e) for e in json.loads(p.stdout) if "id" in e}
    except (json.JSONDecodeError, KeyError) as e:
        raise AgentError(f"claude agents --json: {p.stdout[:200]} {p.stderr[:200]}") from e


def exists(short):
    """Is the session still listed (not removed with `claude rm`)?"""
    p = subprocess.run(["claude", "agents", "--json", "--all"], capture_output=True, text=True)
    try:
        return any(e.get("id") == short for e in json.loads(p.stdout))
    except json.JSONDecodeError:
        return False


def full_id(short):
    p = subprocess.run(["claude", "agents", "--json", "--all"], capture_output=True, text=True)
    try:
        return next(e["sessionId"] for e in json.loads(p.stdout) if e.get("id") == short)
    except (json.JSONDecodeError, StopIteration) as e:
        raise AgentError(f"no session {short} to resume") from e


def status(session_id, sessions=None):
    return (sessions if sessions is not None else list_sessions()).get(session_id, "unknown")


def stop(session_id, cfg=None):
    """Stop a session. With a cfg and `agents.remove_finished` (default on), also drop it from `claude agents`;
    the conversation stays available for `claude --resume`."""
    subprocess.run(["claude", "stop", session_id], capture_output=True)
    if cfg is not None and cfg.get("agents", {}).get("remove_finished", True):
        subprocess.run(["claude", "rm", session_id], capture_output=True)


def ask(cfg, *, cwd, prompt, schema, model, effort):
    """One non-interactive, read-only answer with structured output (`claude -p --json-schema`)."""
    argv = ["claude", "-p", "--model", model, "--effort", effort, "--output-format", "json",
            "--allowed-tools", "Read,Glob,Grep", "--json-schema", json.dumps(schema), prompt]
    p = subprocess.run(argv, cwd=cwd, env=environment(cfg, run_id=0, db="", config=""), capture_output=True, text=True)
    try:
        out = json.loads(p.stdout)
    except json.JSONDecodeError as e:
        raise AgentError((p.stdout + p.stderr).strip()[:500] or "claude -p printed nothing") from e
    if out.get("is_error") or "structured_output" not in out:
        raise AgentError(str(out.get("result") or out)[:500])
    return out["structured_output"]
