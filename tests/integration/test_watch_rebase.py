import subprocess

import pytest

from tq import actions, git, store
from tq.platforms.fake import Fake
from tq.steps import watch

from conftest import git as sh

BRANCH = "tq/t1-rebase"


@pytest.fixture
def setup(env, cfg, repo):
    cfg["instances"]["fake"] = {"type": "fake", "path": str(env / "fake")}
    cfg["repos"][0] |= {"instance": "fake", "project": "acme/api"}
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="Rebase me", source="user", state="in_review", plan_md="---\nprs: []\n---\n## Spec\nS\n")
    wt = git.worktree(repo, env / "wt" / BRANCH / "api", ref="origin/main", branch=BRANCH)
    (wt / "file.txt").write_text("branch\n")
    sh("add", ".", cwd=wt)
    sh("commit", "-qm", "branch change", cwd=wt)
    sha = git.push(repo, wt, BRANCH)
    fake = Fake("fake", cfg["instances"]["fake"])
    fake.open_pr("acme/api", BRANCH, "main", "Rebase me", "", draft=False)
    db.execute("""INSERT INTO prs (task_id, key, repo, branch, number, url, state, pushed_sha)
                  VALUES (?, 'api', 'api', ?, 1, 'fake://1', 'ready', ?)""", (tid, BRANCH, sha))
    return db, cfg, fake, wt


def advance_main(repo, name, content):
    sh("checkout", "-q", "main", cwd=repo)
    (repo / name).write_text(content)
    sh("add", ".", cwd=repo)
    sh("commit", "-qm", f"main changes {name}", cwd=repo)
    sh("push", "-q", "origin", "main", cwd=repo)


def foreign_commit(repo, name):
    """A reviewer pushes to the tq branch. BRANCH is checked out in wt, so commit on a detached HEAD."""
    sh("fetch", "-q", "origin", cwd=repo)
    sh("checkout", "-q", "--detach", f"origin/{BRANCH}", cwd=repo)
    (repo / name).write_text("reviewer\n")
    sh("add", ".", cwd=repo)
    sh("commit", "-qm", f"reviewer {name}", cwd=repo)
    sh("push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}", cwd=repo)
    sh("checkout", "-q", "main", cwd=repo)


def remote_log(repo):
    sh("fetch", "-q", cwd=repo)
    return sh("log", "--format=%s", f"origin/{BRANCH}", cwd=repo).splitlines()


def test_behind_is_rebased_without_agent(setup, repo, fake_claude):
    db, cfg, fake, wt = setup
    advance_main(repo, "other.txt", "x\n")
    fake.set_pr(1, ci="green", behind=True)
    watch.tick(db, cfg)
    assert store.running_runs(db) == []
    sh("fetch", "-q", cwd=repo)
    log = sh("log", "--format=%s", f"origin/{BRANCH}", cwd=repo).splitlines()
    assert log[:2] == ["branch change", "main changes other.txt"]


def test_conflict_starts_rebase_agent_and_force_pushes(setup, repo, fake_claude):
    db, cfg, fake, wt = setup
    advance_main(repo, "file.txt", "main\n")
    fake.set_pr(1, ci="green", conflict=True)
    fake_claude.behave('cd api && echo resolved > file.txt && git add file.txt && GIT_EDITOR=true git rebase --continue && tq done')
    watch.tick(db, cfg)
    [run] = store.running_runs(db)
    assert run["role"] == "fix_rebase"
    prompt = next(c for c in fake_claude.calls() if "--bg" in c["argv"])["argv"][-1]
    assert "file.txt" in prompt
    fake_claude.wait_idle()
    watch.runs_tick(db, cfg)
    sh("fetch", "-q", cwd=repo)
    assert sh("show", f"origin/{BRANCH}:file.txt", cwd=repo) == "resolved"
    assert "main changes file.txt" in sh("log", "--format=%s", f"origin/{BRANCH}", cwd=repo)


