import pytest

from tq import actions, git, store
from tq.platforms.fake import Fake
from tq.steps import merge, watch

from conftest import git as sh


@pytest.fixture
def setup(env, cfg, repo):
    cfg["instances"]["fake"] = {"type": "fake", "path": str(env / "fake"), "automerge": True,
                                "merge_via": "service", "merge_method": "squash"}
    cfg["repos"][0] |= {"instance": "fake", "project": "acme/api"}
    db = store.connect(env / "tq.db")
    fake = Fake("fake", cfg["instances"]["fake"])

    def task_with_pr(title, key="api", depends_on="[]", state="mergeable", task_state="mergeable", parent=None):
        ref = fake.create(title, "", parent=None)
        tid = store.add_task(db, title=title, source="user", state=task_state, instance="fake", ext_ref=ref,
                             parent_id=parent)
        branch = f"tq/{key}-{tid}"
        wt = git.worktree(repo, env / "wt" / branch / "api", ref="origin/main", branch=branch)
        sh("commit", "--allow-empty", "-qm", title, cwd=wt)
        git.push(repo, wt, branch)
        number, url = fake.open_pr("acme/api", branch, "main", title, "", draft=False)
        sha = sh("rev-parse", "HEAD", cwd=wt)
        fake.set_pr(number, ci="green", approvals=1, sha=sha)
        db.execute("""INSERT INTO prs (task_id, key, repo, branch, number, url, state, depends_on, head_sha, head_sha_at)
                      VALUES (?,?,?,?,?,?,?,?,?,?)""", (tid, key, "api", branch, number, url, state, depends_on, sha, store.now()))
        return tid, wt

    return db, cfg, fake, task_with_pr


def test_service_merge_completes_task(setup, repo):
    db, cfg, fake, task_with_pr = setup
    tid, wt = task_with_pr("Ship it")
    sha = sh("rev-parse", "HEAD", cwd=wt)
    merge.tick(db, cfg)
    assert fake.prs()[0]["merge_requested"] == {"method": "squash", "native": False, "sha": sha}
    assert store.list_table(db, "prs")[0]["state"] == "merged"
    task = store.get_task(db, tid)
    assert task["state"] == "done" and fake.fetch(task["ext_ref"]).status == "done"
    assert not wt.exists()
    assert sh("ls-remote", "origin", f"tq/api-{tid}", cwd=repo) == ""


def test_no_automerge_no_merge(setup):
    db, cfg, fake, task_with_pr = setup
    cfg["repos"][0]["automerge"] = False          # repo overrides instance
    task_with_pr("Wait for human")
    merge.tick(db, cfg)
    assert "merge_requested" not in fake.prs()[0]


def test_manual_merge_completes_task(setup):
    db, cfg, fake, task_with_pr = setup
    cfg["instances"]["fake"]["automerge"] = False
    tid, wt = task_with_pr("Human merges")
    fake.set_pr(1, state="merged")
    watch.tick(db, cfg)
    merge.tick(db, cfg)
    assert store.get_task(db, tid)["state"] == "done" and not wt.exists()


def test_native_merge_is_requested_once(setup):
    db, cfg, fake, task_with_pr = setup
    cfg["instances"]["fake"]["merge_via"] = "native"
    tid, _ = task_with_pr("Native")
    merge.tick(db, cfg)
    fake.set_pr(1, merge_requested=None)
    merge.tick(db, cfg)
    assert fake.prs()[0]["merge_requested"] is None          # not requested again
    assert store.get_task(db, tid)["state"] == "mergeable"


def test_native_merge_is_requested_again_after_push(setup, repo):
    db, cfg, fake, task_with_pr = setup
    cfg["instances"]["fake"]["merge_via"] = "native"
    _, wt = task_with_pr("Native")
    old = store.list_table(db, "prs")[0]["head_sha"]
    merge.tick(db, cfg)
    assert fake.prs()[0]["merge_requested"]["sha"] == old
    assert store.list_table(db, "prs")[0]["merge_requested_at"]
    sh("commit", "--allow-empty", "-qm", "human push", cwd=wt)      # a real push: origin moves past head_sha
    new = sh("rev-parse", "HEAD", cwd=wt)
    git.push(repo, wt, store.list_table(db, "prs")[0]["branch"])
    fake.set_pr(1, sha=new, merge_requested=None)             # push: platform cancels auto-merge
    watch.tick(db, cfg)
    row = store.list_table(db, "prs")[0]
    assert (row["head_sha"], row["state"], row["merge_requested_at"]) == (new, "ready", None)
    watch.tick(db, cfg); merge.tick(db, cfg)
    assert fake.prs()[0]["merge_requested"]["sha"] == new


