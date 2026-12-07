"""Triage: a read-only agent looks once at a task whose automatic retries are used up and says what it needs
(`tq diagnose`). One triage per episode (since the last `tq retry`), so a task cannot loop between retry and triage."""
import logging
from datetime import UTC, datetime, timedelta

from tq import agents, config, recovery, store
from tq.steps.common import db_file, guarded, may_start, notes, render, untrusted

log = logging.getLogger("tq")
TOOLS = "Bash,Read,Glob,Grep"   # no Edit, Write, Task or WebSearch; Bash stays for `tq` (the prompt allows nothing else)
MAX_AGE = timedelta(minutes=15)   # a triage run without a verdict after this long is failed


def session(task_id):
    return f"triage-{task_id}"


def due(db, cfg):
    retries = (cfg.get("recovery") or {}).get("retries", 3)
    causes = ",".join("?" * len(recovery.TRANSIENT))
    return db.execute(f"""SELECT t.* FROM tasks t WHERE t.attention IS NOT NULL AND t.paused=0
                          AND t.cause IN ({causes}) AND t.attempts > ? AND t.state NOT IN {tuple(store.TERMINAL)}
                          AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.task_id=t.id AND r.role='triage' AND r.id > t.run_floor)
                          ORDER BY t.priority, t.id""", (*sorted(recovery.TRANSIENT), retries)).fetchall()


def start(db, cfg, task):
    run_id = db.execute("INSERT INTO runs (task_id, role, started_at) VALUES (?,?,?)",
                        (task["id"], "triage", store.now())).lastrowid
    try:
        cwd = config.session_dir(cfg, session(task["id"]))
        cwd.mkdir(parents=True, exist_ok=True)
        model, effort = config.model(cfg, "triage")
        store.update_run(db, run_id, model=model)
        runs = "\n".join(f"- run {r['id']} {r['role']}: {r['result']}" for r in db.execute(
            "SELECT * FROM runs WHERE task_id=? AND role!='triage' ORDER BY id DESC LIMIT 6", (task["id"],))) or "(none)"
        sid, uuid = agents.start(
            cfg, cwd=cwd, run_id=run_id, db=db_file(db), config=config.path(),
            name=f"tq#{task['id']} triage · {task['title'][:40]}", model=model, effort=effort, tools=TOOLS,
            prompt=render("triage", task_id=task["id"], title=task["title"], state=task["state"], cause=task["cause"],
                          attempts=task["attempts"], error=untrusted(task["error"]), notes=notes(db, task["id"]), runs=runs))
        store.update_run(db, run_id, session_id=sid, session_uuid=uuid)
    except Exception as e:
        store.update_run(db, run_id, result="failed")   # no second triage before `tq retry`: tell the user why
        db.execute("INSERT INTO notes (task_id, run_id, text, created_at) VALUES (?,?,?,?)",
                   (task["id"], run_id, f"triage could not start: {e}"[:500], store.now()))
        raise


def watch(db, cfg):
    """Stop finished triage sessions; fail one that went idle or too old without a verdict."""
    finished = db.execute("SELECT * FROM runs WHERE role='triage' AND result='done' AND session_id IS NOT NULL").fetchall()
    for run in finished:
        agents.stop(run["session_id"], cfg)
        store.update_run(db, run["id"], result="stopped")
    running = [r for r in store.running_runs(db, "triage") if r["session_id"]]
    if not running:
        return
    try:
        sessions = agents.list_sessions()
    except agents.AgentError as e:
        log.warning("session list skipped: %s", e)
        return
    for run in running:
        age = datetime.now(UTC) - datetime.fromisoformat(run["started_at"])
        if agents.status(run["session_id"], sessions) in ("waiting", "exited") or age > MAX_AGE:
            # the attention stays: the user decides. Only a run still running: a verdict may have just come in
            if db.execute("UPDATE runs SET result='failed', ended_at=? WHERE id=? AND result='running'",
                          (store.now(), run["id"])).rowcount:
                agents.stop(run["session_id"], cfg)


def tick(db, cfg):
    watch(db, cfg)
    free = cfg.get("limits", {}).get("triage", 1) - len(store.running_runs(db, "triage"))
    for task in due(db, cfg):
        if free <= 0 or not may_start(db, cfg):
            break
        guarded(db, cfg, "triage", task["id"], None, start, db, cfg, dict(task))
        free -= 1
