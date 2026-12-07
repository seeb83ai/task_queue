"""Step 2: plan `new` tasks with a (possibly interactive) background agent."""
import shutil

from tq import actions, agents, config, git, store
from tq.steps.common import db_file, fail_start, guarded, may_start, over_task_cap, notes, render, untrusted, watch, watch_runs
MODE_RULES = {
    "full": "Then interview the user relentlessly (grill-me): walk every branch of the design, one question at a time, each with your recommended answer.",
    "light": "Then ask the user only the questions you could not answer yourself, one at a time, each with your recommended answer. With no open questions, write the plan directly.",
}

OPEN = ("planning", "planned", "approved", "implementing", "in_review", "mergeable")   # WIP: max_open_tasks


def session(task_id):
    return f"plan-{task_id}"


def worktree_path(cfg, repo_name, task_id):
    return config.worktree(cfg, session(task_id), repo_name)


def task_repos(cfg, task):
    repos = config.repos(cfg)
    # ponytail: an idea without --repo gets a worktree of every repo; fine for a handful, pick repos by
    # tracker project or ask the user first if the repo list grows large
    names = [task["repo"]] if task["repo"] else list(repos)
    if not names or any(n not in repos for n in names):
        raise agents.AgentError(f"no configured repo for this task (repo={task['repo']!r}); use `tq repo add`")
    return [repos[n] for n in names]


def prompt(db, task, wts, plan_file):
    return render(
        "plan", task_id=task["id"], title=task["title"], ext_ref=task["ext_ref"] or "(none, idea)",
        body=untrusted(f"{task['title']}\n\n{task['body']}"),
        notes=notes(db, task["id"]),
        repos="\n".join(f"- {name}: {path}" for name, path in wts),
        mode_rule=MODE_RULES.get(task["plan_mode"], MODE_RULES["light"]), plan_file=plan_file)


def start(db, cfg, task, run_id):
    repos = task_repos(cfg, task)
    wts = [(r["name"], git.worktree(r["path"], worktree_path(cfg, r["name"], task["id"]),
                                    ref=f"origin/{r.get('default_branch', 'main')}")) for r in repos]
    model, effort = config.model(cfg, "plan")
    store.update_run(db, run_id, model=model)
    cwd = config.session_dir(cfg, session(task["id"]))
    return agents.start(
        cfg, cwd=cwd, run_id=run_id, db=db_file(db), config=config.path(),
        name=f"tq#{task['id']} plan · {task['title'][:40]}", model=model, effort=effort,
        prompt=prompt(db, task, wts, cwd / "TQ_PLAN.md"))



def cleanup_run(db, cfg, run):
    task = store.get_task(db, run["task_id"])
    for name, repo in config.repos(cfg).items():
        path = worktree_path(cfg, name, task["id"])
        if path.exists():
            if run["session_id"]:
                agents.stop(run["session_id"], cfg)
            git.remove(repo["path"], path)
    shutil.rmtree(config.session_dir(cfg, session(task["id"])), ignore_errors=True)


def cleanup(db, cfg):
    """Stop finished plan sessions and remove their worktrees."""
    for run in db.execute("""SELECT r.* FROM runs r WHERE r.role='plan' AND r.result NOT IN ('running','rate_limited')
                             AND NOT EXISTS (SELECT 1 FROM runs x WHERE x.task_id=r.task_id AND x.role='plan'
                                             AND x.result IN ('running','rate_limited'))""").fetchall():
        guarded(db, cfg, "plan-cleanup", run["id"], run["task_id"], cleanup_run, db, cfg, run)


def plan_none(db, cfg, task):
    if task["repo"] not in config.repos(cfg):
        store.update_task(db, task["id"], attention="plan mode none needs a configured repo (tq add --repo)")
        return
    try:
        with store.tx(db):
            store.transition(db, task["id"], "planned")
            store.update_task(db, task["id"], plan_md=f"---\nprs:\n  - {{key: main, repo: {task['repo']}}}\n---\n"
                                              f"## Spec\n{untrusted(task['body'])}\n## PR main\n{untrusted(task['body'])}\n")
    except store.InvalidTransition:
        pass   # cancelled meanwhile


def plan_without_agent(db, cfg):
    """plan_mode none: the ticket is the plan, one PR in the task repo."""
    for task in db.execute("""SELECT * FROM tasks WHERE state='new' AND kind='task' AND attention IS NULL
                              AND paused=0 AND plan_mode='none'""").fetchall():
        guarded(db, cfg, "plan-none", task["id"], task["id"], plan_none, db, cfg, task)


def auto_approve(db, cfg):
    default = cfg.get("workflow", {}).get("auto_approve_plans", False)
    for task_id, repo in db.execute("SELECT id, repo FROM tasks WHERE state='planned' AND attention IS NULL").fetchall():
        # a repo setting overrides the global one; tasks without a repo use the global one
        setting = config.repos(cfg).get(repo, {}).get("auto_approve_plans")
        if not (default if setting is None else setting):
            continue
        try:
            actions.approve(db, cfg, task_id)
        except Exception as e:  # noqa: BLE001 – show it, the user approves by hand
            store.update_task(db, task_id, attention=f"auto approve failed: {e}"[:500])


def tick(db, cfg):
    plan_without_agent(db, cfg)
    running = store.running_runs(db, "plan")
    watch_runs(db, running, watcher=lambda db, run, sessions: guarded(
        db, cfg, "session", run["id"], run["task_id"],
        lambda: watch(db, run, agents.status(run["session_id"], sessions), back_state="new", cfg=cfg)))
    cleanup(db, cfg)

    limits = cfg.get("limits", {})
    open_tasks = db.execute(f"SELECT COUNT(*) FROM tasks WHERE kind='task' AND state IN {OPEN}").fetchone()[0]
    free = min(limits.get("plan", 2) - len(store.running_runs(db, "plan")), limits.get("max_open_tasks", 20) - open_tasks)
    candidates = db.execute("""SELECT id FROM tasks WHERE state='new' AND kind='task' AND attention IS NULL
                               AND (retry_at IS NULL OR retry_at <= ?)
                               AND paused=0 AND plan_mode!='none' ORDER BY priority, created_at, id""", (store.now(),)).fetchall()
    for (task_id,) in candidates:
        if free <= 0 or not may_start(db, cfg):
            break
        if over_task_cap(db, cfg, task_id):
            continue
        run_id = store.claim(db, task_id, from_state="new", to_state="planning", role="plan")
        if run_id is None:
            continue
        free -= 1
        try:
            sid, uuid = start(db, cfg, store.get_task(db, task_id), run_id)
            store.update_run(db, run_id, session_id=sid, session_uuid=uuid)
        except Exception as e:  # noqa: BLE001 – a run without a session is a zombie
            fail_start(db, run_id, task_id, e, "new", cfg)
    auto_approve(db, cfg)


def resume(db, cfg, run, message):
    """Send a message to a plan session (the ticket changed, a rate limit ended). Returns the new session id."""
    task = store.get_task(db, run["task_id"])
    cwd = config.session_dir(cfg, session(task["id"]))
    model, effort = config.model(cfg, "plan")
    sid, uuid = agents.start(cfg, cwd=cwd, run_id=run["id"], db=db_file(db), config=config.path(), resume=agents.resume_id(run),
                 name=f"tq#{task['id']} plan · {task['title'][:40]}", model=model, effort=effort, prompt=message)
    store.update_run(db, run["id"], session_id=sid, session_uuid=uuid)
    return sid