def test_depends_on_order(setup):
    db, cfg, fake, task_with_pr = setup
    tid, _ = task_with_pr("Two PRs", key="api")
    db.execute("""INSERT INTO prs (task_id, key, repo, branch, number, url, state, depends_on)
                  VALUES (?, 'web', 'api', 'tq/web', 2, 'fake://2', 'mergeable', '["api", "zzz"]')""", (tid,))
    fake.open_pr("acme/api", "tq/web", "main", "web", "", draft=False)
    db.execute("""INSERT INTO prs (task_id, key, repo, branch, number, url, state, depends_on)
                  VALUES (?, 'zzz', 'api', 'tq/zzz', 3, 'fake://3', 'ready', '[]')""", (tid,))
    fake.open_pr("acme/api", "tq/zzz", "main", "zzz", "", draft=False)
    merge.tick(db, cfg)
    states = {p["key"]: p["state"] for p in store.list_table(db, "prs")}
    assert states == {"api": "merged", "web": "mergeable", "zzz": "ready"}


def test_blocked_task_is_not_merged(setup):
    db, cfg, fake, task_with_pr = setup
    tid, _ = task_with_pr("Blocked")
    blocker = store.add_task(db, title="blocker", source="user", state="in_review")
    db.execute("INSERT INTO deps (task_id, blocked_by_id) VALUES (?, ?)", (tid, blocker))
    merge.tick(db, cfg)
    assert "merge_requested" not in fake.prs()[0]


def test_parent_waits_for_subtasks_and_containers_complete(setup):
    db, cfg, fake, task_with_pr = setup
    container = store.add_task(db, title="Container", source="user", state="approved")
    parent, _ = task_with_pr("Parent with PR")
    sub, _ = task_with_pr("Sub", task_state="in_review", state="ready", parent=parent)
    db.execute("UPDATE tasks SET parent_id=? WHERE id=?", (container, parent))
    merge.tick(db, cfg)
    assert store.get_task(db, parent)["state"] == "mergeable"     # own PR merged, subtask open
    db.execute("UPDATE prs SET state='mergeable' WHERE task_id=?", (sub,))
    merge.tick(db, cfg)
    assert [store.get_task(db, t)["state"] for t in (sub, parent, container)] == ["done", "done", "done"]


def test_dependents_are_rebased_after_blocker_is_done(setup, repo):
    db, cfg, fake, task_with_pr = setup
    blocker, _ = task_with_pr("Blocker")
    dependent, wt = task_with_pr("Dependent", key="dep", state="ready", task_state="in_review")
    db.execute("INSERT INTO deps (task_id, blocked_by_id) VALUES (?, ?)", (dependent, blocker))
    sh("fetch", "-q", cwd=repo)                  # the fake merge does not move main: fast-forward it like a merge
    sh("push", "-q", "origin", f"origin/tq/api-{blocker}:refs/heads/main", cwd=repo)
    merge.tick(db, cfg)
    sh("fetch", "-q", cwd=repo)
    assert "Blocker" in sh("log", "--format=%s", f"origin/tq/dep-{dependent}", cwd=repo).splitlines()


def test_merge_error_needs_user_and_is_not_retried(setup, monkeypatch):
    db, cfg, fake, task_with_pr = setup
    tid, _ = task_with_pr("Broken")
    calls = []
    def fail(*a):
        calls.append(a)
        raise RuntimeError("merge refused")
    monkeypatch.setattr(type(fake), "merge", lambda self, *a: fail(*a))
    merge.tick(db, cfg)
    merge.tick(db, cfg)
    assert "merge refused" in store.get_task(db, tid)["attention"] and len(calls) == 1


@pytest.mark.parametrize("status", [405, 409])
def test_not_mergeable_right_now_goes_back_to_polling(setup, monkeypatch, status):
    """GitHub answers 405/409 when the PR conflicts or is behind. That is not a task error:
    the watcher must see the PR again to rebase it (it skips tasks with attention)."""
    import httpx
    db, cfg, fake, task_with_pr = setup
    tid, _ = task_with_pr("Conflicting")
    def refuse(self, *a):
        raise httpx.HTTPStatusError("refused", request=httpx.Request("PUT", "http://x"), response=httpx.Response(status))
    monkeypatch.setattr(type(fake), "merge", refuse)
    merge.tick(db, cfg)
    assert store.get_task(db, tid)["attention"] is None
    assert store.list_table(db, "prs")[0]["state"] == "ready"


def refusing(monkeypatch, fake, status):
    import httpx
    def refuse(self, *a):
        raise httpx.HTTPStatusError("refused", request=httpx.Request("PUT", "http://x"), response=httpx.Response(status))
    monkeypatch.setattr(type(fake), "merge", refuse)


