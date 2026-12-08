import os
"""Platform registry: config `type` -> class. A platform implements Tracker and/or Vcs (SPEC §7)."""
import re

from tq.platforms import github, gitlab, jira
from tq.platforms.fake import Fake
from tq.platforms.files import Files

REGISTRY = {"files": Files, "fake": Fake, "github": github.GitHub, "gitlab": gitlab.GitLab, "jira": jira.Jira}
WEB_HOST = {"github": github.web_host, "gitlab": gitlab.web_host}
ISSUE_LINK = {"github": github.issue_url, "gitlab": gitlab.issue_url, "jira": jira.issue_url}
ISSUE_URL = re.compile(r"^https?://([^/\s]+)/(.+?)/(?:-/)?issues/(\d+)$")
JIRA_KEY = re.compile(r"^([A-Z][A-Z0-9]+)-\d+$")
PROJECT_REF = re.compile(r"^([\w.-]+(?:/[\w.-]+)+)#(\d+)$")


def events(tracker):
    """tracker.on; PyYAML reads the key `on` as the boolean True (YAML 1.1)."""
    return tracker.get("on") or tracker.get(True) or {}


def token(inst, default_env):
    """API token from the instance's token_env; a clear error instead of an empty auth header."""
    env = inst.get("token_env", default_env)
    if not os.environ.get(env):
        raise PlatformError(f"{env} is not set: export it for tq (and for tq serve)")
    return os.environ[env]


class PlatformError(RuntimeError):
    pass


def ticket_url(cfg, instance, ref):
    """Web URL of a ticket, computed from config alone (no platform object, no token); None if there is none."""
    inst = (cfg.get("instances") or {}).get(instance)
    if not ref or not inst or inst.get("type") not in ISSUE_LINK:
        return None
    try:
        return ISSUE_LINK[inst["type"]](inst, ref)
    except (KeyError, ValueError):
        return None


def get(cfg, name):
    inst = (cfg.get("instances") or {}).get(name)
    if not inst or inst.get("type") not in REGISTRY:
        raise PlatformError(f"instance {name!r} is not configured or has an unsupported type")
    projects = [r.get("project", r["name"]) for r in cfg.get("repos") or [] if r.get("instance") == name]
    return REGISTRY[inst["type"]](name, {"projects": projects, **inst})


def trusted_authors(inst, platform, me=None):
    """Authors whose text may reach agents: the token owner plus the instance's trusted_authors."""
    return {me or platform.me(), *(inst.get("trusted_authors") or [])}


def instance_of_type(cfg, type_):
    for name, inst in (cfg.get("instances") or {}).items():
        if inst.get("type") == type_:
            return name
    raise PlatformError(f"no instance of type {type_!r} configured")


def instance_for_repo(cfg, repo_name):
    """Tracker instance for tickets of a repo: `tracker`, else its VCS instance, else the files instance."""
    repo = next((r for r in cfg.get("repos") or [] if r["name"] == repo_name), None) or {}
    return repo.get("tracker") or repo.get("instance") or instance_of_type(cfg, "files")


def project_of(cfg, repo_name):
    repo = next((r for r in cfg.get("repos") or [] if r["name"] == repo_name), {})
    return repo.get("project", repo_name)


def _by_host(cfg, host):
    for name, inst in (cfg.get("instances") or {}).items():
        if inst.get("type") in WEB_HOST and WEB_HOST[inst["type"]](inst) == host:
            return name
    return None


def resolve(cfg, text):
    """Ticket reference -> (instance, ref), or None if the text is an idea."""
    text = text.strip()
    if re.fullmatch(r"file:[\w.-]+", text):
        return instance_of_type(cfg, "files"), text
    if m := JIRA_KEY.match(text):
        jiras = {n: i for n, i in (cfg.get("instances") or {}).items() if i.get("type") == "jira"}
        inst = next((n for n, i in jiras.items() if m[1] in i.get("project_repos", {})), next(iter(jiras), None))
        return (inst, text) if inst else None
    if m := ISSUE_URL.match(text):
        inst = _by_host(cfg, m[1])
        return (inst, f"{m[2]}#{m[3]}") if inst else None
    if m := PROJECT_REF.match(text):
        repo = next((r for r in cfg.get("repos") or [] if r.get("project") == m[1] and r.get("instance")), None)
        inst = repo["instance"] if repo else next(
            (n for n, i in (cfg.get("instances") or {}).items() if i.get("type") in WEB_HOST), None)
        return (inst, text) if inst else None
    return None


def match_remote(cfg, remote):
    """git remote URL -> (instance or None, project)."""
    m = re.match(r"^(?:[\w-]+@([^:]+):|\w+://(?:[^@/]+@)?([^/]+)/)(.+?)(?:\.git)?/?$", remote.strip())
    if not m:
        return None, None
    return _by_host(cfg, m[1] or m[2]), m[3]