def test_rebase_agent_that_leaves_rebase_open_does_not_push(setup, repo, fake_claude):
    db, cfg, fake, wt = setup
    advance_main(repo, "file.txt", "main\n")
    fake.set_pr(1, ci="green", conflict=True)
    fake_claude.behave("tq done")
    watch.tick(db, cfg)
    fake_claude.wait_idle()
    watch.runs_tick(db, cfg)
    sh("fetch", "-q", cwd=repo)
    assert sh("show", f"origin/{BRANCH}:file.txt", cwd=repo) == "branch"
    assert not git.rebase_in_progress(wt)                       # aborted, not left behind for the next round
    assert store.list_table(db, "prs")[0]["fix_rounds"] == 1    # counts against the cap
    assert store.get_task(db, 1)["attention"] is None           # the watcher tries again until the cap


def test_review_agent_that_leaves_rebase_open_needs_user(setup, repo, fake_claude):
    db, cfg, fake, wt = setup
    advance_main(repo, "file.txt", "main\n")
    fake_claude.behave("tq done")
    db.execute("INSERT INTO runs (task_id, pr_id, role, session_id, started_at, result) VALUES (1, 1, 'fix_review', 'rev00001', 'x', 'done')")
    subprocess.run(["git", "fetch", "-q"], cwd=wt)
    subprocess.run(["git", "rebase", "origin/main"], cwd=wt, capture_output=True)
    watch.runs_tick(db, cfg)
    assert "rebase" in store.get_task(db, 1)["attention"]


def test_stale_rebase_in_worktree_is_aborted_and_retried(setup, repo, fake_claude):
    db, cfg, fake, wt = setup
    advance_main(repo, "file.txt", "main\n")
    sh("fetch", "-q", cwd=wt)
    subprocess.run(["git", "rebase", "origin/main"], cwd=wt, capture_output=True)   # a dead agent's leftover
    (wt / "file.txt").write_text("resolved\n")
    sh("add", "file.txt", cwd=wt)          # resolved but never continued: no unmerged files are left
    assert git.rebase_in_progress(wt)
    fake.set_pr(1, ci="green", conflict=True)
    fake_claude.behave("sleep 5")
    watch.tick(db, cfg)
    [run] = store.running_runs(db)
    assert run["role"] == "fix_rebase"
    assert store.get_task(db, 1)["attention"] is None


def test_foreign_commit_blocks_rebase(setup, repo, fake_claude):
    db, cfg, fake, wt = setup
    foreign_commit(repo, "review.txt")
    advance_main(repo, "other.txt", "x\n")
    fake.set_pr(1, ci="green", behind=True)
    watch.tick(db, cfg)
    assert "reviewer review.txt" in remote_log(repo)
    assert "fake://1" in store.get_task(db, 1)["attention"]
    assert store.running_runs(db) == []


def test_foreign_commit_blocks_conflict_agent(setup, repo, fake_claude):
    db, cfg, fake, wt = setup
    foreign_commit(repo, "review.txt")
    advance_main(repo, "file.txt", "main\n")
    fake.set_pr(1, ci="green", conflict=True)
    watch.tick(db, cfg)
    assert store.running_runs(db) == []
    assert "fake://1" in store.get_task(db, 1)["attention"]


def test_rebase_after_fix_push_still_works(setup, repo, fake_claude):
    db, cfg, fake, wt = setup
    fake.set_pr(1, ci="red", log="boom")
    fake_claude.behave("cd api && echo fixed > fix.txt && git add fix.txt && git commit -qm fix && tq done")
    watch.tick(db, cfg)
    fake_claude.wait_idle()
    watch.runs_tick(db, cfg)
    assert remote_log(repo)[0] == "fix"
    advance_main(repo, "other.txt", "x\n")
    fake.set_pr(1, ci="green", behind=True)
    watch.tick(db, cfg)
    assert store.get_task(db, 1)["attention"] is None
    assert remote_log(repo)[:3] == ["fix", "branch change", "main changes other.txt"]


