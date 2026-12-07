from datetime import UTC, datetime, timedelta

import pytest

from tq import actions, daemon, store, usage
from tq.platforms.fake import Fake
from tq.steps import implement, plan as plan_step
from tq.steps import common
from tq.steps.common import WAITING

PLAN = """---
prs:
  - {key: api, repo: api}
---
## Spec
Add ok.txt.
## PR api
Create ok.txt.
"""


def set_usage(monkeypatch, pct):
    monkeypatch.setattr(usage, "_cache", None)
    monkeypatch.setattr(usage, "_read", lambda: f"Current session: {pct}% used\nCurrent week (all models): 0% used")


def at(minutes):
    return (datetime.now(UTC) + timedelta(minutes=minutes)).isoformat(timespec="seconds")


def bg_calls(fake_claude):
    return [c for c in fake_claude.calls() if "--bg" in c["argv"]]


def approved_task(db, cfg, title):
    tid = store.add_task(db, title=title, source="user", state="planned", plan_md=PLAN)
    actions.act(db, cfg, tid, "approve")
    return tid


@pytest.fixture
def setup(env, cfg):
    cfg["instances"]["fake"] = {"type": "fake", "path": str(env / "fake")}
    cfg["repos"][0] |= {"instance": "fake", "project": "acme/api"}
    db = store.connect(env / "tq.db")
    tid = approved_task(db, cfg, "Add ok file")
    return db, cfg, tid, Fake("fake", cfg["instances"]["fake"])


def epoch(minutes):
    return int((datetime.now(UTC) + timedelta(minutes=minutes)).timestamp())


def iso(ts):
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


def limited(db, cfg, fake_claude, monkeypatch, exit=False, resets_at=None):
    """An implement run whose session stopped without `tq done`, its transcript ending in a rate-limit error."""
    fake_claude.behave("true" if not exit else "sleep 5")
    implement.tick(db, cfg)
    [run] = store.running_runs(db, "implement")
    if exit:
        fake_claude.exit(run["session_id"])
    else:
        fake_claude.wait_idle()
    fake_claude.rate_limit(run["session_id"], resets_at or epoch(60))
    for _ in range(common.MAX_MISSES if exit else 1):
        implement.tick(db, cfg)
    run = store.get_run(db, run["id"])
    assert run["result"] == "rate_limited"
    return run


def test_idle_session_with_rate_limit_error_is_rate_limited(setup, fake_claude, monkeypatch):
    db, cfg, tid, _ = setup
    resets = epoch(60)
    run = limited(db, cfg, fake_claude, monkeypatch, resets_at=resets)
    assert run["result"] == "rate_limited"
    assert store.get_meta(db, "rate_limited_until") == iso(resets)
    task = store.get_task(db, tid)
    assert (task["state"], task["attention"]) == ("implementing", None)

    approved_task(db, cfg, "Second task")
    set_usage(monkeypatch, 0)               # usage is fine again, but the pause holds
    started = len(bg_calls(fake_claude))
    implement.tick(db, cfg)
    assert len(bg_calls(fake_claude)) == started


def test_exited_session_with_rate_limit_error_is_rate_limited_not_failed(setup, fake_claude, monkeypatch):
    db, cfg, tid, _ = setup
    run = limited(db, cfg, fake_claude, monkeypatch, exit=True)
    assert run["result"] == "rate_limited"
    task = store.get_task(db, tid)
    assert (task["state"], task["attention"]) == ("implementing", None)


def test_idle_session_without_rate_limit_error_waits_for_user_even_at_full_usage(setup, fake_claude, monkeypatch):
    db, cfg, tid, _ = setup
    fake_claude.behave("true")
    implement.tick(db, cfg)
    fake_claude.wait_idle()
    set_usage(monkeypatch, 100)
    implement.tick(db, cfg)
    [run] = store.running_runs(db, "implement")
    assert store.get_task(db, tid)["attention"] == WAITING + run["session_id"]
    assert store.get_meta(db, "rate_limited_until") is None


def test_second_rate_limit_never_moves_the_pause_back(setup, fake_claude, monkeypatch):
    db, cfg, tid, _ = setup
    resets = epoch(120)
    run = limited(db, cfg, fake_claude, monkeypatch, exit=True, resets_at=resets)
    store.update_run(db, run["id"], result="running", ended_at=None)
    fake_claude.rate_limit(run["session_id"], epoch(30))
    for _ in range(common.MAX_MISSES):
        implement.tick(db, cfg)
    assert store.get_run(db, run["id"])["result"] == "rate_limited"
    assert store.get_meta(db, "rate_limited_until") == iso(resets)


