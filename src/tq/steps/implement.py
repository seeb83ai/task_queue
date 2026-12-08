"""Step 3: one agent per approved task, then a deterministic check gate, push and draft PRs."""
import contextlib
import os
import re
import shutil
import signal
import subprocess
from pathlib import Path

from tq import agents, config, git, platforms, store
from tq.plan import PlanError, split
from tq.steps.common import db_file, emit, fail_start, guarded, may_start, over_task_cap, notes, render, watch, watch_runs

TAIL = 200


def branch(cfg, task):
    key = re.sub(r"[^A-Za-z0-9-]+", "-", (task["ext_ref"] or f"t{task['id']}").removeprefix("file:")).strip("-")
    slug = re.sub(r"[^a-z0-9]+", "-", task["title"].lower()).strip("-")
    pattern = cfg.get("workflow", {}).get("branch_pattern", "tq/{key}-{slug}")
    return pattern.format(key=key, slug=slug)[:60].rstrip("-")


def task_prs(db, task_id):
    return [dict(r) for r in db.execute("SELECT * FROM prs WHERE task_id=? ORDER BY id", (task_id,))]


def worktrees(cfg, task, prs):
    """Branch name and {repo: worktree path} of a task."""
    name = branch(cfg, task)
    return name, {pr["repo"]: config.worktree(cfg, name, pr["repo"]) for pr in prs}


def plan_of(task):
    try:
        return split(task["plan_md"])
    except PlanError:
        return split("---\n---\n" + (task["plan_md"] or ""))


def start(db, cfg, task, run_id):
    prs, repos = task_prs(db, task["id"]), config.repos(cfg)
    name, paths = worktrees(cfg, task, prs)
    for repo_name, path in paths.items():
        r = repos[repo_name]
        git.worktree(r["path"], path, ref=f"origin/{r.get('default_branch', 'main')}", branch=name, fresh=False)
    db.executemany("UPDATE prs SET branch=? WHERE id=?", [(name, pr["id"]) for pr in prs])
    model, effort = config.model(cfg, "implement")
    model = next((p["model"] for p in plan_of(task).prs if p.get("model")), model)
    store.update_run(db, run_id, model=model)
    return agents.start(
        cfg, cwd=config.session_dir(cfg, name), run_id=run_id, db=db_file(db), config=config.path(),
        name=f"tq#{task['id']} impl · {task['title'][:40]}", model=model, effort=effort,
        prompt=implement_prompt(db, cfg, task, paths))


def implement_prompt(db, cfg, task, paths):
    repos = config.repos(cfg)
    checks = "\n".join(f"- {n}: `{c}`" for n in paths for c in repos[n].get("checks", [])) or "(none configured)"
    return render("implement", task_id=task["id"], title=task["title"], ext_ref=task["ext_ref"] or "(none)",
                  plan=task["plan_md"] or task["body"], notes=notes(db, task["id"]), checks=checks,
                  worktrees="\n".join(f"- {n}: {p}" for n, p in paths.items()))


BWRAP = ["bwrap", "--dev-bind", "/", "/", "--unshare-pid", "--proc", "/proc"]


def sandbox(cfg, binds, net=True):
    """bwrap argv prefix that hides credentials from a check; binds = paths the check must still read and write."""
    db = config.db_path(cfg)
    hidden = [*config.CREDENTIAL_PATHS, config.path().parent, db, f"{db}-wal", f"{db}-shm", "/tmp", os.environ.get("XDG_RUNTIME_DIR"),
              *cfg.get("workflow", {}).get("check_hide", [])]
    argv = BWRAP + ["--die-with-parent"] + ([] if net else ["--unshare-net"])
    for h in filter(None, hidden):
        h = Path(h).expanduser()
        if h.exists():   # a missing mount target would be created in the real home
            argv += ["--tmpfs", str(h)] if h.is_dir() else ["--ro-bind", "/dev/null", str(h)]
    for b in binds:
        argv += ["--bind", str(b), str(b)]
    return argv


