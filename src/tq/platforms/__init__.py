"""Platform registry: config `type` -> class. A platform implements Tracker and/or Vcs (SPEC §7)."""
from tq.platforms.fake import Fake
from tq.platforms.files import Files

REGISTRY = {"files": Files, "fake": Fake}


class PlatformError(RuntimeError):
    pass


def get(cfg, name):
    inst = (cfg.get("instances") or {}).get(name)
    if not inst or inst.get("type") not in REGISTRY:
        raise PlatformError(f"instance {name!r} is not configured or has an unsupported type")
    return REGISTRY[inst["type"]](name, inst)


def instance_of_type(cfg, type_):
    for name, inst in (cfg.get("instances") or {}).items():
        if inst.get("type") == type_:
            return name
    raise PlatformError(f"no instance of type {type_!r} configured")


def instance_for_repo(cfg, repo_name):
    """Tracker instance for tickets of a repo: its own instance, else the files instance."""
    repo = next((r for r in cfg.get("repos") or [] if r["name"] == repo_name), None)
    return (repo or {}).get("instance") or instance_of_type(cfg, "files")
