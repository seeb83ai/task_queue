from datetime import UTC, datetime, timedelta

from tq import actions, store
from tq.steps import implement, plan
from tq import daemon

PLAN = "---\nprs:\n  - {key: api, repo: api}\n---\n## Spec\nS\n## PR api\nP\n"


def test_restart_during_implement_completes(env, cfg, fake_claude):
    cfg["instances"]["fake"] = {"type": "fake", "path": str(env / "fake")}
    cfg["repos"][0] |= {"instance": "fake", "project": "acme/api"}
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="Survive", source="user", state="planned", plan_md=PLAN)
    actions.act(db, cfg, tid, "approve")
    fake_claude.behave('sleep 0.5; cd api && echo x > x.txt && git add x.txt && git commit -qm x && tq done')
    implement.tick(db, cfg)
    db.close()                                       # daemon dies; the claude session keeps running

    db = store.connect(env / "tq.db")                # restart
    daemon.recover(db)
    fake_claude.wait_idle()
    implement.tick(db, cfg)
    assert store.get_task(db, tid)["state"] == "in_review"


def test_crash_between_claim_and_start_is_reset(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="new")
    store.claim(db, tid, from_state="new", to_state="planning", role="plan")   # no session_id yet
    daemon.recover(db)
    assert store.get_task(db, tid)["state"] == "new"
    assert store.list_table(db, "runs")[0]["result"] == "failed"
    assert "never got a session" in store.get_task(db, tid)["attention"]


def test_crash_after_spawn_adopts_session(env, cfg, fake_claude):
    fake_claude.behave("sleep 5")
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="new")
    plan.tick(db, cfg)
    db.execute("UPDATE runs SET session_id=NULL")   # the lost write
    db.close()                                      # daemon dies
    db = store.connect(env / "tq.db")
    daemon.recover(db)
    [run] = store.list_table(db, "runs")
    assert run["result"] == "running" and run["session_id"] == next(iter(fake_claude.sessions()))
    assert store.get_task(db, tid)["state"] == "planning"
    plan.tick(db, cfg)
    assert sum("--bg" in c["argv"] for c in fake_claude.calls()) == 1


def test_exited_matching_session_is_not_adopted(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="new")
    store.claim(db, tid, from_state="new", to_state="planning", role="plan")
    fake_claude.add("abcd1234", name="tq#1 run1 plan · t")
    fake_claude.exit("abcd1234")
    daemon.recover(db)
    assert store.get_task(db, tid)["state"] == "new"
    assert store.list_table(db, "runs")[0]["result"] == "failed"


def test_done_run_without_session_adopts_live_session(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="new")
    store.claim(db, tid, from_state="new", to_state="planning", role="plan")
    store.update_run(db, 1, result="done")
    fake_claude.add("abcd1234", name="tq#1 run1 plan · t")
    fake_claude.add("beef0000", name="tq#1 run12 plan · t")
    daemon.recover(db)
    [run] = store.list_table(db, "runs")
    assert run["result"] == "done" and run["session_id"] == "abcd1234"


def test_sweep_fails_only_stale_zombies(env, cfg):
    db = store.connect(env / "tq.db")
    old = store.add_task(db, title="old", source="user", state="new")
    new = store.add_task(db, title="new", source="user", state="new")
    r_old = store.claim(db, old, from_state="new", to_state="planning", role="plan")
    store.claim(db, new, from_state="new", to_state="planning", role="plan")
    ago = (datetime.now(UTC) - timedelta(minutes=11)).isoformat(timespec="seconds")
    store.update_run(db, r_old, started_at=ago)
    daemon.recover(db, daemon.STALE_START)
    assert store.get_task(db, old)["state"] == "new" and store.get_task(db, old)["attention"]
    assert [r["task_id"] for r in store.running_runs(db)] == [new]


def test_pause(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    a = store.add_task(db, title="a", source="user", state="new")
    b = store.add_task(db, title="b", source="user", state="new")
    fake_claude.behave("sleep 5")
    actions.pause(db)
    plan.tick(db, cfg)
    assert store.running_runs(db) == []
    actions.resume(db)
    actions.act(db, cfg, a, "pause")
    plan.tick(db, cfg)
    assert [r["task_id"] for r in store.running_runs(db)] == [b]
    actions.act(db, cfg, a, "resume")
    assert store.get_task(db, a)["paused"] == 0
