"""Step 4: poll tracked PRs; mark ready, start fix agents, track mergeability. Only PRs from the prs table."""
import dataclasses
import json
from datetime import datetime

from tq import actions, agents, config, git, platforms, store
from tq.plan import PlanError, split
from tq.steps import common
from tq.steps.common import log, db_file, fail_start, guarded, may_start, over_task_cap, notes, render, untrusted, watch, watch_runs

ACTIVE = ("draft", "ready", "mergeable")
FIX_ROLES = ("fix_ci", "fix_review", "fix_rebase")


def worktree(cfg, pr):
    repo = config.repos(cfg)[pr["repo"]]
    return git.worktree(repo["path"], config.worktree(cfg, pr["branch"], pr["repo"]),
                        ref=f"origin/{pr['branch']}", branch=pr["branch"], fresh=False)


def section(task, key):
    try:
        sections = split(task["plan_md"]).sections
    except PlanError:
        return untrusted(task["body"])
    return sections.get(f"PR {key}") or next((v for k, v in sections.items() if k.startswith("Subtask ")),
                                             untrusted(task["body"]))


def start_fix(db, cfg, pr, role, prompt_values, comment_ids=()):
    """One fix agent per PR. Resumes the task's newest implement or fix session when no other run of the task uses it
    and its context is at most `agents.resume_max_tokens`; a bigger one starts fresh (the prompt has plan section and notes).
    An unknown context size resumes."""
    if not may_start(db, cfg) or over_task_cap(db, cfg, pr["task_id"]):
        return
    task = store.get_task(db, pr["task_id"])
    run_id = store.start_pr_run(db, task["id"], pr["id"], role)
    if run_id is None:
        return None
    if role == "fix_rebase":
        db.execute("UPDATE prs SET rebase_agents=rebase_agents+1 WHERE id=?", (pr["id"],))
    try:
        store.update_run(db, run_id, comment_ids=json.dumps(list(comment_ids)))
        busy = db.execute("SELECT 1 FROM runs WHERE task_id=? AND result IN ('running','rate_limited') AND id!=?", (task["id"], run_id)).fetchone()
        roles = ("implement", *FIX_ROLES)
        cands = [] if busy else [r[0] for r in db.execute(
            f"SELECT session_id FROM runs WHERE task_id=? AND id!=? AND session_id IS NOT NULL "
            f"AND role IN ({','.join('?' * len(roles))}) ORDER BY id DESC", (task["id"], run_id, *roles))]
        resume = next((c for c in cands if agents.exists(c)), None)   # [] is a valid answer here: all removed
        limit = cfg.get("agents", {}).get("resume_max_tokens", 100_000)
        if resume:
            size = agents.context_tokens(resume)
            if size is None:
                log.warning("run %s: context size of session %s unknown, resuming it", run_id, resume)
            elif size > limit:
                resume = None
        wt = worktree(cfg, pr)
        model, effort = config.model(cfg, role)
        store.update_run(db, run_id, model=model)
        sid = agents.start(
            cfg, cwd=wt.parent, run_id=run_id, db=db_file(db), config=config.path(), resume=resume,
            name=f"tq#{task['id']} {role} · {pr['repo']}#{pr['number']}", model=model, effort=effort,
            prompt=render(role, task_id=task["id"], pr_url=pr["url"], branch=pr["branch"], repo=pr["repo"],
                          worktree=wt, section=section(task, pr["key"]), notes=notes(db, task["id"]), **prompt_values))
        store.update_run(db, run_id, session_id=sid)
        return run_id
    except Exception as e:  # noqa: BLE001 – a run without a session is a zombie
        fail_start(db, run_id, task["id"], e, cfg=cfg)
        return None


def resume_fix(db, cfg, run, message):
    """Resume a fix session with a message; stores and returns the new session id."""
    pr = dict(db.execute("SELECT * FROM prs WHERE id=?", (run["pr_id"],)).fetchone())
    task = store.get_task(db, run["task_id"])
    model, effort = config.model(cfg, run["role"])
    sid = agents.start(cfg, cwd=worktree(cfg, pr).parent, run_id=run["id"], db=db_file(db), config=config.path(),
                       resume=run["session_id"], name=f"tq#{task['id']} {run['role']} · {pr['repo']}#{pr['number']}",
                       model=model, effort=effort, prompt=message)
    store.update_run(db, run["id"], session_id=sid)
    return sid


