"""`tq serve`: run each step's tick at its interval. Agents run as `claude --bg` and survive restarts."""
import logging
import time
import traceback

from tq import store
from tq.steps import implement, merge, plan, sync, watch

log = logging.getLogger("tq")


def steps(cfg):
    poll = cfg.get("service", {}).get("poll_interval_s", 60)
    # ponytail: steps run one after another; long checks in implement delay the others. Thread per step if that hurts.
    return [("sync", sync.tick, poll), ("plan", plan.tick, 5), ("implement", implement.tick, 5), ("fix-runs", watch.runs_tick, 5),
            ("watch", watch.tick, poll), ("merge", merge.tick, 5)]


def run_due(db, cfg, step_list, last, now):
    for name, fn, interval in step_list:
        if now - last.get(name, float("-inf")) < interval:
            continue
        last[name] = now
        try:
            fn(db, cfg)
        except Exception:  # one failing step must not stop the others
            log.error("step %s failed:\n%s", name, traceback.format_exc())


RESUME_STATE = {"plan": ("planning", "new"), "implement": ("implementing", "approved")}


def recover(db):
    """At start: a run without a session never started (crash between claim and start).
    Runs with sessions are adopted; the steps' session watching handles exited ones."""
    for run in db.execute("SELECT * FROM runs WHERE result='running' AND session_id IS NULL").fetchall():
        store.update_run(db, run["id"], result="failed")
        task = store.get_task(db, run["task_id"])
        if run["role"] in RESUME_STATE and task["state"] == RESUME_STATE[run["role"]][0]:
            store.transition(db, task["id"], RESUME_STATE[run["role"]][1])


def run(db_path, cfg):
    db, last = store.connect(db_path), {}
    recover(db)
    while True:
        run_due(db, cfg, steps(cfg), last, time.monotonic())
        time.sleep(1)
