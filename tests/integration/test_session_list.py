"""`claude agents` gives no answer (service restart): runs must survive, no second agent."""
from tq import actions, store
from tq.steps import common
from tq.steps import implement as implement_step
from tq.steps import plan as plan_step

PLAN = "---\nprs:\n  - {key: api, repo: api}\n---\n## Spec\nS\n## PR api\nP\n"


def started(db, cfg, fake_claude):
    tid = store.add_task(db, title="Rate limiting", source="user", state="new")
    fake_claude.behave("sleep 30")
    plan_step.tick(db, cfg)
    [run] = store.list_table(db, "runs")
    return tid, run


def bg_calls(fake_claude):
    return [c for c in fake_claude.calls() if "--bg" in c["argv"]]


def check_alive(db, tid, fake_claude):
    [run] = store.list_table(db, "runs")
    assert run["result"] == "running" and store.get_task(db, tid)["state"] == "planning"
    assert len(bg_calls(fake_claude)) == 1


def test_empty_list_once(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    tid, _ = started(db, cfg, fake_claude)
    fake_claude.list_empty()
    plan_step.tick(db, cfg)
    plan_step.tick(db, cfg)
    check_alive(db, tid, fake_claude)


def test_failing_list_once(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    tid, _ = started(db, cfg, fake_claude)
    fake_claude.list_fail()
    plan_step.tick(db, cfg)
    plan_step.tick(db, cfg)
    check_alive(db, tid, fake_claude)


def test_missing_id_fails_after_five_misses(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    tid, run = started(db, cfg, fake_claude)
    fake_claude.forget(run["session_id"])
    for _ in range(4):
        plan_step.tick(db, cfg)
    check_alive(db, tid, fake_claude)
    store.set_meta(db, "paused", "1")   # no restart in the same tick
    plan_step.tick(db, cfg)
    assert store.list_table(db, "runs")[0]["result"] == "failed"
    assert store.get_task(db, tid)["state"] == "new"


def test_miss_counter_resets_when_session_is_back(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    tid, run = started(db, cfg, fake_claude)
    sessions = fake_claude.sessions()
    fake_claude.forget(run["session_id"])
    for _ in range(4):
        plan_step.tick(db, cfg)
    assert store.list_table(db, "runs")[0]["misses"] == 4
    fake_claude.add(run["session_id"], **sessions[run["session_id"]])
    plan_step.tick(db, cfg)
    assert store.list_table(db, "runs")[0]["misses"] == 0
    check_alive(db, tid, fake_claude)


def test_implement_survives_empty_list(env, cfg, fake_claude):
    cfg["instances"]["fake"] = {"type": "fake", "path": str(env / "fake")}
    cfg["repos"][0] |= {"instance": "fake", "project": "acme/api"}
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="planned", plan_md=PLAN)
    actions.act(db, cfg, tid, "approve")
    fake_claude.behave("sleep 30")
    implement_step.tick(db, cfg)
    fake_claude.list_empty()
    implement_step.tick(db, cfg)
    assert store.list_table(db, "runs")[0]["result"] == "running"
    assert store.get_task(db, tid)["state"] == "implementing"
    assert len(bg_calls(fake_claude)) == 1


def test_exited_session_restarted_keeps_run(env, cfg, fake_claude, monkeypatch):
    from conftest import as_agent
    db = store.connect(env / "tq.db")
    tid, run = started(db, cfg, fake_claude)
    sid = run["session_id"]
    saved = fake_claude.sessions()[sid]
    fake_claude.exit(sid)
    for _ in range(common.MAX_MISSES - 1):
        plan_step.tick(db, cfg)
    check_alive(db, tid, fake_claude)
    fake_claude.add(sid, **saved)   # Claude Code restarted the session with the same short id
    plan_step.tick(db, cfg)
    assert store.list_table(db, "runs")[0]["misses"] == 0
    check_alive(db, tid, fake_claude)
    as_agent(monkeypatch, db, run["id"], sid)
    actions.done(db)
    assert store.list_table(db, "runs")[0]["result"] == "done"


def test_exited_session_fails_after_five_misses_and_is_stopped(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    tid, run = started(db, cfg, fake_claude)
    fake_claude.exit(run["session_id"])
    for _ in range(common.MAX_MISSES - 1):
        plan_step.tick(db, cfg)
    check_alive(db, tid, fake_claude)
    store.set_meta(db, "paused", "1")   # no restart in the same tick
    plan_step.tick(db, cfg)
    assert store.list_table(db, "runs")[0]["result"] == "failed"
    assert store.get_task(db, tid)["state"] == "new"
    assert ["stop", run["session_id"]] in [c["argv"] for c in fake_claude.calls()]