def finish_fix(db, cfg, run):
    """The fix agent called `tq done`: push."""
    pr = dict(db.execute("SELECT * FROM prs WHERE id=?", (run["pr_id"],)).fetchone())
    repo = config.repos(cfg)[pr["repo"]]
    wt = worktree(cfg, pr)
    if git.rebase_in_progress(wt):    # the agent quit mid-rebase: its pre-rebase HEAD holds its commits
        try:
            git.run("rebase", "--abort", cwd=wt)
        except git.GitError:
            store.update_run(db, run["id"], result="failed")
            store.update_task(db, pr["task_id"], attention=f"PR {pr['url']}: rebase still in progress in {wt}")
            agents.stop(run["session_id"], cfg)
            return
        if run["role"] == "fix_rebase":   # the watcher retries (round already counted)
            store.update_run(db, run["id"], result="failed")
            agents.stop(run["session_id"], cfg)
            return
    try:
        sha = git.push(repo["path"], wt, pr["branch"], lease=pr["pushed_sha"] if run["role"] == "fix_rebase" else None)
    except git.GitError as e:
        store.update_run(db, run["id"], result="failed")
        store.update_task(db, pr["task_id"], attention=f"PR {pr['url']}: push failed: {e}"[:500])
        agents.stop(run["session_id"], cfg)
        return
    store.new_head(db, pr["id"], sha)
    db.execute("UPDATE prs SET pushed_sha=?, rebases=rebases+? WHERE id=?",
               (sha, int(run["role"] == "fix_rebase"), pr["id"]))
    store.update_run(db, run["id"], result="stopped")   # handled; keeps it out of the next tick
    agents.stop(run["session_id"], cfg)