def test_retry_after_integrating_foreign_commit(setup, repo, fake_claude):
    db, cfg, fake, wt = setup
    foreign_commit(repo, "review.txt")
    advance_main(repo, "other.txt", "x\n")
    fake.set_pr(1, ci="green", behind=True)
    watch.tick(db, cfg)
    assert store.get_task(db, 1)["attention"]
    sh("fetch", "-q", "origin", cwd=wt)
    sh("reset", "-q", "--hard", f"origin/{BRANCH}", cwd=wt)
    actions.retry(db, 1)
    watch.tick(db, cfg)
    assert store.get_task(db, 1)["attention"] is None
    assert remote_log(repo)[:3] == ["reviewer review.txt", "branch change", "main changes other.txt"]


def test_rejected_fix_push_counts_the_round(setup, repo, fake_claude):
    db, cfg, fake, wt = setup
    foreign_commit(repo, "review.txt")
    fake.set_pr(1, ci="red", log="boom")
    fake_claude.behave("cd api && echo fixed > fix.txt && git add fix.txt && git commit -qm fix && tq done")
    watch.tick(db, cfg)
    fake_claude.wait_idle()
    watch.runs_tick(db, cfg)
    assert "commits tq did not push" in store.get_task(db, 1)["attention"]
    assert store.list_table(db, "prs")[0]["fix_rounds"] == 1   # else every tick starts a new fix agent
    assert "reviewer review.txt" in remote_log(repo)


FIX = "cd api && echo fixed > fix.txt && git add fix.txt && git commit -qm fix && tq done"


def test_fix_push_after_local_rebase_is_force_pushed_with_lease(setup, repo, fake_claude):
    """PR 7: the fix agent rebased onto main, so its push is rejected as non-fast-forward."""
    db, cfg, fake, wt = setup
    fake.set_pr(1, ci="red", log="boom")
    fake_claude.behave(FIX)
    watch.tick(db, cfg)
    fake_claude.wait_idle()
    advance_main(repo, "other.txt", "x\n")
    sh("fetch", "-q", cwd=wt)
    sh("rebase", "-q", "origin/main", cwd=wt)
    watch.runs_tick(db, cfg)
    assert remote_log(repo)[:3] == ["fix", "branch change", "main changes other.txt"]
    assert store.get_task(db, 1)["attention"] is None
    pr = store.list_table(db, "prs")[0]
    assert pr["fix_rounds"] == 1
    assert pr["pushed_sha"] == sh("rev-parse", f"origin/{BRANCH}", cwd=repo)
    assert db.execute("SELECT result FROM runs WHERE role='fix_ci'").fetchone()[0] == "stopped"


def test_fix_push_conflict_starts_rebase_agent(setup, repo, fake_claude):
    db, cfg, fake, wt = setup
    fake.set_pr(1, ci="red", log="boom")
    fake_claude.behave(FIX)
    watch.tick(db, cfg)
    fake_claude.wait_idle()
    advance_main(repo, "other.txt", "x\n")
    sh("fetch", "-q", cwd=wt)
    sh("rebase", "-q", "origin/main", cwd=wt)        # local history rewritten
    advance_main(repo, "file.txt", "main\n")         # the service rebase conflicts
    fake_claude.behave("sleep 5")
    watch.runs_tick(db, cfg)
    [run] = store.running_runs(db)
    assert run["role"] == "fix_rebase"
    assert store.get_task(db, 1)["attention"] is None
    assert store.list_table(db, "prs")[0]["fix_rounds"] == 2


def test_fix_start_aborts_leftover_rebase(setup, repo, fake_claude):
    db, cfg, fake, wt = setup
    advance_main(repo, "file.txt", "main\n")
    sh("fetch", "-q", cwd=wt)
    subprocess.run(["git", "rebase", "origin/main"], cwd=wt, capture_output=True)   # a fix_rebase agent's leftover
    assert git.rebase_in_progress(wt)
    fake.set_pr(1, ci="red", log="boom")
    fake_claude.behave("sleep 5")
    watch.tick(db, cfg)
    [run] = store.running_runs(db)
    assert run["role"] == "fix_ci"
    assert not git.rebase_in_progress(wt)
