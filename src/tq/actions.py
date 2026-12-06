"""User and agent actions. CLI and web call these; they hold no logic of their own."""
import os

from tq import config, plan, store


class Invalid(ValueError):
    pass


class NotFound(LookupError):
    pass


def add(db, text, *, priority="P2", proposed=False, source=None, repo=None):
    text = text.strip()
    if not text:
        raise Invalid("input is empty")
    if source is None:
        run_id = os.environ.get("TQ_RUN_ID")
        source = f"agent:{run_id}" if run_id else "user"
    title = text.splitlines()[0][:120]
    if proposed:
        open_states = tuple(set(store.STATES) - store.TERMINAL)
        dup = db.execute(f"SELECT id FROM tasks WHERE source=? AND title=? AND state IN ({','.join('?' * len(open_states))})",
                         (source, title, *open_states)).fetchone()
        if dup:
            raise Invalid(f"duplicate of open task {dup[0]}")
    return store.add_task(db, title=title, body=text, source=source, priority=priority, repo=repo,
                          state="proposed" if proposed else "new")


def current_run(db):
    run = store.get_run(db, int(os.environ.get("TQ_RUN_ID") or 0))
    if not run:
        raise Invalid("TQ_RUN_ID does not name a run; agent commands only work inside a tq session")
    return run


def submit_plan(db, cfg, text):
    """Agent: validate and store the plan of the current run's task."""
    run = current_run(db)
    task = store.get_task(db, run["task_id"])
    if task["state"] != "planning":
        raise Invalid(f"task {task['id']} is {task['state']}, not planning")
    try:
        plan.parse(text, set(config.repos(cfg)))
    except plan.PlanError as e:
        raise Invalid("plan is invalid:\n" + "\n".join(f"- {p}" for p in e.problems)) from e
    store.update_task(db, task["id"], plan_md=text, attention=None)
    store.transition(db, task["id"], "planned")
    store.update_run(db, run["id"], result="done")


ACTIONS = {"accept": "new", "reject": "rejected"}


def act(db, task_id, action):
    if action not in ACTIONS:
        raise Invalid(f"unknown action {action}")
    if not store.get_task(db, task_id):
        raise NotFound(f"task {task_id} not found")
    if action in ("accept", "reject") and store.get_task(db, task_id)["state"] != "proposed":
        raise Invalid(f"task {task_id} is not in the inbox")
    try:
        store.transition(db, task_id, ACTIONS[action])
    except store.InvalidTransition as e:
        raise Invalid(str(e)) from e
