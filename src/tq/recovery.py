"""What a failure means and what tq does next. A transient failure retries with backoff and asks the user only
when the tries are used up (SPEC.md, "Recovery"). `attention` stays the "needs you" gate; a task in backoff has
none and a future `retry_at`."""
from datetime import UTC, datetime, timedelta

from tq import store

WAITING = "waiting for you: claude attach "   # attention text of an idle agent session (steps/common.py)
TRANSIENT = {"start_failed", "agent_exited", "no_session"}


def fail(db, cfg, task_id, text, cause):
    """A transient failure of a task. Another cause starts the count again."""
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