def poll(db, cfg, pr):
    repo = config.repos(cfg)[pr["repo"]]
    inst = cfg["instances"][repo["instance"]]
    vcs = platforms.get(cfg, repo["instance"])
    project = repo.get("project", pr["repo"])
    st = vcs.status(project, pr["number"], pr["last_seen_comment"])
    db.execute("UPDATE prs SET review=? WHERE id=?", (f"{st.approvals} approvals, {st.open_threads} open threads", pr["id"]))
    if st.state in ("merged", "closed"):
        db.execute("UPDATE prs SET state=? WHERE id=?", (st.state, pr["id"]))
        if st.state == "closed" and not db.execute("SELECT 1 FROM prs WHERE task_id=? AND state!='closed'",
                                                   (pr["task_id"],)).fetchone():
            store.update_task(db, pr["task_id"], attention=f"PR {pr['url']} was closed by hand; retry or cancel")
        return
    task = db.execute("SELECT attention, paused, retry_at FROM tasks WHERE id=?", (pr["task_id"],)).fetchone()
    if task["attention"] or task["paused"] or (task["retry_at"] or "") > store.now():
        return      # SPEC: no step acts on a task with attention or paused; merged/closed above is still tracked
    if st.sha is not None and st.sha != pr["head_sha"]:
        # ticket #63: after our own push the platform can report the old SHA for a while; git is the authority
        if pr["head_sha"] and git.remote_head(repo["path"], pr["branch"]) == pr["head_sha"]:
            return                                      # platform is stale: wait for it
        # a push by a human, or an old row: decide next round
        store.new_head(db, pr["id"], st.sha)
        db.execute("UPDATE prs SET ci=? WHERE id=?", (st.ci, pr["id"]))
        return
    if pr["head_sha_at"] is None:                       # starts the no-CI grace timer
        pr["head_sha_at"] = store.now()
        db.execute("UPDATE prs SET head_sha_at=? WHERE id=?", (pr["head_sha_at"], pr["id"]))
    st = dataclasses.replace(st, ci=effective_ci(st.ci, pr, cfg))
    db.execute("UPDATE prs SET ci=? WHERE id=?", (st.ci, pr["id"]))
    task = store.get_task(db, pr["task_id"])
    if task["attention"] or task["paused"] or (task["retry_at"] or "") > store.now():   # set earlier in this tick, or called from sync.merged_now
        return
    if db.execute("SELECT 1 FROM runs WHERE pr_id=? AND result IN ('running','rate_limited')", (pr["id"],)).fetchone():
        return                                          # one fix at a time; new events wait for the next round
    max_rounds = cfg.get("workflow", {}).get("fix_rounds_per_pr", 5)
    if st.behind or st.conflict or behind_main(cfg, repo, pr):
        rebase(db, cfg, pr, repo, max_rounds)
        return
    if st.ci in ("none", "infra"):                     # never parks the PR: it stays ready and tq keeps polling
        ci_stalled(db, cfg, pr, vcs, project, st.ci)
    if st.ci == "red":
        if pr["fix_rounds"] >= max_rounds:
            store.update_task(db, pr["task_id"], attention=f"PR {pr['url']}: {max_rounds} fix rounds used, CI still red")
        elif free_review_slots(db, cfg, pr["task_id"]) > 0:
            start_fix(db, cfg, pr, "fix_ci", {"log": untrusted(vcs.ci_log(project, pr["number"]))})
        return
    seen = {r[0] for r in db.execute("""SELECT j.value FROM runs, json_each(runs.comment_ids) j
                                         WHERE runs.pr_id=? AND runs.session_id IS NOT NULL""", (pr["id"],))}
    fresh = [c for c in st.new_comments if c.id not in seen]   # the cursor is inclusive: dedupe by id
    trusted = platforms.trusted_authors(inst, vcs) if any(not c.is_bot for c in fresh) else set()
    comments = [c for c in fresh if wanted(db, repo["instance"], inst, c, trusted)]
    if comments and free_review_slots(db, cfg, pr["task_id"]) <= 0:
        return                                          # keep the cursor: handled when a slot is free
    if comments and pr["fix_rounds"] < max_rounds:
        if not start_fix(db, cfg, pr, "fix_review", {"comments": untrusted("\n\n".join(
                f"### {c.id} by {c.author}" + (f" on {c.path}:{c.line}" if c.path else "") + f"\n{c.body}"
                for c in comments))}, comment_ids=[c.id for c in comments]):
            return                                      # failed start: keep the cursor, comments come back
    elif comments:
        store.update_task(db, pr["task_id"], attention=f"PR {pr['url']}: {max_rounds} fix rounds used, new comments")
    if fresh:
        db.execute("UPDATE prs SET last_seen_comment=? WHERE id=?", (max(c.created_at for c in fresh), pr["id"]))
        for c in fresh:                                 # once per comment
            if (not c.is_bot and c.author not in trusted and not posted(db, repo["instance"], c)
                    and not db.execute("SELECT 1 FROM notes WHERE task_id=? AND text LIKE ?",
                                       (pr["task_id"], f"PR comment {c.id} %")).fetchone()):   # cursor is inclusive
                actions.note(db, f"PR comment {c.id} by {c.author} on {pr['url']} (untrusted, not given to agents): "
                                 f"{c.body}", task_id=pr["task_id"], untrusted=True)
    if comments:
        return
    if st.ci == "green" and st.draft:
        vcs.mark_ready(project, pr["number"])
        db.execute("UPDATE prs SET state='ready' WHERE id=?", (pr["id"],))
        return
    db.execute("UPDATE prs SET state=? WHERE id=?", ("mergeable" if mergeable(st, inst) else "ready", pr["id"]))


