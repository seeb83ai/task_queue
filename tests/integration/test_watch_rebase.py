import pytest

from tq import git, store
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
    git.push(repo, wt, BRANCH)
    fake = Fake("fake", cfg["instances"]["fake"])
    fake.open_pr("acme/api", BRANCH, "main", "Rebase me", "", draft=False)
    db.execute("INSERT INTO prs (task_id, key, repo, branch, number, url, state) VALUES (?, 'api', 'api', ?, 1, 'fake://1', 'ready')",
               (tid, BRANCH))
    return db, cfg, fake, wt


def advance_main(repo, name, content):
    sh("checkout", "-q", "main", cwd=repo)
    (repo / name).write_text(content)
    sh("add", ".", cwd=repo)
    sh("commit", "-qm", f"main changes {name}", cwd=repo)
    sh("push", "-q", "origin", "main", cwd=repo)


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
    assert "rebase" in store.get_task(db, 1)["attention"]