def test_resume_after_the_pause(setup, fake_claude, monkeypatch):
    db, cfg, tid, _ = setup
    run = limited(db, cfg, fake_claude, monkeypatch)
    set_usage(monkeypatch, 10)
    fake_claude.behave("sleep 5")
    started = len(bg_calls(fake_claude))
    daemon.resume_rate_limited(db, cfg)               # pause still active
    assert len(bg_calls(fake_claude)) == started

    store.set_meta(db, "rate_limited_until", at(-1))
    daemon.resume_rate_limited(db, cfg)
    call = bg_calls(fake_claude)[-1]
    assert "--resume" in call["argv"] and "rate limit" in call["argv"][-1]
    after = store.get_run(db, run["id"])
    assert after["result"] == "running" and after["ended_at"] is None
    assert after["session_id"] not in (None, run["session_id"])
    assert after["started_at"] == run["started_at"]
    assert db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1      # no new run: no cap counts it


def test_resume_goes_before_new_claims(setup, fake_claude, monkeypatch):
    db, cfg, tid, _ = setup
    cfg["limits"]["implement"] = 1
    run = limited(db, cfg, fake_claude, monkeypatch)
    other = approved_task(db, cfg, "Second task")
    store.set_meta(db, "rate_limited_until", at(-1))
    set_usage(monkeypatch, 10)
    fake_claude.behave("sleep 5")
    steps = [s for s in daemon.steps(cfg) if s[0] in ("rate-limit", "implement")]
    daemon.run_due(db, cfg, steps, {}, 0)
    assert store.get_run(db, run["id"])["result"] == "running"
    assert store.get_task(db, other)["state"] == "approved"


def test_rate_limits_are_no_failures(setup, fake_claude, monkeypatch):
    db, cfg, tid, _ = setup
    cfg["limits"]["max_runs_per_task"] = 1
    run = limited(db, cfg, fake_claude, monkeypatch, exit=True)
    for _ in range(2):                                # more than MAX_FAILURES rate limits in a row
        store.set_meta(db, "rate_limited_until", at(-1))
        set_usage(monkeypatch, 10)
        fake_claude.behave("sleep 5")
        daemon.resume_rate_limited(db, cfg)
        resumed = store.get_run(db, run["id"])
        assert resumed["result"] == "running"         # the run cap of 1 does not stop the resume
        fake_claude.exit(resumed["session_id"])
        fake_claude.rate_limit(resumed["session_id"], epoch(60))
        for _ in range(common.MAX_MISSES):
            implement.tick(db, cfg)
        assert store.get_run(db, run["id"])["result"] == "rate_limited"
    task = store.get_task(db, tid)
    assert (task["state"], task["attention"]) == ("implementing", None)


def test_plan_cleanup_keeps_rate_limited_worktree(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="new")
    fake_claude.behave("sleep 5")
    plan_step.tick(db, cfg)
    [run] = store.running_runs(db, "plan")
    store.update_run(db, run["id"], result="rate_limited")
    plan_step.cleanup(db, cfg)
    assert plan_step.worktree_path(cfg, "api", tid).exists()
    assert not any(c["argv"][:1] == ["stop"] for c in fake_claude.calls())


def test_cancel_stops_rate_limited_run(setup, fake_claude, monkeypatch):
    db, cfg, tid, _ = setup
    run = limited(db, cfg, fake_claude, monkeypatch)
    actions.cancel(db, tid)
    assert store.get_run(db, run["id"])["result"] == "stopped"
    assert ["stop", run["session_id"]] in [c["argv"] for c in fake_claude.calls()]


def test_no_second_pr_run_while_one_is_rate_limited(setup):
    db, cfg, tid, _ = setup
    [pr] = store.list_table(db, "prs")
    db.execute("INSERT INTO runs (task_id, pr_id, role, started_at, result) VALUES (?, ?, 'fix_ci', ?, 'rate_limited')",
               (tid, pr["id"], store.now()))
    assert store.start_pr_run(db, tid, pr["id"], "fix_review") is None


def test_failed_resume_stays_rate_limited_and_backs_off(setup, fake_claude, monkeypatch):
    db, cfg, tid, _ = setup
    run = limited(db, cfg, fake_claude, monkeypatch)
    store.set_meta(db, "rate_limited_until", at(-1))
    set_usage(monkeypatch, 10)
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "boom")
    daemon.resume_rate_limited(db, cfg)
    assert store.get_run(db, run["id"])["result"] == "rate_limited"
    assert db.execute("SELECT count FROM failures WHERE kind='resume'").fetchone()[0] == 1
    started = len(bg_calls(fake_claude))
    daemon.resume_rate_limited(db, cfg)                       # in backoff: no new try
    assert len(bg_calls(fake_claude)) == started


def test_rate_limited_plan_run_resumes_in_its_session_folder(env, cfg, fake_claude, monkeypatch):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="new")
    fake_claude.behave("sleep 5")
    plan_step.tick(db, cfg)
    [run] = store.running_runs(db, "plan")
    store.update_run(db, run["id"], result="rate_limited")
    daemon.resume_rate_limited(db, cfg)
    call = bg_calls(fake_claude)[-1]
    assert "--resume" in call["argv"] and call["cwd"] == str(env / "wt" / f"plan-{tid}")
    assert store.get_run(db, run["id"])["result"] == "running"