def ci_stalled(db, cfg, pr, vcs, project, ci):
    """No CI, or CI that did not start (infra), after the grace: one re-run of infra, notes once per head SHA."""
    sha8 = (pr["head_sha"] or "?")[:8]
    prefix = f"PR {pr['url']}: "

    def note_once(text, key):
        if not db.execute("SELECT 1 FROM notes WHERE task_id=? AND text LIKE ?",
                          (pr["task_id"], f"{prefix}{key}%")).fetchone():
            actions.note(db, prefix + text, task_id=pr["task_id"])

    if ci == "infra" and pr["ci_rerun_at"] is None:
        db.execute("UPDATE prs SET ci_rerun_at=? WHERE id=?", (store.now(), pr["id"]))   # before: never twice
        try:                                           # ci_rerun_at makes this once per head: no note_once
            n = vcs.rerun_ci(project, pr["head_sha"])
            text = f"CI on {sha8} did not start (startup_failure); re-ran {n} workflow run(s) once"
        except Exception as e:  # noqa: BLE001 – a re-run error is a note, never attention
            text = f"CI on {sha8} did not start (startup_failure); re-run failed: {e}"
        actions.note(db, (prefix + text)[:500], task_id=pr["task_id"])
    elif ci == "infra":
        note_once(f"CI on {sha8} did not start after a re-run; re-run it on the platform, tq keeps polling",
                  f"CI on {sha8} did not start after")
    else:
        grace = cfg.get("workflow", {}).get("ci_none_grace_s", 600)
        note_once(f"no CI on {sha8} after {grace}s; tq keeps polling", f"no CI on {sha8} ")


def effective_ci(ci, pr, cfg):
    """No CI status on a fresh head is pending: GitHub shows no check-runs for a while after a push.
    infra (GitHub startup_failure) too: it can still recover by itself within the grace."""
    grace = cfg.get("workflow", {}).get("ci_none_grace_s", 600)
    age = datetime.fromisoformat(store.now()) - datetime.fromisoformat(pr["head_sha_at"])
    if ci in ("none", "infra") and age.total_seconds() < grace:
        return "pending"
    return ci


def mergeable(st, inst):
    return (st.state == "open" and st.ci == "green" and not st.draft and not st.behind and not st.conflict
            and st.approvals >= inst.get("required_approvals", 1) and not st.changes_requested
            and st.open_threads == 0)


def behind_main(cfg, repo, pr):
    """Automerge repos only: the platform may not report 'behind' (GitHub only with required up-to-date branches)."""
    return (common.setting(cfg, repo, "automerge", False)
            and not git.up_to_date(repo["path"], pr["branch"], repo.get("default_branch", "main")))


def rebase_agent_busy(db, pr):
    """Another PR of the repo has a fix_rebase agent: one at a time per repo, its merge changes main again."""
    return db.execute("""SELECT 1 FROM runs r JOIN prs p ON p.id=r.pr_id WHERE r.role='fix_rebase'
                         AND r.result IN ('running','rate_limited') AND p.repo=? AND p.id!=?""",
                      (pr["repo"], pr["id"])).fetchone()


def rebase(db, cfg, pr, repo, max_rounds):
    """Deterministic rebase + force push; only a conflict needs an agent.
    Refuses when the branch has commits tq did not push: the force-push would drop them."""
    wt = worktree(cfg, pr)
    remote = git.remote_head(repo["path"], pr["branch"])
    # tq's last push, or the worktree already holds the remote tip (the hint's reset --hard): the force-push drops nothing
    if remote not in (pr["pushed_sha"], git.head(wt)):
        store.update_task(db, pr["task_id"], attention=(
            f"PR {pr['url']}: branch has commits tq did not push ({remote[:12]}); integrate them in {wt} "
            f"(e.g. git -C {wt} reset --hard origin/{pr['branch']}), then tq retry")[:500])
        return
    lease = remote
    if pr["pushed_sha"] != lease:
        db.execute("UPDATE prs SET pushed_sha=? WHERE id=?", (lease, pr["id"]))   # finish_fix leases on it
    conflicts = git.rebase(repo["path"], wt, f"origin/{repo.get('default_branch', 'main')}")
    if not conflicts:
        try:
            sha = git.push(repo["path"], wt, pr["branch"], lease=lease)
        except git.GitError as e:
            store.update_task(db, pr["task_id"], attention=f"PR {pr['url']}: push failed: {e}"[:500])
            return
        store.new_head(db, pr["id"], sha)
        db.execute("UPDATE prs SET pushed_sha=?, rebases=rebases+1 WHERE id=?", (sha, pr["id"]))
    elif pr["fix_rounds"] >= max_rounds:
        store.update_task(db, pr["task_id"], attention=f"PR {pr['url']}: {max_rounds} fix rounds used, rebase conflict")
    elif (rebase_agent_busy(db, pr) or free_review_slots(db, cfg, pr["task_id"]) <= 0
          or not start_fix(db, cfg, pr, "fix_rebase", {"conflicts": "\n".join(f"- {f}" for f in conflicts),
                                                        "onto": f"origin/{repo.get('default_branch', 'main')}"})):
        git.run("rebase", "--abort", cwd=wt)   # wait clean, no fix round used: the next poll rebases again