def test_permanent_refusal_needs_user_after_a_few_rounds(setup, monkeypatch):
    db, cfg, fake, task_with_pr = setup
    tid, _ = task_with_pr("Never mergeable")
    refusing(monkeypatch, fake, 405)
    for _ in range(merge.REFUSALS):
        assert store.get_task(db, tid)["attention"] is None
        merge.tick(db, cfg)
        db.execute("UPDATE prs SET state='mergeable'")      # the watcher still thinks it is mergeable
    assert "refused" in store.get_task(db, tid)["attention"]


def test_other_http_errors_need_user_at_once(setup, monkeypatch):
    db, cfg, fake, task_with_pr = setup
    tid, _ = task_with_pr("Server error")
    refusing(monkeypatch, fake, 500)
    merge.tick(db, cfg)
    assert "refused" in store.get_task(db, tid)["attention"]


def head(repo, branch):
    sh("fetch", "-q", cwd=repo)
    return sh("rev-parse", f"origin/{branch}", cwd=repo)


def test_push_after_mergeable_waits_for_ci_on_new_head(setup, repo):
    db, cfg, fake, task_with_pr = setup
    tid, wt = task_with_pr("Pushed late")
    branch = f"tq/api-{tid}"
    sh("checkout", "-q", "main", cwd=repo)
    (repo / "new.txt").write_text("x\n"); sh("add", ".", cwd=repo); sh("commit", "-qm", "on main", cwd=repo)
    sh("push", "-q", "origin", "main", cwd=repo)
    fake.set_pr(1, behind=True)
    watch.tick(db, cfg)                                  # rebase + force push
    new = head(repo, branch)
    pr = store.list_table(db, "prs")[0]
    assert (pr["head_sha"], pr["state"], pr["ci"]) == (new, "ready", None)
    merge.tick(db, cfg)
    assert "merge_requested" not in fake.prs()[0]
    fake.set_pr(1, behind=False, sha=new, ci="none")     # GitHub: no check-runs yet
    watch.tick(db, cfg); merge.tick(db, cfg)
    assert "merge_requested" not in fake.prs()[0]
    fake.set_pr(1, ci="green")
    watch.tick(db, cfg); merge.tick(db, cfg)
    assert fake.prs()[0]["merge_requested"]["sha"] == new


@pytest.mark.parametrize("change", [{"ci": "red"}, {"sha": "0" * 40}])
def test_merge_rereads_status(setup, change):
    db, cfg, fake, task_with_pr = setup
    tid, _ = task_with_pr("Stale")
    fake.set_pr(1, **change)
    merge.tick(db, cfg)
    assert "merge_requested" not in fake.prs()[0]
    assert store.list_table(db, "prs")[0]["state"] == "ready"
    assert store.get_task(db, tid)["attention"] is None


def test_unknown_head_is_not_merged(setup):
    db, cfg, fake, task_with_pr = setup
    task_with_pr("Old row")
    db.execute("UPDATE prs SET head_sha=NULL")
    merge.tick(db, cfg)
    assert "merge_requested" not in fake.prs()[0]


def test_cancelled_task_is_not_merged(setup):
    db, cfg, fake, task_with_pr = setup
    tid, _ = task_with_pr("Cancel me")
    actions.act(db, cfg, tid, "cancel")
    merge.tick(db, cfg)
    assert "merge_requested" not in fake.prs()[0]


def test_parent_completes_when_a_subtask_is_cancelled(setup):
    db, cfg, fake, task_with_pr = setup
    container = store.add_task(db, title="Container", source="user", state="approved")
    parent, _ = task_with_pr("Parent with PR")
    a, _ = task_with_pr("A", task_state="in_review", state="mergeable", parent=parent)
    b = store.add_task(db, title="B", source="user", state="approved", parent_id=parent)
    db.execute("UPDATE tasks SET parent_id=? WHERE id=?", (container, parent))
    actions.cancel(db, b)
    merge.tick(db, cfg)
    merge.tick(db, cfg)                       # one merge per repo per tick
    assert [store.get_task(db, t)["state"] for t in (a, parent, container)] == ["done", "done", "done"]


def test_container_with_only_cancelled_subtasks_is_cancelled(setup):
    db, cfg, fake, task_with_pr = setup
    container = store.add_task(db, title="Container", source="user", state="approved")
    sub = store.add_task(db, title="Sub", source="user", state="approved", parent_id=container)
    actions.cancel(db, sub)
    merge.tick(db, cfg)
    task = store.get_task(db, container)
    assert (task["state"], task["error"]) == ("cancelled", "all subtasks cancelled")


