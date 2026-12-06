"""Shared step logic: session watching, prompts, tracker events."""
from importlib.resources import files
from string import Template

from tq import platforms, store, usage

WAITING = "waiting for you: claude attach "
MAX_FAILURES = 2


def db_file(db):
    return db.execute("PRAGMA database_list").fetchone()[2]


def render(name, **values):
    return Template((files("tq") / "prompts" / f"{name}.md").read_text()).safe_substitute(**values)


def notes(db, task_id):
    rows = db.execute("SELECT text FROM notes WHERE task_id=? ORDER BY id", (task_id,))
    return "\n".join(f"- {r[0]}" for r in rows) or "(none)"


def watch(db, run, session, *, back_state=None):
    """React to the session state of a running run. Exited without `tq done` -> retry once, then needs_user.
    back_state=None (PR fix runs) leaves the task state alone."""
    task = store.get_task(db, run["task_id"])
    if session == "running":
        if (task["attention"] or "").startswith(WAITING):
            store.update_task(db, task["id"], attention=None)
    elif session == "waiting":
        store.update_task(db, task["id"], attention=WAITING + run["session_id"])
    else:
        store.update_run(db, run["id"], result="failed")
        if back_state:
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
