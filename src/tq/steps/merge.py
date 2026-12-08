"""Step 5: merge mergeable PRs (if automerge), then clean up merged and cancelled work and complete tasks. Manual merges count too."""
import json
import shutil

import httpx

from tq import config, git, platforms, store
from tq.steps import watch
from tq.steps import common
from tq.steps.common import emit, guarded, log, setting
from tq.steps.implement import blocked


REFUSALS = 5   # 405/409 rounds (merge -> watcher -> merge) before the task needs the user


def waits_in_queue(db, pr):
    """A native merge request is pending in the repo, or an earlier PR of the repo has a rebase agent."""
    return db.execute("""SELECT 1 FROM prs WHERE repo=? AND state='mergeable' AND merge_requested_at IS NOT NULL
                         UNION ALL
                         SELECT 1 FROM runs r JOIN prs p2 ON p2.id=r.pr_id JOIN tasks t2 ON t2.id=p2.task_id
                         WHERE r.role='fix_rebase' AND r.result IN ('running','rate_limited')
                         AND p2.repo=? AND p2.id!=? AND (t2.priority, t2.id, p2.id) < (?, ?, ?)""",
                      (pr["repo"], pr["repo"], pr["id"], pr["priority"], pr["task_id"], pr["id"])).fetchone()


def merge_ready(db, cfg):
    """Merge queue per repo in (priority, task id, PR id) order: at most one merge per repo per tick,
    only PRs whose head contains the newest default branch."""
    busy = set()
    for pr in db.execute("""SELECT p.*, t.priority FROM prs p JOIN tasks t ON t.id=p.task_id
                            WHERE p.state='mergeable' AND p.merge_requested_at IS NULL AND t.attention IS NULL
                            ORDER BY t.priority, t.id, p.id""").fetchall():
        if pr["repo"] in busy:
            continue
        try:
            repo = config.repos(cfg)[pr["repo"]]
            if not setting(cfg, repo, "automerge", False) or blocked(db, pr["task_id"]):
                continue
            siblings = dict(db.execute("SELECT key, state FROM prs WHERE task_id=?", (pr["task_id"],)).fetchall())
            if any(siblings.get(k) != "merged" for k in json.loads(pr["depends_on"])):
                continue
            if waits_in_queue(db, pr):
                continue
            try:
                fresh = git.up_to_date(repo["path"], pr["branch"], repo.get("default_branch", "main"))
            except git.GitError as e:             # a failed fetch is transient: try again next tick
                log.warning("merge of %s: up-to-date check failed: %s", pr["url"], e)
                continue
            if not fresh:
                db.execute("UPDATE prs SET state='ready' WHERE id=?", (pr["id"],))   # the watcher rebases it
                continue
            vcs, project = platforms.get(cfg, repo["instance"]), repo.get("project", pr["repo"])
            st = vcs.status(project, pr["number"], pr["last_seen_comment"])   # prs.state can be a poll old
            if not pr["head_sha"] or st.sha != pr["head_sha"] or not watch.mergeable(st, cfg["instances"][repo["instance"]]):
                db.execute("UPDATE prs SET state='ready' WHERE id=?", (pr["id"],))   # poll decides again
                continue
            native = setting(cfg, repo, "merge_via", "native") == "native"
            merged = vcs.merge(project, pr["number"], setting(cfg, repo, "merge_method", "squash"), native, st.sha)
        except httpx.HTTPStatusError as e:
            if e.response.status_code not in (405, 409):
                store.update_task(db, pr["task_id"], attention=f"merge of {pr['url']} failed: {e}"[:500])
                continue
            # not mergeable right now (conflict, behind): let the watcher look at the PR again and rebase it;
            # attention would stop the watcher. A permanent refusal (method not allowed) ends in attention.
            key = f"merge_refused:{pr['id']}"
            count = int(store.get_meta(db, key) or 0) + 1
            if count >= REFUSALS:
                store.set_meta(db, key, None)
                store.update_task(db, pr["task_id"], attention=f"merge of {pr['url']} refused {count}x: {e}"[:500])
            else:
                store.set_meta(db, key, str(count))
                db.execute("UPDATE prs SET state='ready' WHERE id=?", (pr["id"],))
            continue
        except Exception as e:  # noqa: BLE001 – show it on the task instead of failing the step every tick
            store.update_task(db, pr["task_id"], attention=f"merge of {pr['url']} failed: {e}"[:500])
            continue
        db.execute("UPDATE prs SET merge_requested_at=?, state=? WHERE id=?",
                   (store.now(), "merged" if merged else "mergeable", pr["id"]))
        busy.add(pr["repo"])


