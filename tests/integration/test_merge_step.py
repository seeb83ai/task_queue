import pytest

from tq import git, store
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
        fake.set_pr(number, ci="green", approvals=1)
        db.execute("INSERT INTO prs (task_id, key, repo, branch, number, url, state, depends_on) VALUES (?,?,?,?,?,?,?,?)",
                   (tid, key, "api", branch, number, url, state, depends_on))
        return tid, wt

    return db, cfg, fake, task_with_pr


def test_service_merge_completes_task(setup, repo):
    db, cfg, fake, task_with_pr = setup
    tid, wt = task_with_pr("Ship it")
    merge.tick(db, cfg)
    assert fake.prs()[0]["merge_requested"] == {"method": "squash", "native": False}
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
    db.execute("INSERT INTO deps VALUES (?, ?)", (tid, blocker))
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
    db.execute("INSERT INTO deps VALUES (?, ?)", (dependent, blocker))
    sh("checkout", "-q", "main", cwd=repo)
    (repo / "new.txt").write_text("x\n"); sh("add", ".", cwd=repo); sh("commit", "-qm", "merged blocker", cwd=repo)
    sh("push", "-q", "origin", "main", cwd=repo)
    merge.tick(db, cfg)
    sh("fetch", "-q", cwd=repo)
    assert "merged blocker" in sh("log", "--format=%s", f"origin/tq/dep-{dependent}", cwd=repo)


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


def test_cancelled_task_is_not_merged(setup):
    from tq import actions
    db, cfg, fake, task_with_pr = setup
    tid, _ = task_with_pr("Cancel me")
    actions.act(db, cfg, tid, "cancel")
    merge.tick(db, cfg)
    assert "merge_requested" not in fake.prs()[0]
