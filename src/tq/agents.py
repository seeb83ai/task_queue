"""The only module that knows the `claude` CLI. Formats: SPEC.md, "Claude Code CLI facts"."""
import copy
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tq import config as tqconfig
from tq.config import clean_env

KEEP = ("ANTHROPIC_", "CLAUDE_")
BLANK = ("GITHUB_TOKEN", "GH_TOKEN", "GITLAB_TOKEN", "JIRA_TOKEN")   # platform defaults plus gh's own
MODELS = ("opus", "sonnet", "haiku")   # allowed `claude --model` aliases in plans
TOOLS = "Bash,Read,Edit,Write,Glob,Grep,Task,WebSearch"   # explicit: under --restricted, "default" drops Bash
CLAUDE_OWN = {"~/.claude": "~/.claude/.credentials.json"}   # Claude itself needs the rest of ~/.claude
PROBE_TIMEOUT = 120   # seconds
MAX_ARG = 100_000   # bytes; Linux limits one argv element to 128 KiB (MAX_ARG_STRLEN)


class AgentError(RuntimeError):
    pass


def command(cfg, *, name, prompt, model, effort, add_dirs=(), resume=None, settings=None, tools=TOOLS):
    a = cfg.get("agents", {})
    argv = ["claude", "--bg", "--model", model, "--effort", effort,
            "--permission-mode", a.get("permission_mode", "auto"),
            # restricted: file tools stay in the session folder, no user/project settings, hooks, MCP or WebFetch
            "--restricted", "--strict-mcp-config", "--tools", tools]
    if resume:   # the full session UUID; the short id opens the session picker
        argv += ["--resume", resume]
    if a.get("allowed_tools"):
        argv += ["--allowed-tools", ",".join(a["allowed_tools"])]
    if a.get("disallowed_tools"):
        argv += ["--disallowed-tools", ",".join(a["disallowed_tools"])]
    for d in add_dirs:
        argv += ["--add-dir", str(d)]
    if settings:
        argv += ["--settings", json.dumps(settings)]
    # -n takes exactly one value, so the prompt after it cannot be swallowed by a variadic flag
    return argv + ["-n", name, prompt]


def sockets():
    """Host sockets that give root or the user's logins to whoever connects (docker, ssh-agent, D-Bus, keyrings).
    With `network.allowAllUnixSockets` (needed where Claude's seccomp helper cannot start) the filter that blocked
    them is off, so settings() hides them (only then). Only existing paths: bwrap fails on a missing source."""
    run = Path(os.environ.get("XDG_RUNTIME_DIR") or "/nonexistent")
    paths = [Path(p) for p in ("/var/run/docker.sock", "/run/docker.sock", "/run/containerd/containerd.sock",
                               "/run/dbus/system_bus_socket", "/run/systemd/private", "/run/snapd.socket",
                               "/run/libvirt/libvirt-sock", os.environ.get("SSH_AUTH_SOCK", ""),
                               os.environ.get("DOCKER_HOST", "").removeprefix("unix://"))]
    paths += [run / n for n in ("bus", "openssh_agent", "gnupg", "keyring", "podman", "docker.sock", "systemd/private")]
    # ponytail: a fixed list, not every socket (X11, others); extend it when a new root-equivalent socket shows up
    return sorted({str(q) for p in paths if p.name for q in (p, p.resolve()) if q.exists()})


def settings(cfg, db):
    """agents.claude_settings, plus tq's additions when Claude's sandbox is on (SPEC.md, "Claude sandbox")."""
    s = copy.deepcopy((cfg.get("agents") or {}).get("claude_settings") or {})
    # An empty value overrides the background service's variable in the session (SPEC.md, "Environment of background sessions").
    s["env"] = {**s.get("env", {}), **{k: "" for k in tqconfig.env_names(cfg) | set(BLANK) if not k.startswith(KEEP)}}
    sb = s.get("sandbox") or {}
    if not sb.get("enabled"):
        return s
    sb["failIfUnavailable"], sb["allowUnsandboxedCommands"] = True, False
    unix = (sb.get("network") or {}).get("allowAllUnixSockets")
    fs = sb.setdefault("filesystem", {})
    # ponytail: <repo>/.git assumes a normal clone; use `git rev-parse --git-common-dir` if a bare or linked repo is configured
    gits = [r["path"] / ".git" for r in tqconfig.repos(cfg).values() if (r["path"] / ".git").exists()]
    hooks = [p for g in gits for p in (g / "hooks", g / "config") if p.exists()]
    for key, add in (("allowWrite", [Path(db).parent, *gits]), ("denyWrite", hooks),
                     ("denyRead", [*(Path(CLAUDE_OWN.get(p, p)).expanduser() for p in tqconfig.CREDENTIAL_PATHS),
                                   tqconfig.path().parent / "env", *(sockets() if unix else [])])):
        fs[key] = [*fs.get(key, []), *map(str, add)]
    s["sandbox"] = sb
    return s


