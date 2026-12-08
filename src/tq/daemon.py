"""`tq serve`: run each step's tick at its interval. Agents run as `claude --bg` and survive restarts."""
import fcntl
import logging
import time
import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tq import health, recovery, store
from tq.steps import common, implement, merge, plan, sync, triage, watch

log = logging.getLogger("tq")
# ponytail: only the single-threaded daemon creates runs and a start never takes this long;
# make it configurable if a second writer appears
STALE_START = timedelta(minutes=10)


def steps(cfg):
    poll = cfg.get("service", {}).get("poll_interval_s", 60)
    # ponytail: steps run one after another; long checks in implement delay the others. Thread per step if that hurts.
    return [("rate-limit", resume_rate_limited, 5), ("health", check_health, 60), ("triage", triage.tick, 5), ("sync", sync.tick, poll), ("plan", plan.tick, 5), ("implement", implement.tick, 5), ("fix-runs", watch.runs_tick, 5),
            ("watch", watch.tick, poll), ("merge", merge.tick, 5),
            ("sweep", lambda db, cfg: recover(db, STALE_START), 60)]


def run_due(db, cfg, step_list, last, now):
    for name, fn, interval in step_list:
        if now - last.get(name, float("-inf")) < interval:
            continue
        last[name] = now
        try:
            fn(db, cfg)
        except Exception:  # one failing step must not stop the others
            log.error("step %s failed:\n%s", name, traceback.format_exc())


RATE_LIMIT_RESUME = "You stopped at a rate limit. Continue where you stopped; run tq done when you are finished."


ENV_RESUME = "The environment works again (Bash and network). Continue where you stopped; run tq done when you are finished."


def check_health(db, cfg):
    """End an environment hold when its check passes, then resume the sessions that waited on it."""
    for run_id in health.tick(db, cfg):
        run = db.execute("SELECT * FROM runs WHERE id=? AND result='running'", (run_id,)).fetchone()
        if run:
            common.guarded(db, cfg, "resume", run_id, run["task_id"], resume, db, cfg, dict(run), ENV_RESUME)


def resume(db, cfg, run, message=RATE_LIMIT_RESUME):
    fn = {"plan": plan.resume, "implement": implement.resume}.get(run["role"], watch.resume_fix)
    # running first: a fast agent's `tq done` must find a running run
    store.update_run(db, run["id"], result="running", ended_at=None)
    try:
        fn(db, cfg, run, message)
    except Exception:
        store.update_run(db, run["id"], result="rate_limited")
        raise


def resume_rate_limited(db, cfg):
    """Resume rate-limited runs, oldest first, once starts are allowed again. Goes before any new claim."""
    for run in db.execute(f"""SELECT r.* FROM runs r JOIN tasks t ON t.id=r.task_id
                              WHERE r.result='rate_limited' AND t.state NOT IN {tuple(store.TERMINAL)}
                              AND t.paused=0 AND t.attention IS NULL ORDER BY r.id""").fetchall():
        if common.start_blocker(db, cfg):
            return
        common.guarded(db, cfg, "resume", run["id"], run["task_id"], resume, db, cfg, dict(run))


RESUME_STATE = {"plan": ("planning", "new"), "implement": ("implementing", "approved")}


def recover(db, older_than=timedelta(0)):
    """A run without a session never started (crash between claim and start, or a failed start).
    At startup older_than=0 takes all; the sweep takes only runs older than STALE_START.
    Runs with sessions are adopted; the steps' session watching handles exited ones."""
    cutoff = (datetime.now(UTC) - older_than).isoformat(timespec="seconds")
    for run in db.execute("SELECT * FROM runs WHERE result='running' AND session_id IS NULL AND started_at <= ?",
                          (cutoff,)).fetchall():
        store.update_run(db, run["id"], result="failed")
        if run["role"] == "triage":   # no task state to reset; the user already has the attention
            continue
        task = store.get_task(db, run["task_id"])
        if run["role"] in RESUME_STATE and task["state"] == RESUME_STATE[run["role"]][0]:
            store.transition(db, task["id"], RESUME_STATE[run["role"]][1])
        recovery.fail(db, None, task["id"], f"run {run['id']} ({run['role']}) never got a session", "no_session")


def lock(db_path):
    """Exclusive lock on <db_path>.lock; None if another daemon holds it. The OS drops it when we die."""
    path = Path(f"{db_path}.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    return f


def run(db_path, cfg):
    db, last = store.connect(db_path), {}
    recover(db)
    while True:
        run_due(db, cfg, steps(cfg), last, time.monotonic())
        time.sleep(1)