def probe_sandbox(cfg):
    """None if checks can run (or need no sandbox), else why bwrap does not work."""
    if not cfg.get("workflow", {}).get("check_sandbox", True) or not any(r.get("checks") for r in config.repos(cfg).values()):
        return None
    if not shutil.which("bwrap"):
        return "bwrap not found"
    offline = any(r.get("checks") and r.get("check_network", True) is False for r in config.repos(cfg).values())
    r = subprocess.run(BWRAP + (["--unshare-net"] if offline else []) + ["true"], capture_output=True, text=True)
    return None if r.returncode == 0 else (r.stderr.strip() or f"bwrap exit {r.returncode}")[:300]


def run_checks(cfg, task, prs):
    """Returns None if green, else the failure text (shortened)."""
    repos = config.repos(cfg)
    timeout = cfg.get("workflow", {}).get("check_timeout", 600)
    env = config.clean_env(cfg)
    on = cfg.get("workflow", {}).get("check_sandbox", True)
    for repo_name, path in worktrees(cfg, task, prs)[1].items():
        base = f"origin/{repos[repo_name].get('default_branch', 'main')}"
        if git.commits_ahead(path, base) == 0:
            return f"{repo_name}: no commits on the branch; commit your work"
        for cmd in repos[repo_name].get("checks", []):
            argv = (sandbox(cfg, [path, repos[repo_name]["path"]], repos[repo_name].get("check_network", True)) + ["--chdir", str(path)] if on else []) + ["sh", "-c", cmd]
            p = subprocess.Popen(argv, cwd=path, env=env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
            try:
                out, _ = p.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):   # group may already be gone
                    os.killpg(p.pid, signal.SIGKILL)
                out, _ = p.communicate()   # with check_sandbox off, a grandchild that left the group via setsid can still hang this
                tail = "\n".join(out.splitlines()[-TAIL:])
                return f"{repo_name}: `{cmd}` timed out after {timeout}s:\n{tail}"
            if p.returncode:
                return f"{repo_name}: `{cmd}` failed (exit {p.returncode}):\n" + "\n".join(out.splitlines()[-TAIL:])
    return None


PR_FAILED = "push/PR failed: "


def open_prs(db, cfg, task, prs):
    (name, paths), repos = worktrees(cfg, task, prs), config.repos(cfg)
    sections = plan_of(task).sections
    subtask = next((v for k, v in sections.items() if k.startswith("Subtask ")), "")
    opened = []
    for pr in prs:
        if pr["number"]:
            continue
        r = repos[pr["repo"]]
        sha = git.push(r["path"], paths[pr["repo"]], name)
        store.new_head(db, pr["id"], sha)
        vcs = platforms.get(cfg, r.get("instance"))
        title = task["title"] + (f" [{pr['key']}]" if len(prs) > 1 else "")
        body = (f"Closes {task['ext_ref']}\n\n" if task["ext_ref"] else "") + (sections.get(f"PR {pr['key']}") or subtask)
        project = r.get("project", pr["repo"])
        # a crash after open_pr leaves number NULL: reuse the open PR instead of failing on the platform's duplicate error
        number, url = vcs.find_pr(project, name) or vcs.open_pr(project, name, r.get("default_branch", "main"), title,
                                                                body, draft=True)
        db.execute("UPDATE prs SET number=?, url=?, state='draft', pushed_sha=? WHERE id=?", (number, url, sha, pr["id"]))
        opened.append({**pr, "number": number, "url": url})
    return opened


def close_opened(db, cfg, task, opened):
    """The task ended while we pushed: close the PRs we just opened. Nobody has seen them."""
    repos, stuck = config.repos(cfg), []
    for pr in opened:
        r = repos[pr["repo"]]
        try:
            platforms.get(cfg, r.get("instance")).close_pr(r.get("project", pr["repo"]), pr["number"])
            db.execute("UPDATE prs SET state='closed' WHERE id=?", (pr["id"],))
        except platforms.PlatformError:
            stuck.append(pr["url"])
    if stuck:
        error = f"{task['error'] or ''}; could not close PRs: {' '.join(stuck)}"
        store.update_task(db, task["id"], error=error[:500])


