"""Step 2: plan `new` tasks with a (possibly interactive) background agent."""
from importlib.resources import files
from string import Template

from tq import agents, config, git, store

WAITING = "waiting for you: claude attach "
MAX_FAILURES = 2
MODE_RULES = {
    "full": "Then interview the user relentlessly (grill-me): walk every branch of the design, one question at a time, each with your recommended answer.",
    "light": "Then ask the user only the questions you could not answer yourself, one at a time, each with your recommended answer. With no open questions, write the plan directly.",
}


def db_file(db):
    return db.execute("PRAGMA database_list").fetchone()[2]


def worktree_path(cfg, repo_name, task_id):
    return config.worktrees(cfg) / repo_name / f"plan-{task_id}"


def task_repos(cfg, task):
    repos = config.repos(cfg)
    names = [task["repo"]] if task["repo"] else list(repos)
    if not names or any(n not in repos for n in names):
        raise agents.AgentError(f"no configured repo for this task (repo={task['repo']!r}); use `tq repo add`")
    return [repos[n] for n in names]


def prompt(db, task, wts, plan_file):
    notes = [r["text"] for r in db.execute("SELECT text FROM notes WHERE task_id=? ORDER BY id", (task["id"],))]
    return Template((files("tq") / "prompts" / "plan.md").read_text()).safe_substitute(
        task_id=task["id"], title=task["title"], ext_ref=task["ext_ref"] or "(none, idea)", body=task["body"],
        notes="\n".join(f"- {n}" for n in notes) or "(none)",
        repos="\n".join(f"- {name}: {path}" for name, path in wts),
        mode_rule=MODE_RULES.get(task["plan_mode"], MODE_RULES["light"]), plan_file=plan_file)


def start(db, cfg, task, run_id):
    repos = task_repos(cfg, task)
    wts = [(r["name"], git.worktree(r["path"], worktree_path(cfg, r["name"], task["id"]),
                                    ref=f"origin/{r.get('default_branch', 'main')}")) for r in repos]
    model, effort = config.model(cfg, "plan")
    return agents.start(
        cfg, cwd=wts[0][1], run_id=run_id, db=db_file(db), config=config.path(),
        name=f"tq#{task['id']} plan · {task['title'][:40]}", model=model, effort=effort,
        add_dirs=[p for _, p in wts[1:]], prompt=prompt(db, task, wts, wts[0][1] / "TQ_PLAN.md"))


def watch(db, run, session):
    task = store.get_task(db, run["task_id"])
    if session == "running":
        if (task["attention"] or "").startswith(WAITING):
            store.update_task(db, task["id"], attention=None)
    elif session == "waiting":
        store.update_task(db, task["id"], attention=WAITING + run["session_id"])
    else:  # exited / unknown without a submitted plan
        store.update_run(db, run["id"], result="failed")
        store.transition(db, task["id"], "new")
        failures = db.execute("SELECT COUNT(*) FROM runs WHERE task_id=? AND role='plan' AND result='failed'",
                              (task["id"],)).fetchone()[0]
        store.update_task(db, task["id"], attention=f"planning failed {failures}x; check `claude agents`"
                          if failures >= MAX_FAILURES else None)


def cleanup(db, cfg):
    """Stop finished plan sessions and remove their worktrees."""
    for run in db.execute("""SELECT r.* FROM runs r WHERE r.role='plan' AND r.result!='running'
                             AND NOT EXISTS (SELECT 1 FROM runs x WHERE x.task_id=r.task_id AND x.result='running')"""):
        task = store.get_task(db, run["task_id"])
        for name, repo in config.repos(cfg).items():
            path = worktree_path(cfg, name, task["id"])
            if path.exists():
                if run["session_id"]:
                    agents.stop(run["session_id"])
                git.remove(repo["path"], path)


def tick(db, cfg):
    running = store.running_runs(db, "plan")
    sessions = agents.list_sessions() if running else {}
    for run in running:
        if run["session_id"]:
            watch(db, run, agents.status(run["session_id"], sessions))
    cleanup(db, cfg)

    free = cfg.get("limits", {}).get("plan", 2) - len(store.running_runs(db, "plan"))
    candidates = db.execute("""SELECT id FROM tasks WHERE state='new' AND kind='task' AND attention IS NULL
                               AND paused=0 AND plan_mode!='none' ORDER BY priority, created_at, id LIMIT ?""",
                            (max(free, 0),)).fetchall()
    for (task_id,) in candidates:
        run_id = store.claim(db, task_id, from_state="new", to_state="planning", role="plan")
        if run_id is None:
            continue
        try:
            store.update_run(db, run_id, session_id=start(db, cfg, store.get_task(db, task_id), run_id))
        except (agents.AgentError, git.GitError) as e:
            store.update_run(db, run_id, result="failed")
            store.transition(db, task_id, "new")
            store.update_task(db, task_id, attention=str(e)[:500])
