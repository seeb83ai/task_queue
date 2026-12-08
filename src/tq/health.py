"""Environment health: the check that ends an environment hold, and the probe for an idle agent session."""
import os
import socket
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

from tq import agents, config, recovery, store

# ponytail: the probe is a blocking claude call (up to agents.PROBE_TIMEOUT) inside a tick; move it to a thread if it stalls other steps
PROBE_EVERY = timedelta(minutes=10)   # an idle session may only ask a question: do not probe on every tick


def instances(cfg):
    """The configured instances that a repo uses."""
    names = {r.get("instance") for r in config.repos(cfg).values()}
    return {n: i for n, i in (cfg.get("instances") or {}).items() if n in names}


def check(db, cfg, cause):
    """None when the environment of `cause` works, else why not."""
    if cause == "env_token":
        missing = sorted({i["token_env"] for i in instances(cfg).values() if i.get("token_env") and not os.environ.get(i["token_env"])})
        return f"{', '.join(missing)} not set" if missing else None
    if cause == "env_network":
        down = []
        for i in instances(cfg).values():
            url = urlparse(i.get("url") or "")
            if not url.hostname:
                continue
            host = url.hostname
            try:
                socket.create_connection((host, url.port or (80 if url.scheme == "http" else 443)), timeout=5).close()
            except OSError:
                down.append(host)
        return f"cannot reach {', '.join(down)}" if down else None
    path = db.execute("PRAGMA database_list").fetchone()[2]   # env_sandbox, env_auth: one real claude call
    return agents.probe_sandbox(cfg, path, config.path(), always=True)


def on_waiting(db, cfg, run):
    """An idle session may be one whose Bash cannot start. Probe (at most every PROBE_EVERY) and hold if it fails.
    Only the run that found the failure is resumed when the hold ends: others may ask the user a real question."""
    if recovery.current_hold(db):
        return
    last = store.get_meta(db, "probe_at")
    if last and last > (datetime.now(UTC) - PROBE_EVERY).isoformat(timespec="seconds"):
        return
    store.set_meta(db, "probe_at", store.now())
    reason = check(db, cfg, "env_sandbox")
    if reason:
        recovery.hold(db, recovery.classify(reason) or "env_sandbox", reason, runs=[run["id"]])


def tick(db, cfg):
    """Clear the hold when its check passes. Returns the runs that waited on it (the daemon resumes them)."""
    h = recovery.current_hold(db)
    if not h or any(check(db, cfg, cause) for cause in h["causes"]):
        return []
    recovery.clear_hold(db)
    return h["runs"]
