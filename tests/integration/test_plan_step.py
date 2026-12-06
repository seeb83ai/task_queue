import json

from tq import store
from tq.steps import plan as plan_step

from conftest import git as sh

PLAN = """---
prs:
  - {key: api, repo: api}
---
## Spec
Do it.
## PR api
Change README.
"""


def submit_script(env):
    (env / "plan.md").write_text(PLAN)
    return f'tq plan submit {env / "plan.md"}'


def test_plan_run_submits_plan(env, cfg, repo, fake_claude):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="Rate limiting", source="user", state="new")
    fake_claude.behave(submit_script(env))

    plan_step.tick(db, cfg)
    task = store.get_task(db, tid)
    [run] = store.list_table(db, "runs")
    assert task["state"] == "planning" and run["role"] == "plan" and run["session_id"]

    call = next(c for c in fake_claude.calls() if "--bg" in c["argv"])
    assert call["argv"][-2] == "tq#1 plan · Rate limiting"
    assert call["env"]["TQ_RUN_ID"] == str(run["id"])
    wt = env / "wt" / "api" / f"plan-{tid}"
    assert call["cwd"] == str(wt)
    assert sh("rev-parse", "HEAD", cwd=wt) == sh("rev-parse", "origin/main", cwd=repo)
    assert "Rate limiting" in call["argv"][-1]

    fake_claude.wait_idle()
    task = store.get_task(db, tid)
    assert task["state"] == "planned" and task["plan_md"] == PLAN
    assert store.list_table(db, "runs")[0]["result"] == "done"

    plan_step.tick(db, cfg)   # cleanup: session stopped, worktree removed
    assert any(c["argv"][:1] == ["stop"] for c in fake_claude.calls())
    assert not wt.exists()


def test_limit(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    for i in range(3):
        store.add_task(db, title=f"t{i}", source="user", state="new")
    fake_claude.behave("sleep 5")
    plan_step.tick(db, cfg)
    plan_step.tick(db, cfg)
    assert [t["state"] for t in store.list_tasks(db)] == ["planning", "planning", "new"]


def test_waiting_session_needs_user_then_recovers(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="new")
    fake_claude.behave("true")                       # turn ends without submit: a question to the user
    plan_step.tick(db, cfg)
    fake_claude.wait_idle()
    plan_step.tick(db, cfg)
    task = store.get_task(db, tid)
    assert task["state"] == "planning" and "claude attach" in task["attention"]

    sid = store.list_table(db, "runs")[0]["session_id"]   # user answers: session busy again
    data = fake_claude.sessions(); data[sid]["status"] = "busy"
    (env / "fake-claude" / "sessions.json").write_text(json.dumps(data))
    plan_step.tick(db, cfg)
    assert store.get_task(db, tid)["attention"] is None


def test_exited_without_submit_retries_once_then_needs_user(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="new")
    fake_claude.behave("true")
    for attempt in range(2):
        plan_step.tick(db, cfg)
        fake_claude.wait_idle()
        sid = store.list_table(db, "runs")[-1]["session_id"]
        data = fake_claude.sessions(); data[sid].pop("status")    # process gone
        (env / "fake-claude" / "sessions.json").write_text(json.dumps(data))
        plan_step.tick(db, cfg)
    task = store.get_task(db, tid)
    assert [r["result"] for r in store.list_table(db, "runs")] == ["failed", "failed"]
    assert task["state"] == "new" and "failed" in task["attention"]
    plan_step.tick(db, cfg)                           # attention set: not claimed again
    assert len(store.list_table(db, "runs")) == 2


def test_start_failure_needs_user(env, cfg, fake_claude, monkeypatch):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="new")
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "Workspace not trusted. Run `claude` in /x once")
    plan_step.tick(db, cfg)
    task = store.get_task(db, tid)
    assert task["state"] == "new" and "not trusted" in task["attention"]
