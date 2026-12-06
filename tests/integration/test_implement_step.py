import pytest

from tq import actions, store
from tq.platforms.fake import Fake
from tq.steps import implement

from conftest import git as sh

PLAN = """---
prs:
  - {key: api, repo: api}
---
## Spec
Add ok.txt.
## PR api
Create ok.txt.
"""
COMMIT_OK = 'cd api && echo ok > ok.txt && git add ok.txt && git commit -qm "add ok" && tq done'


@pytest.fixture
def setup(env, cfg):
    cfg["instances"]["fake"] = {"type": "fake", "path": str(env / "fake")}
    cfg["repos"][0] |= {"instance": "fake", "project": "acme/api", "checks": ["test -f ok.txt"]}
    cfg["workflow"] = {"check_retries": 2}
    cfg["models"]["implement"] = {"model": "sonnet", "effort": "medium"}
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="Add ok file", source="user", state="planned", plan_md=PLAN)
    actions.act(db, cfg, tid, "approve")
    return db, cfg, tid, Fake("fake", cfg["instances"]["fake"])


def test_claim_starts_agent_on_branch_worktree(env, setup, fake_claude):
    db, cfg, tid, fake = setup
    fake_claude.behave("sleep 5")
    implement.tick(db, cfg)
    task = store.get_task(db, tid)
    assert task["state"] == "implementing"
    assert fake.fetch(task["ext_ref"]).status == "in_progress"
    wt = env / "wt" / "tq" / "add-ok-file-add-ok-file" / "api"
    call = next(c for c in fake_claude.calls() if "--bg" in c["argv"])
    assert call["cwd"] == str(wt.parent)
    assert sh("rev-parse", "--abbrev-ref", "HEAD", cwd=wt) == "tq/add-ok-file-add-ok-file"
    assert "Create ok.txt." in call["argv"][-1]


def test_green_checks_push_and_open_draft_pr(env, setup, fake_claude, repo):
    db, cfg, tid, fake = setup
    fake_claude.behave(COMMIT_OK)
    implement.tick(db, cfg)
    fake_claude.wait_idle()
    implement.tick(db, cfg)

    task = store.get_task(db, tid)
    assert task["state"] == "in_review"
    [pr] = store.list_table(db, "prs")
    assert (pr["state"], pr["number"], pr["branch"]) == ("draft", 1, "tq/add-ok-file-add-ok-file")
    [opened] = fake.prs()
    assert opened["draft"] and opened["base"] == "main" and opened["project"] == "acme/api"
    assert opened["body"].startswith(f"Closes {task['ext_ref']}")
    assert sh("ls-remote", "origin", "tq/add-ok-file-add-ok-file", cwd=repo)       # pushed
    assert fake.fetch(task["ext_ref"]).status == "in_review"
    assert any(c["argv"][:1] == ["stop"] for c in fake_claude.calls())
    assert (env / "wt" / "tq" / "add-ok-file-add-ok-file" / "api").exists()          # kept for step 4


def test_red_checks_resume_then_needs_user(env, setup, fake_claude):
    db, cfg, tid, fake = setup
    fake_claude.behave('cd api && git commit -q --allow-empty -m wip && tq done')        # never creates ok.txt
    implement.tick(db, cfg)
    for _ in range(3):
        fake_claude.wait_idle()
        implement.tick(db, cfg)
    resumes = [c for c in fake_claude.calls() if "--resume" in c["argv"]]
    assert len(resumes) == 2 and "test -f ok.txt" in resumes[0]["argv"][-1]
    task = store.get_task(db, tid)
    assert task["state"] == "implementing" and "checks failed" in task["attention"]
    assert fake.prs() == []


def test_no_commits_counts_as_failed_check(env, setup, fake_claude):
    db, cfg, tid, fake = setup
    fake_claude.behave("tq done")
    implement.tick(db, cfg)
    fake_claude.wait_idle()
    implement.tick(db, cfg)
    resume = next(c for c in fake_claude.calls() if "--resume" in c["argv"])
    assert "no commits" in resume["argv"][-1]


def test_blocked_and_prless_tasks_are_not_claimed(env, setup, fake_claude):
    db, cfg, tid, fake = setup
    blocker = store.add_task(db, title="blocker", source="user", state="new")
    db.execute("INSERT INTO deps VALUES (?, ?)", (tid, blocker))
    store.add_task(db, title="container", source="user", state="approved")   # no PRs
    fake_claude.behave("sleep 5")
    implement.tick(db, cfg)
    assert store.running_runs(db) == []
