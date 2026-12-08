"""A transient failure retries on its own with backoff; only the 4th identical failure asks the user."""
from datetime import UTC, datetime, timedelta

from tq import actions, store
from tq.steps import plan

PAST = (datetime.now(UTC) - timedelta(minutes=1)).isoformat(timespec="seconds")


def bg_calls(fake_claude):
    return [c for c in fake_claude.calls() if "--bg" in c["argv"]]


def elapse(db, tid):
    store.update_task(db, tid, retry_at=PAST)     # the backoff has passed


def test_failed_start_retries_with_backoff_then_asks(env, cfg, fake_claude, monkeypatch):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="new")
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "boom")

    plan.tick(db, cfg)
    task = store.get_task(db, tid)
    assert (task["state"], task["attention"], task["cause"], task["attempts"]) == ("new", None, "start_failed", 1)
    assert task["retry_at"] > store.now()

    plan.tick(db, cfg)                             # still in backoff: no new start
    assert len(bg_calls(fake_claude)) == 1

    for attempt in (2, 3):
        elapse(db, tid)
        plan.tick(db, cfg)
        task = store.get_task(db, tid)
        assert task["attempts"] == attempt and task["attention"] is None
    elapse(db, tid)
    plan.tick(db, cfg)
    task = store.get_task(db, tid)
    assert "tried 3x" in task["attention"] and "boom" in task["attention"]
    assert len(bg_calls(fake_claude)) == 4


def test_a_started_retry_goes_on_after_the_backoff(env, cfg, fake_claude, monkeypatch):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="new")
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "boom")
    plan.tick(db, cfg)
    monkeypatch.delenv("FAKE_CLAUDE_FAIL")
    fake_claude.behave("sleep 5")
    elapse(db, tid)
    plan.tick(db, cfg)
    assert store.get_task(db, tid)["state"] == "planning"


def test_tq_retry_clears_the_recovery_state(env, cfg, fake_claude, monkeypatch):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="new")
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "boom")
    plan.tick(db, cfg)
    actions.retry(db, tid)
    task = store.get_task(db, tid)
    assert (task["cause"], task["attempts"], task["retry_at"]) == (None, 0, None)


def test_an_agent_that_exits_without_done_retries_the_same_way(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="new")
    fake_claude.behave("sleep 5")
    plan.tick(db, cfg)
    [sid] = fake_claude.sessions()
    fake_claude.exit(sid)
    for _ in range(6):                             # MAX_MISSES ticks before the exit counts
        plan.tick(db, cfg)
    task = store.get_task(db, tid)
    assert (task["state"], task["attention"], task["cause"], task["attempts"]) == ("new", None, "agent_exited", 1)
    assert task["retry_at"] > store.now()


def test_zombie_run_retries_the_same_way(env, cfg):
    from tq import daemon
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="new")
    store.claim(db, tid, from_state="new", to_state="planning", role="plan")
    daemon.recover(db)
    task = store.get_task(db, tid)
    assert (task["state"], task["attention"], task["cause"]) == ("new", None, "no_session")


def test_progress_resets_the_count(env, cfg):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="planning")
    store.update_task(db, tid, cause="start_failed", attempts=2, retry_at=PAST)
    store.transition(db, tid, "planned")
    task = store.get_task(db, tid)
    assert (task["cause"], task["attempts"], task["retry_at"]) == (None, 0, None)


def test_a_waiting_message_does_not_block_the_retry(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="new")
    fake_claude.behave("sleep 5")
    plan.tick(db, cfg)
    [sid] = fake_claude.sessions()
    store.update_task(db, tid, attention="waiting for you: claude attach " + sid)
    fake_claude.exit(sid)
    for _ in range(6):
        plan.tick(db, cfg)
    task = store.get_task(db, tid)
    assert task["attention"] is None and task["retry_at"] and task["attempts"] == 1


def test_progress_clears_the_error_recovery_wrote(env, cfg):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="planning")
    store.update_task(db, tid, cause="start_failed", attempts=1, error="boom")
    store.transition(db, tid, "planned")
    assert store.get_task(db, tid)["error"] is None
    other = store.add_task(db, title="o", source="user", state="planning", )
    store.update_task(db, other, error="keep me")          # an error recovery did not write stays
    store.transition(db, other, "planned")
    assert store.get_task(db, other)["error"] == "keep me"