def finish(db, cfg, run):
    """The agent called `tq done`: check gate, then push + PRs, or resume with the failure."""
    task = store.get_task(db, run["task_id"])
    prs = task_prs(db, task["id"])
    failure = run_checks(cfg, task, prs)
    if failure is None:
        try:
            opened = open_prs(db, cfg, task, prs)
        except (git.GitError, platforms.PlatformError) as e:
            store.update_task(db, task["id"], attention=f"{PR_FAILED}{e}"[:500])
            return
        try:
            store.transition(db, task["id"], "in_review")
        except store.InvalidTransition:
            task = store.get_task(db, task["id"])
            if task["state"] not in store.TERMINAL:
                raise
            close_opened(db, cfg, task, opened)
            store.update_run(db, run["id"], result="stopped")
            agents.stop(run["session_id"])
            return
        emit(db, cfg, task, "in_review")
        store.update_run(db, run["id"], result="stopped")
        agents.stop(run["session_id"], cfg)
        return
    retries = cfg.get("workflow", {}).get("check_retries", 3)
    if run["attempts"] >= retries:
        store.update_run(db, run["id"], result="failed")
        store.transition(db, task["id"], "approved")     # attention blocks the claim until `tq retry`
        store.update_task(db, task["id"], attention=f"checks failed {retries + 1}x: {failure[:300]}")
        agents.stop(run["session_id"])
        return
    store.update_run(db, run["id"], result="running", ended_at=None, attempts=run["attempts"] + 1)
    try:
        resume(db, cfg, run, f"The checks failed. Fix the problem, commit, and run `tq done` again.\n\n{failure}")
    except Exception:
        # a failed resume must not leave a running run on a dead session: the gate runs again after the backoff
        store.update_run(db, run["id"], result="done", ended_at=run["ended_at"], attempts=run["attempts"])
        raise


def resume(db, cfg, run, message):
    """Resume the implement session with a message; stores and returns the new session id."""
    task = store.get_task(db, run["task_id"])
    model, effort = config.model(cfg, "implement")
    name, paths = worktrees(cfg, task, task_prs(db, task["id"]))
    sid = agents.start(cfg, cwd=config.session_dir(cfg, name),
                       run_id=run["id"], db=db_file(db), config=config.path(),
                       name=f"tq#{task['id']} impl · {task['title'][:40]}", model=model, effort=effort,
                       resume=run["session_id"], prompt=message, fresh_prompt=implement_prompt(db, cfg, task, paths))
    store.update_run(db, run["id"], session_id=sid)
    return sid


blocked = store.is_blocked


def tick(db, cfg):
    running = store.running_runs(db, "implement")
    watch_runs(db, running, watcher=lambda db, run, sessions: guarded(
        db, cfg, "session", run["id"], run["task_id"],
        lambda: watch(db, run, agents.status(run["session_id"], sessions), back_state="approved", cfg=cfg)))
    for run in db.execute("""SELECT r.* FROM runs r JOIN tasks t ON t.id=r.task_id
                             WHERE r.role='implement' AND r.result='done' AND t.state='implementing'
                             AND (t.attention IS NULL OR t.attention NOT LIKE ?)""", (PR_FAILED + "%",)).fetchall():
        guarded(db, cfg, "finish", run["id"], run["task_id"], finish, db, cfg, dict(run))

    free = cfg.get("limits", {}).get("implement", 5) - len(store.running_runs(db, "implement"))
    rows = db.execute("""SELECT t.id FROM tasks t WHERE t.state='approved' AND t.kind='task' AND t.attention IS NULL
                         AND (t.retry_at IS NULL OR t.retry_at <= ?)
                         AND t.paused=0 AND EXISTS (SELECT 1 FROM prs p WHERE p.task_id=t.id)
                         ORDER BY t.priority, t.created_at, t.id""", (store.now(),)).fetchall()
    for (task_id,) in rows:
        if free <= 0 or not may_start(db, cfg):
            break
        if blocked(db, task_id) or over_task_cap(db, cfg, task_id):
            continue
        run_id = store.claim(db, task_id, from_state="approved", to_state="implementing", role="implement")
        if run_id is None:
            continue
        free -= 1
        try:
            task = store.get_task(db, task_id)
            emit(db, cfg, task, "in_progress")
            store.update_run(db, run_id, session_id=start(db, cfg, task, run_id))
        except Exception as e:  # noqa: BLE001 – a run without a session is a zombie
            fail_start(db, run_id, task_id, e, "approved", cfg)
