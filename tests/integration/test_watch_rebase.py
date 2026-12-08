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


def test_review_agent_that_leaves_rebase_open_is_aborted(setup, repo, fake_claude):
    db, cfg, fake, wt = setup
    advance_main(repo, "file.txt", "main\n")
    fake_claude.behave("tq done")
    db.execute("INSERT INTO runs (task_id, pr_id, role, session_id, started_at, result) VALUES (1, 1, 'fix_review', 'rev00001', 'x', 'done')")
    subprocess.run(["git", "fetch", "-q"], cwd=wt)
    subprocess.run(["git", "rebase", "origin/main"], cwd=wt, capture_output=True)
    watch.runs_tick(db, cfg)
    assert not git.rebase_in_progress(wt)
    assert store.get_task(db, 1)["attention"] is None


def test_fix_ci_agent_that_leaves_rebase_open_pushes_its_commit(setup, repo, fake_claude):
    db, cfg, fake, wt = setup
    advance_main(repo, "file.txt", "main\n")
    (wt / "fix.txt").write_text("fix\n")
    sh("add", "fix.txt", cwd=wt)
    sh("commit", "-q", "-m", "ci fix", cwd=wt)
    fake_claude.behave("tq done")
    db.execute("INSERT INTO runs (task_id, pr_id, role, session_id, started_at, result) VALUES (1, 1, 'fix_ci', 'ci000001', 'x', 'done')")
    sh("fetch", "-q", cwd=wt)
    subprocess.run(["git", "rebase", "origin/main"], cwd=wt, capture_output=True)
    assert git.rebase_in_progress(wt)
    watch.runs_tick(db, cfg)
    assert not git.rebase_in_progress(wt)
    assert remote_log(repo)[0] == "ci fix"
    assert store.get_task(db, 1)["attention"] is None
    assert store.list_table(db, "prs")[0]["pushed_sha"] == git.head(wt)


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


def test_retry_keeps_lease_on_own_push(setup, repo, fake_claude):
    """A local rebase succeeded, the push failed: after tq retry the remote tip is still tq's own push."""
    db, cfg, fake, wt = setup
    advance_main(repo, "other.txt", "x\n")
    sh("fetch", "-q", "origin", cwd=wt)
    sh("rebase", "-q", "origin/main", cwd=wt)
    store.update_task(db, 1, attention="PR fake://1: push failed: x")
    actions.retry(db, 1)
    fake.set_pr(1, ci="green", behind=True)
    watch.tick(db, cfg)
    assert store.get_task(db, 1)["attention"] is None
    assert remote_log(repo)[:2] == ["branch change", "main changes other.txt"]
    assert db.execute("SELECT pushed_sha FROM prs").fetchone()[0] == git.remote_head(repo, BRANCH)


def test_rejected_fix_push_counts_the_round(setup, repo, fake_claude):
    db, cfg, fake, wt = setup
    foreign_commit(repo, "review.txt")
    fake.set_pr(1, ci="red", log="boom")
    fake_claude.behave("cd api && echo fixed > fix.txt && git add fix.txt && git commit -qm fix && tq done")
    watch.tick(db, cfg)
    fake_claude.wait_idle()
    watch.runs_tick(db, cfg)
    assert "push failed" in store.get_task(db, 1)["attention"]
    assert store.list_table(db, "prs")[0]["fix_rounds"] == 1   # else every tick starts a new fix agent
    assert "reviewer review.txt" in remote_log(repo)


def pr_row(db, pr_id=1):
    return db.execute("SELECT * FROM prs WHERE id=?", (pr_id,)).fetchone()


def test_behind_main_is_rebased_without_platform_flag(setup, repo, fake_claude):
    db, cfg, fake, wt = setup
    cfg["instances"]["fake"]["automerge"] = True
    advance_main(repo, "other.txt", "x\n")
    fake.set_pr(1, ci="green")
    watch.tick(db, cfg)
    assert remote_log(repo)[:2] == ["branch change", "main changes other.txt"]
    assert store.running_runs(db) == []
    assert pr_row(db)["rebases"] == 1


def test_without_automerge_behind_main_is_left_alone(setup, repo, fake_claude):
    db, cfg, fake, wt = setup
    advance_main(repo, "other.txt", "x\n")
    fake.set_pr(1, ci="green")
    watch.tick(db, cfg)
    assert "main changes other.txt" not in remote_log(repo)
    assert pr_row(db)["rebases"] == 0


def test_second_conflict_in_repo_waits_for_first_agent(setup, repo, env, fake_claude):
    db, cfg, fake, wt = setup
    branch2 = "tq/t2-rebase"
    t2 = store.add_task(db, title="Rebase me too", source="user", state="in_review", priority="P0",
                        plan_md="---\nprs: []\n---\n## Spec\nS\n")
    wt2 = git.worktree(repo, env / "wt" / branch2 / "api", ref="origin/main", branch=branch2)
    (wt2 / "file.txt").write_text("branch2\n")
    sh("add", ".", cwd=wt2); sh("commit", "-qm", "branch2 change", cwd=wt2)
    sha2 = git.push(repo, wt2, branch2)
    fake.open_pr("acme/api", branch2, "main", "Rebase me too", "", draft=False)
    db.execute("""INSERT INTO prs (task_id, key, repo, branch, number, url, state, pushed_sha)
                  VALUES (?, 'api', 'api', ?, 2, 'fake://2', 'ready', ?)""", (t2, branch2, sha2))
    advance_main(repo, "file.txt", "main\n")
    fake.set_pr(1, ci="green", conflict=True)
    fake.set_pr(2, ci="green", conflict=True)
    fake_claude.behave("sleep 5")
    watch.tick(db, cfg)
    [run] = store.running_runs(db)
    assert (run["role"], run["pr_id"]) == ("fix_rebase", 2)       # P0 task goes first
    assert not git.rebase_in_progress(wt)
    assert pr_row(db, 1)["fix_rounds"] == 0


def test_rebase_agent_counter(setup, repo, fake_claude):
    db, cfg, fake, wt = setup
    advance_main(repo, "file.txt", "main\n")
    fake.set_pr(1, ci="green", conflict=True)
    fake_claude.behave('cd api && echo resolved > file.txt && git add file.txt && GIT_EDITOR=true git rebase --continue && tq done')
    watch.tick(db, cfg)
    assert (pr_row(db)["rebase_agents"], pr_row(db)["rebases"]) == (1, 0)
    fake_claude.wait_idle()
    watch.runs_tick(db, cfg)
    assert "main changes file.txt" in remote_log(repo)
    assert (pr_row(db)["rebase_agents"], pr_row(db)["rebases"]) == (1, 1)
