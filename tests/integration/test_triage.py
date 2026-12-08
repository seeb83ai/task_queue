"""A task whose automatic retries are used up goes to a read-only triage agent once; it says what the task needs."""
import pytest

from tq import actions, recovery, store
from tq.steps import triage


def exhausted(db, state="new", text="boom (tried 3x)"):
    tid = store.add_task(db, title="Stuck", source="user", state=state)
    store.update_task(db, tid, cause="start_failed", attempts=4, error="boom", attention=text)
    return tid


def run_triage(db, cfg, fake_claude, script):
    fake_claude.behave(script)
    triage.tick(db, cfg)
    fake_claude.wait_idle()
    triage.tick(db, cfg)


def bg_calls(fake_claude):
    return [c for c in fake_claude.calls() if "--bg" in c["argv"]]


def test_a_decision_verdict_tells_the_user_what_is_needed(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    tid = exhausted(db)
    run_triage(db, cfg, fake_claude, 'tq diagnose decision "The remote branch needs a human reset"')
    task = store.get_task(db, tid)
    assert task["attention"] == "needs you: The remote branch needs a human reset"
    [run] = [r for r in store.list_table(db, "runs") if r["role"] == "triage"]
    assert run["result"] == "stopped" and run["model"]
    prompt = bg_calls(fake_claude)[0]["argv"][-1]
    assert "boom" in prompt and "task #1" in prompt


def test_a_retry_verdict_retries_once_per_episode(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    tid = exhausted(db)
    run_triage(db, cfg, fake_claude, 'tq diagnose retry "A one-off glitch"')
    task = store.get_task(db, tid)
    assert (task["attention"], task["attempts"], task["cause"]) == (None, 0, None)
    assert task["retry_at"] <= store.now()
    store.update_task(db, tid, cause="start_failed", attempts=4, attention="boom (tried 3x)")   # fails again
    triage.tick(db, cfg)
    assert len(bg_calls(fake_claude)) == 1                      # no second triage: the user decides
    actions.retry(db, tid)                                      # tq retry starts a new episode
    store.update_task(db, tid, cause="start_failed", attempts=4, attention="boom (tried 3x)")
    triage.tick(db, cfg)
    assert len(bg_calls(fake_claude)) == 2


def test_an_environment_verdict_holds_starts(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    tid = exhausted(db)
    run_triage(db, cfg, fake_claude, 'tq diagnose env_sandbox "Bash cannot start: apply-seccomp"')
    assert recovery.current_hold(db)["cause"] == "env_sandbox"
    task = store.get_task(db, tid)
    assert (task["attention"], task["attempts"]) == (None, 0)


def test_no_verdict_fails_the_run_and_keeps_the_attention(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    tid = exhausted(db)
    run_triage(db, cfg, fake_claude, "true")                    # the agent goes idle without a verdict
    assert store.get_task(db, tid)["attention"] == "boom (tried 3x)"
    assert [r["result"] for r in store.list_table(db, "runs")] == ["failed"]


def test_decisions_that_are_not_transient_do_not_start_a_triage(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="in_review")
    store.update_task(db, tid, attention="PR x: push failed")
    triage.tick(db, cfg)
    assert bg_calls(fake_claude) == []


def test_diagnose_works_only_inside_a_triage_session(env, cfg, monkeypatch):
    from conftest import as_agent
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="new")
    run_id = store.claim(db, tid, from_state="new", to_state="planning", role="plan")
    as_agent(monkeypatch, db, run_id)
    with pytest.raises(actions.Invalid, match="triage session"):
        actions.diagnose(db, "retry", "x")


def test_the_triage_session_gets_no_file_writing_tools(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    exhausted(db)
    fake_claude.behave("sleep 5")
    triage.tick(db, cfg)
    argv = bg_calls(fake_claude)[0]["argv"]
    assert argv[argv.index("--tools") + 1] == "Bash,Read,Glob,Grep"


def test_a_failed_triage_start_leaves_a_note_and_the_attention(env, cfg, fake_claude, monkeypatch):
    db = store.connect(env / "tq.db")
    tid = exhausted(db)
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "boom again")
    triage.tick(db, cfg)
    assert store.get_task(db, tid)["attention"] == "boom (tried 3x)"
    assert "triage could not start" in db.execute("SELECT text FROM notes").fetchone()[0]
    monkeypatch.delenv("FAKE_CLAUDE_FAIL")
    triage.tick(db, cfg)
    assert len(bg_calls(fake_claude)) == 1                      # one triage per episode


def test_a_zombie_triage_run_leaves_the_task_alone(env, cfg):
    from tq import daemon
    db = store.connect(env / "tq.db")
    tid = exhausted(db)
    db.execute("INSERT INTO runs (task_id, role, started_at) VALUES (?, 'triage', ?)", (tid, store.now()))
    daemon.recover(db)
    task = store.get_task(db, tid)
    assert (task["attention"], task["attempts"], task["cause"]) == ("boom (tried 3x)", 4, "start_failed")


def test_diagnose_needs_text(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    tid = exhausted(db)
    run_triage(db, cfg, fake_claude, 'tq diagnose decision "  "; true')
    assert store.get_task(db, tid)["attention"] == "boom (tried 3x)"
