"""Config loading. Paths can be overridden by TQ_CONFIG / TQ_DB."""
import os
from importlib.resources import files
from pathlib import Path

import yaml

EXAMPLE = files("tq") / "config.example.yaml"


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
    return cfg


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
