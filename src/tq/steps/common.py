"""Shared step logic: session watching, prompts, tracker events."""
import logging
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from string import Template

from tq import platforms, store, usage

WAITING = "waiting for you: claude attach "
MAX_FAILURES = 2
log = logging.getLogger("tq")


def fail_start(db, run_id, task_id, e, back_state=None):
    """A start after claim failed: fail the run, move the task back, show the error."""
    log.error("run %s: start failed", run_id, exc_info=e)
    store.update_run(db, run_id, result="failed")
    if back_state:
        store.transition(db, task_id, back_state)
    store.update_task(db, task_id, attention=f"{type(e).__name__}: {e}"[:500])


def db_file(db):
    return db.execute("PRAGMA database_list").fetchone()[2]


def render(name, **values):
    return Template((files("tq") / "prompts" / f"{name}.md").read_text()).safe_substitute(**values)


def notes(db, task_id):
    rows = db.execute("SELECT text FROM notes WHERE task_id=? ORDER BY id", (task_id,))
    return "\n".join(f"- {r[0]}" for r in rows) or "(none)"


def watch(db, run, session, *, back_state=None):
    """React to the session state of a running run. Exited without `tq done` -> retry once, then needs_user.
    back_state=None (PR fix runs) leaves the task state alone and ignores MAX_FAILURES:
    fix runs are limited by fix_rounds_per_pr."""
    task = store.get_task(db, run["task_id"])
    if session == "running":
        if (task["attention"] or "").startswith(WAITING):
            store.update_task(db, task["id"], attention=None)
    elif session == "waiting":
        store.update_task(db, task["id"], attention=WAITING + run["session_id"])
    else:
        store.update_run(db, run["id"], result="failed")
        if not back_state:
            if (task["attention"] or "").startswith(WAITING):
                store.update_task(db, task["id"], attention=None)
            return
        store.transition(db, task["id"], back_state)
        failures = db.execute("SELECT COUNT(*) FROM runs WHERE task_id=? AND role=? AND result='failed'",
                              (task["id"], run["role"])).fetchone()[0]
        store.update_task(db, task["id"], attention=f"{run['role']} failed {failures}x; check `claude agents`"
                          if failures >= MAX_FAILURES else None)


def emit(db, cfg, task, event):
    """Tracker event; a failure is recorded on the task and never stops the work."""
    if not task["ext_ref"]:
        return
    try:
        platforms.get(cfg, task["instance"]).emit(task["ext_ref"], event)
    except Exception as e:  # noqa: BLE001 – any tracker problem is cosmetic here
        store.update_task(db, task["id"], error=f"tracker event {event}: {e}"[:500])


def may_start(db, cfg):
    """New agent sessions only when not paused and below the usage threshold."""
    if store.get_meta(db, "paused"):
        return False
    u = usage.usage()
    limit = cfg.get("limits", {}).get("stop_new_sessions_at_pct", 90)
    return not (u and max(u.session_pct, u.weekly_pct) >= limit)


def guarded(db, cfg, kind, item_id, task_id, fn, *args):
    """Run fn(*args) for one item of a tick. A failure never stops the tick:
    error on the task, backoff, attention at the cap. Skips items in backoff or at the cap.
    Returns fn's result, None when skipped or failed."""
    key = (kind, str(item_id))
    row = db.execute("SELECT count, next_at, error FROM failures WHERE kind=? AND item_id=?", key).fetchone()
    cap = cfg.get("workflow", {}).get("item_retries", 5)
    if row and (row[0] >= cap or row[1] > store.now()):
        return
    try:
        result = fn(*args)
    except Exception as e:  # noqa: BLE001 – one item must not stop the others
        count = (row[0] if row else 0) + 1
        # ponytail: fixed backoff 60 s doubling up to 1 h; make it configurable if a platform needs other timing
        next_at = (datetime.now(UTC) + timedelta(seconds=min(60 * 2 ** (count - 1), 3600))).isoformat(timespec="seconds")
        error = f"{kind} {item_id} failed {count}x: {e}"[:500]
        db.execute("INSERT OR REPLACE INTO failures VALUES (?, ?, ?, ?, ?, ?)", (*key, task_id, count, next_at, error))
        log.warning("%s", error)
        if task_id is not None:
            store.update_task(db, task_id, error=error, **({"attention": error} if count >= cap else {}))
        return
    if row:
        db.execute("DELETE FROM failures WHERE kind=? AND item_id=?", key)
        if task_id is not None:
            db.execute("UPDATE tasks SET error=NULL WHERE id=? AND error=?", (task_id, row[2]))
    return result