def cleanup_pr(cfg, pr):
    repo = config.repos(cfg)[pr["repo"]]
    wt = config.worktree(cfg, pr["branch"], pr["repo"])
    if wt.exists():
        if pr["number"] and pr["state"] != "merged":   # cancelled task: an unmerged PR is closed
            platforms.get(cfg, repo["instance"]).close_pr(repo.get("project", pr["repo"]), pr["number"])
        git.remove(repo["path"], wt)
        git.delete_branch(repo["path"], pr["branch"])
        if not any(p.is_dir() for p in wt.parent.iterdir()):   # last repo of the session
            shutil.rmtree(wt.parent, ignore_errors=True)


def cleanup(db, cfg):
    for pr in db.execute("""SELECT p.* FROM prs p JOIN tasks t ON t.id=p.task_id
                            WHERE p.branch IS NOT NULL AND (p.state='merged' OR t.state='cancelled')""").fetchall():
        guarded(db, cfg, "cleanup", pr["id"], pr["task_id"], cleanup_pr, cfg, pr)


def complete_task(db, cfg, task):
    """True if the task became done or cancelled."""
    prs = [r[0] for r in db.execute("SELECT state FROM prs WHERE task_id=? AND state!='closed'", (task["id"],))]
    all_kids = [r[0] for r in db.execute("SELECT state FROM tasks WHERE parent_id=?", (task["id"],))]
    kept = [s for s in all_kids if s not in store.DROPPED]
    if not (prs or all_kids) or (task["state"] == "approved" and prs):
        return False
    if not (prs or kept):
        store.update_task(db, task["id"], error="all subtasks cancelled")
        store.transition(db, task["id"], "cancelled")
        return True
    if all(s == "merged" for s in prs) and all(s == "done" for s in kept):
        store.transition(db, task["id"], "done")
        store.update_task(db, task["id"], attention=None)
        emit(db, cfg, dict(task), "done")
        rebase_dependents(db, cfg, task["id"])
        return True
    return False


def complete(db, cfg):
    """Task done = all its PRs merged and all subtasks done. Repeats so parents follow their children."""
    changed = True
    while changed:
        changed = False
        for task in db.execute("""SELECT * FROM tasks WHERE kind='task'
                                  AND state IN ('approved','in_review','mergeable')""").fetchall():
            changed |= bool(guarded(db, cfg, "complete", task["id"], task["id"], complete_task, db, cfg, task))


def rebase_dependents(db, cfg, task_id):
    max_rounds = cfg.get("workflow", {}).get("fix_rounds_per_pr", 5)
    for pr in db.execute("""SELECT p.* FROM prs p JOIN deps d ON d.task_id=p.task_id JOIN tasks t ON t.id=p.task_id
                            WHERE d.blocked_by_id=? AND t.state IN ('in_review','mergeable')
                            AND t.attention IS NULL AND t.paused=0
                            AND p.state IN ('draft','ready','mergeable')""", (task_id,)).fetchall():
        guarded(db, cfg, "rebase", pr["id"], pr["task_id"],
                lambda pr: watch.rebase(db, cfg, pr, config.repos(cfg)[pr["repo"]], max_rounds), dict(pr))


def tick(db, cfg):
    merge_ready(db, cfg)
    cleanup(db, cfg)
    complete(db, cfg)
    common.update_epics(db, cfg)
    store.flag_dead_blockers(db)
