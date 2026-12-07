import pytest

from tq import git, store
from tq.platforms.fake import Fake
from tq.steps import watch

from conftest import git as sh

BRANCH = "tq/t1-fix"
COMMIT_FIX = 'cd api && echo fixed > fix.txt && git add fix.txt && git commit -qm fix && tq done'


@pytest.fixture
def setup(env, cfg, repo):
    cfg["instances"]["fake"] = {"type": "fake", "path": str(env / "fake"), "required_approvals": 1}
    cfg["repos"][0] |= {"instance": "fake", "project": "acme/api"}
    cfg["workflow"] = {"fix_rounds_per_pr": 2}
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="Fix", source="user", state="in_review", plan_md="---\nprs: []\n---\n## Spec\nS\n## PR api\nP\n")
    wt = git.worktree(repo, env / "wt" / BRANCH / "api", ref="origin/main", branch=BRANCH)
    sh("commit", "--allow-empty", "-qm", "work", cwd=wt)
    git.push(repo, wt, BRANCH)
    fake = Fake("fake", cfg["instances"]["fake"])
    number, url = fake.open_pr("acme/api", BRANCH, "main", "Fix", "Closes x", draft=True)
    pr = db.execute("INSERT INTO prs (task_id, key, repo, branch, number, url, state) VALUES (?, 'api', 'api', ?, ?, ?, 'draft')",
                    (tid, BRANCH, number, url)).lastrowid
    return db, cfg, tid, pr, fake, wt


@pytest.mark.parametrize("ci", ["green", "none"])   # none: the repo has no CI at all
def test_green_draft_is_marked_ready(setup, fake_claude, ci):
    db, cfg, tid, pr, fake, _ = setup
    fake.set_pr(1, ci=ci)
    watch.tick(db, cfg)
    assert store.list_table(db, "prs")[0]["state"] == "ready"
    assert fake.prs()[0]["draft"] is False


def test_red_ci_starts_fix_agent_then_pushes(setup, fake_claude, repo):
    db, cfg, tid, pr, fake, wt = setup
    fake.set_pr(1, ci="red", log="AssertionError: boom")
    fake_claude.behave(COMMIT_FIX)
    watch.tick(db, cfg)
    [run] = store.running_runs(db)
    assert (run["role"], run["pr_id"]) == ("fix_ci", pr)
    call = next(c for c in fake_claude.calls() if "--bg" in c["argv"])
    assert call["cwd"] == str(wt.parent) and "AssertionError: boom" in call["argv"][-1]

    watch.tick(db, cfg)                      # still running: no second agent
    assert len([c for c in fake_claude.calls() if "--bg" in c["argv"]]) == 1

    fake_claude.wait_idle()
    watch.tick(db, cfg)
    sh("fetch", "-q", cwd=repo)
    assert sh("log", "-1", "--format=%s", f"origin/{BRANCH}", cwd=repo) == "fix"
    assert store.list_table(db, "prs")[0]["fix_rounds"] == 1
    assert any(c["argv"][:1] == ["stop"] for c in fake_claude.calls())


def test_fix_resumes_implement_session_when_free(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    db.execute("INSERT INTO runs (task_id, role, session_id, started_at, result) VALUES (?, 'implement', 'impl0001', 'x', 'done')", (tid,))
    fake_claude.add("impl0001")
    fake.set_pr(1, ci="red", log="boom")
    fake_claude.behave("sleep 5")
    watch.tick(db, cfg)
    call = next(c for c in fake_claude.calls() if "--bg" in c["argv"])
    assert call["argv"][call["argv"].index("--resume") + 1] == "impl0001-0000-4000-8000-000000000000"


def test_fix_starts_fresh_when_the_implement_session_was_removed(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    db.execute("INSERT INTO runs (task_id, role, session_id, started_at, result) VALUES (?, 'implement', 'gone0001', 'x', 'stopped')", (tid,))
    fake.set_pr(1, ci="red", log="boom")
    fake_claude.behave("sleep 5")
    watch.tick(db, cfg)
    call = next(c for c in fake_claude.calls() if "--bg" in c["argv"])
    assert "--resume" not in call["argv"] and "boom" in call["argv"][-1]
    assert store.get_task(db, tid)["attention"] is None


def test_fix_rounds_limit_needs_user(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    db.execute("UPDATE prs SET fix_rounds=2")
    fake.set_pr(1, ci="red", log="boom")
    watch.tick(db, cfg)
    assert store.running_runs(db) == []
    assert "fix rounds" in store.get_task(db, tid)["attention"]


def test_approved_green_becomes_mergeable_and_back(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    fake.set_pr(1, ci="green", draft=False, approvals=1)
    watch.tick(db, cfg)
    assert store.list_table(db, "prs")[0]["state"] == "mergeable"
    assert store.get_task(db, tid)["state"] == "mergeable"
    fake.set_pr(1, approvals=0)
    watch.tick(db, cfg)
    assert store.list_table(db, "prs")[0]["state"] == "ready"
    assert store.get_task(db, tid)["state"] == "in_review"


def test_open_threads_block_mergeable(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    fake.set_pr(1, ci="green", draft=False, approvals=1, open_threads=1)
    watch.tick(db, cfg)
    assert store.list_table(db, "prs")[0]["state"] == "ready"


def test_only_tracked_prs_are_watched(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    fake.open_pr("acme/api", "someone-else", "main", "Other", "", draft=False)
    fake.set_pr(2, ci="red", log="x")
    watch.tick(db, cfg)
    assert store.running_runs(db) == []


def test_external_merge_and_close(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    fake.set_pr(1, state="merged")
    watch.tick(db, cfg)
    assert store.list_table(db, "prs")[0]["state"] == "merged"


def test_start_fix_worktree_failure_fails_run_and_sets_attention(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    number, url = fake.open_pr("acme/api", "tq/never-pushed", "main", "Ghost", "x", draft=True)
    ghost = db.execute("INSERT INTO prs (task_id, key, repo, branch, number, url, state) VALUES (?, 'ghost', 'api', 'tq/never-pushed', ?, ?, 'draft')",
                       (tid, number, url)).lastrowid
    fake.set_pr(number, ci="red", log="boom")
    watch.tick(db, cfg)
    runs = [r for r in store.list_table(db, "runs") if r["pr_id"] == ghost]
    assert [r["result"] for r in runs] == ["failed"]
    assert store.get_task(db, tid)["attention"]
