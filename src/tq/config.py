"""Config loading. Paths can be overridden by TQ_CONFIG / TQ_DB."""
import os
import re
from importlib.resources import files
from pathlib import Path

import yaml

EXAMPLE = files("tq") / "config.example.yaml"
SECRET = re.compile(r".*_(TOKEN|SECRET|KEY|PASSWORD|PAT|CREDENTIALS)$")


def env_names(cfg):
    """The variable names of every instances.*.*_env key."""
    return {v for inst in cfg.get("instances", {}).values() for k, v in inst.items() if k.endswith("_env")}


def clean_env(cfg, keep=()):
    """os.environ without the instances' *_env variables and without secret-looking names (except prefixes in keep)."""
    named = env_names(cfg)
    return {k: v for k, v in os.environ.items()
            if k not in named and (k.startswith(tuple(keep)) or not SECRET.match(k))}


def path():
    return Path(os.environ.get("TQ_CONFIG", "~/.config/tq/config.yaml")).expanduser()


def repos_file():
    """Repos added with `tq repo add` live here, so the hand-written config keeps its comments."""
    return path().parent / "repos.yaml"


def load():
    p = path()
    cfg = yaml.safe_load(p.read_text() if p.exists() else EXAMPLE.read_text()) or {}
    added = yaml.safe_load(repos_file().read_text()) if repos_file().exists() else []
    cfg["repos"] = (cfg.get("repos") or []) + (added or [])
    validate(cfg)
    return cfg


class ConfigError(ValueError):
    pass


# ponytail: prefix list, not a shell parser. It catches the obvious entries in an old or hand-written
# allowlist; the real boundary is agents.claude_settings.sandbox (Claude's bwrap) or agents.sandbox (an isolated tq and Claude background service).
RUNS_CODE = {"uv", "npm", "npx", "pnpm", "yarn", "make", "pytest", "python", "node", "bash", "sh"}
RUNS_CODE_PREFIX = ("git rebase", "git config", "git -c", "git --git-dir", "git --exec-path")
SAFE_PREFIX = ("git rebase --continue", "git rebase --abort")


def unsafe(entry):
    """True when an allowed_tools entry lets an agent run repository code or change git config."""
    if entry in ("Bash", "Bash(*)"):
        return True
    m = re.fullmatch(r"Bash\((.*)\)", entry)
    if not m:
        return False
    cmd = m[1]
    cmd = re.sub(r"^git -C \S+ ", "git ", cmd)   # check `git -C <dir> x` like `git x`
    if cmd.rstrip("* ") in ("", "git", "git -C"):
        return True
    if cmd.startswith(SAFE_PREFIX):
        return False
    word = re.sub(r"[\d.*]+$", "", cmd.split()[0])  # python3, pytest*
    return word in RUNS_CODE or cmd.startswith(RUNS_CODE_PREFIX)


def validate(cfg):
    """Without agents.sandbox, refuse allowlist entries that run code. Lists every bad entry at once."""
    agents = cfg.get("agents") or {}
    if agents.get("sandbox") or ((agents.get("claude_settings") or {}).get("sandbox") or {}).get("enabled"):
        return
    bad = [e for e in agents.get("allowed_tools") or [] if unsafe(str(e))]
    if bad:
        raise ConfigError("\n".join([f'agents.allowed_tools: "{e}" runs repository code as you.' for e in bad] + [
            "Remove these entries, or turn on agents.claude_settings.sandbox (needs bwrap and socat), "
            "or set agents.sandbox: true after you isolate tq (see README, Security notes)."]))


def db_path(cfg):
    return Path(os.environ.get("TQ_DB") or cfg.get("service", {}).get("db", "~/.tq/tq.db")).expanduser()


def repos(cfg):
    """Configured repos by name, with expanded paths."""
    return {r["name"]: {**r, "path": Path(r["path"]).expanduser()} for r in cfg.get("repos") or []}


def worktrees(cfg):
    return Path(cfg.get("service", {}).get("worktrees", "~/.tq/worktrees")).expanduser()


def session_dir(cfg, session):
    """Plain folder an agent session starts in. Claude Code only trusts it through its parent
    (~/.tq/worktrees) because it is not a git root; the git worktrees live inside it."""
    return worktrees(cfg) / session


def worktree(cfg, session, repo_name):
    return session_dir(cfg, session) / repo_name


def model(cfg, role):
    m = cfg.get("models", {}).get(role, {})
    return m.get("model", "sonnet"), m.get("effort", "medium")
