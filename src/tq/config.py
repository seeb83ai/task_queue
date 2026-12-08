"""Config loading. Paths can be overridden by TQ_CONFIG / TQ_DB."""
import os
import re
from importlib.resources import files
from pathlib import Path

import yaml

EXAMPLE = files("tq") / "config.example.yaml"
SECRET = re.compile(r".*_(TOKEN|SECRET|KEY|KEY_ID|PASSWORD|PAT|CREDENTIALS)$", re.I)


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


# Files that hold logins. Hidden from repo checks (bwrap) and from agents' Bash (sandbox denyRead).
CREDENTIAL_PATHS = ("~/.ssh", "~/.gnupg", "~/.netrc", "~/.git-credentials", "~/.config/git/credentials", "~/.config/gh",
                    "~/.config/glab-cli", "~/.claude", "~/.claude.json", "~/.docker", "~/.aws", "~/.kube",
                    "~/.config/gcloud", "~/.pypirc")


def token_hosts(cfg):
    """Hosts where an instance token works: the API host, and for api.<x> also <x> (git over https)."""
    hosts = set()
    for inst in (cfg.get("instances") or {}).values():
        if inst.get("type") == "files":
            continue
        url = inst.get("url") or ("https://api.github.com" if inst.get("type") == "github" else None)
        if not url:
            continue
        h = re.sub(r"^\w+://", "", url).split("/")[0].split(":")[0].lower()
        hosts |= {h, h[4:]} if h.startswith("api.") else {h}
    return hosts


def opens(d, h):
    return d == "*" or d == h or (d.startswith("*.") and (h == d[2:] or h.endswith(d[1:])))


PRIORITIES = ("P0", "P1", "P2", "P3")


def default_priority(cfg):
    return ((cfg or {}).get("priority") or {}).get("default") or "P2"


def draft_until_green(cfg):
    return ((cfg or {}).get("workflow") or {}).get("pr_draft_until_ci_green", True) is not False


def validate(cfg):
    """Refuse sandbox allowedDomains that open a host where an instance token works. Lists every bad entry."""
    offline = [r.get("name") for r in cfg.get("repos") or [] if r.get("check_network", True) is False]
    if offline and not (cfg.get("workflow") or {}).get("check_sandbox", True):
        raise ConfigError(f"repos {', '.join(map(str, offline))}: check_network: false needs the check sandbox. "
                          "Set workflow.check_sandbox: true or remove check_network: false.")
    if default_priority(cfg) not in PRIORITIES:
        raise ConfigError(f"priority.default: {default_priority(cfg)!r} must be one of P0, P1, P2, P3")
    sb = ((cfg.get("agents") or {}).get("claude_settings") or {}).get("sandbox") or {}
    domains = [str(d).lower() for d in (sb.get("network") or {}).get("allowedDomains") or []]
    hosts = sorted(token_hosts(cfg))
    bad = {d: h for d in domains for h in reversed(hosts) if opens(d, h)}   # one line per entry
    if bad:
        raise ConfigError("\n".join(f'agents.claude_settings.sandbox.network.allowedDomains: "{d}" opens {h}, '
                                     "where your token works." for d, h in bad.items()))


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