def posted(db, instance, c):
    """Our own posts (agent replies): never input."""
    return db.execute("SELECT 1 FROM posted_comments WHERE instance=? AND comment_id=?", (instance, c.id)).fetchone()


def wanted(db, instance, inst, c, trusted):
    """Allowlisted bots and trusted humans (the token owner and trusted_authors); never our own posts."""
    if posted(db, instance, c):
        return False
    return c.author in (inst.get("bot_allowlist", []) if c.is_bot else trusted)


def post_reply(db, cfg, r):
    repo = config.repos(cfg)[r["repo"]]
    posted = platforms.get(cfg, repo["instance"]).reply(repo.get("project", r["repo"]), r["number"],
                                                        r["comment_id"], r["text"])
    db.execute("INSERT OR IGNORE INTO posted_comments VALUES (?, ?)", (repo["instance"], posted))
    db.execute("UPDATE replies SET posted_id=? WHERE id=?", (posted, r["id"]))


def post_replies(db, cfg):
    for r in db.execute("""SELECT r.id, r.comment_id, r.text, p.repo, p.number, p.task_id FROM replies r
                           JOIN prs p ON p.id=r.pr_id WHERE r.posted_id IS NULL ORDER BY r.id""").fetchall():
        guarded(db, cfg, "reply", r["id"], r["task_id"], post_reply, db, cfg, r)


def free_review_slots(db, cfg, task_id):
    if not may_start(db, cfg) or over_task_cap(db, cfg, task_id):
        return 0
    running = sum(len(store.running_runs(db, r)) for r in FIX_ROLES)
    return cfg.get("limits", {}).get("review", 3) - running


def update_task_states(db):
    for task in db.execute("SELECT id, state FROM tasks WHERE state IN ('in_review','mergeable')").fetchall():
        states = {r[0] for r in db.execute("SELECT state FROM prs WHERE task_id=? AND state!='closed'", (task[0],))}
        all_mergeable = bool(states) and states <= {"mergeable", "merged"} and states != {"merged"}
        if task[1] == "in_review" and all_mergeable:
            store.transition(db, task[0], "mergeable")
        elif task[1] == "mergeable" and not all_mergeable and states != {"merged"}:
            store.transition(db, task[0], "in_review")


def runs_tick(db, cfg):
    """Fast part: watch fix sessions and push finished fixes."""
    running = [r for role in FIX_ROLES for r in store.running_runs(db, role)]
    watch_runs(db, running, watcher=lambda db, run, sessions: guarded(
        db, cfg, "session", run["id"], run["task_id"],
        lambda: watch(db, run, agents.status(run["session_id"], sessions), cfg=cfg)))
    post_replies(db, cfg)
    for run in db.execute(f"SELECT * FROM runs WHERE result='done' AND role IN {FIX_ROLES}").fetchall():
        guarded(db, cfg, "finish", run["id"], run["task_id"], finish_fix, db, cfg, dict(run))


def tick(db, cfg):
    """Slow part (poll_interval_s): poll every tracked PR."""
    runs_tick(db, cfg)
    for pr in db.execute(f"""SELECT p.* FROM prs p JOIN tasks t ON t.id=p.task_id
                             WHERE p.state IN {ACTIVE} AND p.number IS NOT NULL
                             AND t.state IN ('in_review','mergeable')
                             ORDER BY t.priority, t.id, p.id""").fetchall():   # merge-queue order
        guarded(db, cfg, "poll", pr["id"], pr["task_id"], poll, db, cfg, dict(pr))
    update_task_states(db)