def test_done_clears_attention(setup):
    db, cfg, fake, task_with_pr = setup
    cfg["instances"]["fake"]["automerge"] = False
    tid, _ = task_with_pr("Human merges")
    store.update_task(db, tid, attention="merge of x refused")
    db.execute("UPDATE prs SET state='merged' WHERE task_id=?", (tid,))
    merge.complete(db, cfg)
    t = store.get_task(db, tid)
    assert t["state"] == "done" and t["attention"] is None


def test_cancel_implementing_task_cleans_up(setup, repo, env):
    from tq import actions
    db, cfg, fake, _ = setup
    tid = store.add_task(db, title="Impl", source="user", state="implementing", instance="fake",
                         ext_ref=fake.create("Impl", "", parent=None))
    branch = f"tq/api-{tid}"
    wt = git.worktree(repo, env / "wt" / branch / "api", ref="origin/main", branch=branch)
    sh("commit", "--allow-empty", "-qm", "x", cwd=wt)
    git.push(repo, wt, branch)
    db.execute("INSERT INTO prs (task_id, key, repo, branch, state, depends_on) VALUES (?,?,?,?,?,?)",
               (tid, "api", "api", branch, "planned", "[]"))
    actions.act(db, cfg, tid, "cancel")
    merge.tick(db, cfg)
    assert not wt.exists()
    assert sh("branch", "--list", branch, cwd=repo) == ""
    assert sh("ls-remote", "origin", branch, cwd=repo) == ""


def test_cancel_closes_open_pr(setup, repo):
    from tq import actions
    db, cfg, fake, task_with_pr = setup
    tid, wt = task_with_pr("Cancel me", state="ready", task_state="in_review")
    actions.act(db, cfg, tid, "cancel")
    merge.tick(db, cfg)
    assert fake.prs()[0]["state"] == "closed"
    assert not wt.exists()
    assert sh("ls-remote", "origin", f"tq/api-{tid}", cwd=repo) == ""


def advance_main(repo, name="main.txt"):
    sh("checkout", "-q", "main", cwd=repo)
    (repo / name).write_text("x\n"); sh("add", ".", cwd=repo); sh("commit", "-qm", f"main {name}", cwd=repo)
    sh("push", "-q", "origin", "main", cwd=repo)


def states(db):
    return {r["task_id"]: r["state"] for r in store.list_table(db, "prs")}


def test_one_merge_per_repo_per_tick(setup):
    db, cfg, fake, task_with_pr = setup
    a, _ = task_with_pr("A", key="a")
    b, _ = task_with_pr("B", key="b")
    merge.tick(db, cfg)
    assert sorted(states(db).values()) == ["mergeable", "merged"]


def test_merge_order_follows_priority(setup):
    db, cfg, fake, task_with_pr = setup
    low, _ = task_with_pr("Low", key="low")
    high, _ = task_with_pr("High", key="high")
    db.execute("UPDATE tasks SET priority='P3' WHERE id=?", (low,))
    db.execute("UPDATE tasks SET priority='P0' WHERE id=?", (high,))
    merge.tick(db, cfg)
    assert states(db) == {low: "mergeable", high: "merged"}


def test_behind_pr_is_not_merged(setup, repo):
    db, cfg, fake, task_with_pr = setup
    tid, _ = task_with_pr("Behind")
    advance_main(repo)
    merge.tick(db, cfg)
    assert "merge_requested" not in fake.prs()[0]
    assert states(db) == {tid: "ready"}


def test_pending_native_merge_blocks_repo(setup):
    db, cfg, fake, task_with_pr = setup
    cfg["instances"]["fake"]["merge_via"] = "native"
    a, _ = task_with_pr("A", key="a")
    b, _ = task_with_pr("B", key="b")
    merge.tick(db, cfg)
    pa = store.list_table(db, "prs")[0]
    assert (pa["state"], bool(pa["merge_requested_at"])) == ("mergeable", True)
    merge.tick(db, cfg)
    assert "merge_requested" not in fake.prs()[1]


def test_lower_priority_waits_for_rebase_agent(setup):
    db, cfg, fake, task_with_pr = setup
    x, _ = task_with_pr("X", key="x", state="ready", task_state="in_review")
    y, _ = task_with_pr("Y", key="y")
    db.execute("UPDATE tasks SET priority='P0' WHERE id=?", (x,))
    db.execute("UPDATE tasks SET priority='P2' WHERE id=?", (y,))
    x_pr = store.list_table(db, "prs")[0]["id"]
    run = store.start_pr_run(db, x, x_pr, "fix_rebase")
    merge.tick(db, cfg)
    assert states(db)[y] == "mergeable" and "merge_requested" not in fake.prs()[1]
    store.update_run(db, run, result="done")
    merge.tick(db, cfg)
    assert states(db)[y] == "merged"