def environment(cfg, *, db, config):
    # Cleans only the launcher process (defense in depth): `claude --bg` sessions get the background service's
    # environment; their blanks come from settings() (SPEC.md, "Environment of background sessions").
    return clean_env(cfg, keep=KEEP) | {"TQ_DB": str(db), "TQ_CONFIG": str(config)}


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


def isolation_error(cfg):
    """None when agents run in a sandbox, else what to configure (README, Security notes)."""
    a = cfg.get("agents") or {}
    if a.get("sandbox") or ((a.get("claude_settings") or {}).get("sandbox") or {}).get("enabled"):
        return None
    return ("agents need a sandbox: set agents.claude_settings.sandbox.enabled: true (needs bwrap and socat), "
            "or agents.sandbox: true when tq and Claude's background service run isolated (see README, Security notes)")


def probe_sandbox(cfg, db, config, always=False):
    """None when an agent can run Bash under Claude's sandbox (or none is configured), else why not.
    One short haiku call: a real session is the only faithful test, bwrap alone passes where `apply-seccomp` fails
    (nested userns, e.g. a service spawned from inside a sandbox). always: probe login and Claude too, with or
    without a Claude sandbox (the health check of an environment hold)."""
    st = settings(cfg, db)
    if not always and (not (st.get("sandbox") or {}).get("enabled") or sys.platform != "linux"):
        return None
    prompt = "Run this bash command and reply with its output only: printf 'tq-%s' probe"
    tqconfig.worktrees(cfg).mkdir(parents=True, exist_ok=True)   # the probe runs where agents run
    try:
        p = subprocess.run(["claude", "-p", "--model", "haiku", "--allowedTools", "Bash", "--settings", json.dumps(st), "--", prompt],
                           cwd=tqconfig.worktrees(cfg), env=environment(cfg, db=db, config=config), stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=PROBE_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"probe did not finish: {e}"[:300]
    out = p.stdout + p.stderr
    return None if "tq-probe" in p.stdout else (out.strip() or f"claude exit {p.returncode}")[:300]


def start(cfg, *, cwd, run_id, db, config, **kw):
    """Start (or resume) a background session; returns (short session id, full session UUID or None).
    `resume` is the full UUID of the conversation. Resuming stops the old session; the CLI may start a new one,
    so callers must store both returned ids: agent `tq` calls find their run by the short id
    (CLAUDE_CODE_SESSION_ID[:8] = runs.session_id). The UUID is None when the list call after the start fails."""
    if err := isolation_error(cfg):
        raise AgentError(err)
    st = settings(cfg, db)
    if (st.get("sandbox") or {}).get("enabled") and sys.platform == "linux":
        missing = [b for b in ("bwrap", "socat") if not shutil.which(b)]
        if missing:
            raise AgentError(f"agents.claude_settings.sandbox needs bwrap and socat on PATH (missing: {', '.join(missing)}); "
                             "apt install bubblewrap socat")
    if kw.get("resume"):   # a failed stop leaves the old session running: never start a second agent in its worktree
        p = subprocess.run(["claude", "stop", kw["resume"][:8]], capture_output=True, text=True)
        # a removed session (`claude rm`) is already gone: the real CLI exits 1 "No session matching", which is fine
        if p.returncode != 0 and "No session matching" not in p.stderr + p.stdout:
            raise AgentError(f"claude stop {kw['resume'][:8]} failed (exit {p.returncode}): {(p.stderr or p.stdout).strip()[:200]}")
    if len(kw["prompt"].encode()) > MAX_ARG:   # per run: two parallel PR fixes can share one folder
        f = Path(cwd).resolve() / f".tq-prompt-{run_id}.md"
        f.write_text(kw["prompt"])
        kw["prompt"] = f"Read {f} and follow the instructions in it."
    p = subprocess.run(command(cfg, settings=st, **kw), cwd=cwd, env=environment(cfg, db=db, config=config),
                       capture_output=True, text=True)
    short = parse_id(p.stdout + p.stderr)
    try:   # best effort: a started session is never a failed start; without the UUID a later fix starts fresh
        uuid = next((e.get("sessionId") for e in _agent_list() if e.get("id") == short), None)
    except AgentError:
        uuid = None
    return short, uuid


def _agent_list():
    """Run `claude agents --json --all` once; a failed call raises AgentError, never reads as an empty list."""
    p = subprocess.run(["claude", "agents", "--json", "--all"], capture_output=True, text=True)
    if p.returncode != 0:
        raise AgentError(f"claude agents --json failed (exit {p.returncode}): {(p.stderr or p.stdout).strip()[:200]}")
    try:
        return json.loads(p.stdout)
    except json.JSONDecodeError as e:
        raise AgentError(f"claude agents --json: {p.stdout[:200]} {p.stderr[:200]}") from e


def list_sessions():
    # interactive sessions are listed too, without a short id
    entries = _agent_list()
    if not entries:   # only called while runs are running, so [] = the background service does not answer
        raise AgentError("claude agents --json: empty list")
    return {e["id"]: map_status(e) for e in entries if "id" in e}


def rate_limit_reset(short_id):
    """ISO UTC reset time when the last assistant line of the session transcript is a rate-limit error, else None.
    Signal and format: SPEC.md, "Rate limit signal"."""
    root = Path(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude")).expanduser() / "projects"
    try:
        path = next(root.glob(f"*/{short_id[:8]}-*.jsonl"), None)
        if path is None:
            return None
        with path.open("rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 256 * 1024))
            lines = f.read().splitlines()
    except OSError:
        return None
    for raw in reversed(lines):
        try:
            line = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(line, dict) or line.get("type") != "assistant":
            continue
        if line.get("apiError") != "usage_limit_reached" and line.get("error") != "rate_limit":
            return None
        info = (line.get("apiErrorParams") or {}).get("rate_limit_info") or line.get("quotaLimits") or {}
        at = info.get("resetsAt") if isinstance(info, dict) else None
        when = datetime.fromtimestamp(at, UTC) if isinstance(at, (int, float)) else datetime.now(UTC) + timedelta(minutes=15)
        return when.isoformat(timespec="seconds")
    return None


def full_id(short):
    sid = next((e.get("sessionId") for e in _agent_list() if e.get("id") == short), None)
    if sid is None:
        raise AgentError(f"no session {short} to resume")
    return sid


def resume_id(run):
    """UUID to resume a run's session; runs from before runs.session_uuid look it up in `claude agents`."""
    return run["session_uuid"] or full_id(run["session_id"])


def resumable(uuid):
    # ponytail: depends on Claude's transcript layout (projects/<cwd slug>/<uuid>.jsonl); a miss starts fresh
    return any((Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects").glob(f"*/{uuid}.jsonl"))


def context_tokens(sid):
    """Prompt size of the session's latest turn, or None if unknown. SPEC.md, "Claude Code CLI facts" -> "Context size"."""
    base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser() / "projects"
    f = next(base.glob(f"*/{sid}.jsonl"), None)
    if f is None:
        return None
    usage = None
    for line in f.read_text(errors="replace").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("type") == "assistant" and not d.get("isSidechain"):
            u = (d.get("message") or {}).get("usage")
            if u:
                usage = u
    if usage is None:
        return None
    return sum(usage.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))


def status(session_id, sessions=None):
    return (sessions if sessions is not None else list_sessions()).get(session_id, "unknown")


def stop(session_id, cfg=None):
    """Stop a session. With a cfg and `agents.remove_finished` (default on), also drop it from `claude agents`;
    the conversation stays and tq resumes it by `runs.session_uuid`."""
    subprocess.run(["claude", "stop", session_id], capture_output=True)
    if cfg is not None and cfg.get("agents", {}).get("remove_finished", True):
        subprocess.run(["claude", "rm", session_id], capture_output=True)


def ask(cfg, *, cwd, prompt, schema, model, effort):
    """One non-interactive, read-only answer with structured output (`claude -p --json-schema`)."""
    argv = ["claude", "-p", "--model", model, "--effort", effort, "--output-format", "json",
            "--allowed-tools", "Read,Glob,Grep", "--json-schema", json.dumps(schema), prompt]
    p = subprocess.run(argv, cwd=cwd, env=environment(cfg, db="", config=""), capture_output=True, text=True)
    try:
        out = json.loads(p.stdout)
    except json.JSONDecodeError as e:
        raise AgentError((p.stdout + p.stderr).strip()[:500] or "claude -p printed nothing") from e
    if out.get("is_error") or "structured_output" not in out:
        raise AgentError(str(out.get("result") or out)[:500])
    return out["structured_output"]
