"""What a failure means and what tq does next. A transient failure retries with backoff and asks the user only
when the tries are used up (SPEC.md, "Recovery"). `attention` stays the "needs you" gate; a task in backoff has
none and a future `retry_at`."""
import json
import re
from datetime import UTC, datetime, timedelta

from tq import store

WAITING = "waiting for you: claude attach "   # attention text of an idle agent session (steps/common.py)
TRANSIENT = {"start_failed", "agent_exited", "no_session"}
# Error text -> environment cause (first match wins). The login text is Claude's own (measured 2026-12-08); the
# network texts are the common Python/httpx ones and are NOT measured against a real VPN outage.
ENV_PATTERNS = (
    ("env_sandbox", r"apply-seccomp|nested userns|without a working sandbox|bwrap:"),
    ("env_auth", r"Not logged in|Please run /login"),
    ("env_token", r"\w+ is not set: export it"),
    ("env_network", r"ConnectError|ConnectTimeout|Name or service not known|Temporary failure in name resolution"
                    r"|Network is unreachable|No route to host"),
)


def classify(text):
    """The environment cause a failure text shows, or None."""
    return next((cause for cause, pattern in ENV_PATTERNS if re.search(pattern, text or "")), None)


def current_hold(db):
    raw = store.get_meta(db, "env_hold")
    return json.loads(raw) if raw else None


def hold(db, cause, reason, runs=()):
    """No new agent starts until the health check of `cause` passes. The first hold stays; runs add up."""
    h = current_hold(db) or {"cause": cause, "causes": [], "reason": reason[:300], "since": store.now(), "runs": []}
    h["causes"] = sorted({*h["causes"], cause})   # it ends when the checks of all of them pass
    h["runs"] = sorted({*h["runs"], *runs})
    store.set_meta(db, "env_hold", json.dumps(h))


def clear_hold(db):
    store.set_meta(db, "env_hold", None)


def fail(db, cfg, task_id, text, cause):
    """A transient failure of a task. Another cause starts the count again. An environment failure holds all
    new starts instead and counts no try: the task waits with the others."""
    if env := classify(text):
        hold(db, env, text)
        store.update_task(db, task_id, error=text[:500])
        return
    conf = (cfg or {}).get("recovery") or {}
    retries, backoff = conf.get("retries", 3), conf.get("backoff_min") or [1, 5, 30]
    task = store.get_task(db, task_id)
    attempts = (task["attempts"] if task["cause"] == cause else 0) + 1
    if attempts > retries:
        store.update_task(db, task_id, cause=cause, attempts=attempts, retry_at=None, error=text[:500],
                          attention=f"{text[:300]} (tried {retries}x)")
        return
    wait = timedelta(minutes=backoff[min(attempts - 1, len(backoff) - 1)])
    fields = {"attention": None} if (task["attention"] or "").startswith(WAITING) else {}   # the session is gone
    store.update_task(db, task_id, cause=cause, attempts=attempts, error=text[:500],
                      retry_at=(datetime.now(UTC) + wait).isoformat(timespec="seconds"), **fields)
