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


def test_crash_between_claim_and_start_is_reset(env, cfg):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="new")
    store.claim(db, tid, from_state="new", to_state="planning", role="plan")   # no session_id yet
    daemon.recover(db)
    t = store.get_task(db, tid)
    assert t["state"] == "new" and not t["attention"] and "never got a session" in t["error"]
    assert store.list_table(db, "runs")[0]["result"] == "failed"
    assert "never got a session" in store.get_task(db, tid)["error"]


def test_sweep_fails_only_stale_zombies(env, cfg):
    db = store.connect(env / "tq.db")
    old = store.add_task(db, title="old", source="user", state="new")
    new = store.add_task(db, title="new", source="user", state="new")
    r_old = store.claim(db, old, from_state="new", to_state="planning", role="plan")
    store.claim(db, new, from_state="new", to_state="planning", role="plan")
    ago = (datetime.now(UTC) - timedelta(minutes=11)).isoformat(timespec="seconds")
    store.update_run(db, r_old, started_at=ago)
    daemon.recover(db, daemon.STALE_START)
    assert store.get_task(db, old)["state"] == "new" and store.get_task(db, old)["retry_at"]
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
