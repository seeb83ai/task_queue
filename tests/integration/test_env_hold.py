"""An environment failure (login, sandbox, token, network) holds all new agent starts and clears by itself."""
import socket

from tq import daemon, health, recovery, store
from tq.steps import common, plan


def bg_calls(fake_claude):
    return [c for c in fake_claude.calls() if "--bg" in c["argv"]]


def test_a_login_failure_holds_starts_without_counting_a_try(env, cfg, fake_claude, monkeypatch):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="new")
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "Not logged in · Please run /login")
    plan.tick(db, cfg)
    task = store.get_task(db, tid)
    assert (task["state"], task["attempts"], task["retry_at"], task["attention"]) == ("new", 0, None, None)
    hold = recovery.current_hold(db)
    assert hold["cause"] == "env_auth" and "Not logged in" in hold["reason"]
    assert common.start_blocker(db, cfg).startswith("environment: ")
    plan.tick(db, cfg)
    assert len(bg_calls(fake_claude)) == 1                      # held: no second start


def test_the_hold_clears_when_the_check_passes_and_work_goes_on(env, cfg, fake_claude, monkeypatch):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="new")
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "Not logged in · Please run /login")
    plan.tick(db, cfg)
    monkeypatch.delenv("FAKE_CLAUDE_FAIL")
    monkeypatch.setenv("FAKE_CLAUDE_PRINT", "Not logged in · Please run /login")   # the probe still fails
    health.tick(db, cfg)
    assert recovery.current_hold(db)
    monkeypatch.setenv("FAKE_CLAUDE_PRINT", "tq-probe")
    health.tick(db, cfg)
    assert recovery.current_hold(db) is None
    fake_claude.behave("sleep 5")
    plan.tick(db, cfg)
    assert store.get_task(db, tid)["state"] == "planning"


def test_a_sandbox_failure_in_an_idle_session_holds_and_resumes_the_run(env, cfg, fake_claude, monkeypatch):
    db = store.connect(env / "tq.db")
    store.add_task(db, title="t", source="user", state="new")
    fake_claude.behave("true")                                  # the agent goes idle without tq done
    plan.tick(db, cfg)
    fake_claude.wait_idle()
    monkeypatch.setenv("FAKE_CLAUDE_PRINT", "apply-seccomp: write /proc/self/setgroups (nested userns)")
    plan.tick(db, cfg)                                          # session waiting -> probe fails
    hold = recovery.current_hold(db)
    assert hold["cause"] == "env_sandbox" and hold["runs"] == [1]
    monkeypatch.setenv("FAKE_CLAUDE_PRINT", "tq-probe")
    daemon.check_health(db, cfg)
    assert recovery.current_hold(db) is None
    resumes = [c for c in bg_calls(fake_claude) if "--resume" in c["argv"]]
    assert len(resumes) == 1 and "environment works again" in resumes[0]["argv"][-1]


def test_a_waiting_session_with_a_working_environment_sets_no_hold(env, cfg, fake_claude):
    db = store.connect(env / "tq.db")
    store.add_task(db, title="t", source="user", state="new")
    fake_claude.behave("true")
    plan.tick(db, cfg)
    fake_claude.wait_idle()
    plan.tick(db, cfg)
    assert recovery.current_hold(db) is None
    assert store.get_task(db, 1)["attention"].startswith("waiting for you")


def test_a_network_error_in_a_guarded_item_holds(env, cfg):
    db = store.connect(env / "tq.db")

    def down():
        raise OSError("ConnectError: [Errno -2] Name or service not known")
    common.guarded(db, cfg, "poll", "1", None, down)
    assert recovery.current_hold(db)["cause"] == "env_network"


def test_token_check_names_the_missing_variable(env, cfg, monkeypatch):
    db = store.connect(env / "tq.db")
    cfg["repos"][0]["instance"] = "github"
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert "GITHUB_TOKEN" in health.check(db, cfg, "env_token")
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    assert health.check(db, cfg, "env_token") is None


def test_network_check_reports_an_unreachable_host(env, cfg, monkeypatch):
    db = store.connect(env / "tq.db")
    cfg["repos"][0]["instance"] = "github"
    cfg["instances"]["github"]["url"] = "https://api.github.example"

    def refuse(addr, timeout):
        raise OSError("unreachable")
    monkeypatch.setattr(socket, "create_connection", refuse)
    assert "api.github.example" in health.check(db, cfg, "env_network")
    monkeypatch.setattr(socket, "create_connection", lambda addr, timeout: type("S", (), {"close": lambda s: None})())
    assert health.check(db, cfg, "env_network") is None


def test_a_second_cause_keeps_the_hold_until_both_checks_pass(env, cfg, fake_claude, monkeypatch):
    db = store.connect(env / "tq.db")
    cfg["repos"][0]["instance"] = "github"
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    recovery.hold(db, "env_token", "GITHUB_TOKEN is not set")
    recovery.hold(db, "env_auth", "Not logged in")
    monkeypatch.setenv("FAKE_CLAUDE_PRINT", "Not logged in")
    monkeypatch.setenv("GITHUB_TOKEN", "x")                  # the token is back, the login is not
    health.tick(db, cfg)
    assert recovery.current_hold(db)
    monkeypatch.setenv("FAKE_CLAUDE_PRINT", "tq-probe")
    health.tick(db, cfg)
    assert recovery.current_hold(db) is None


def test_the_network_check_uses_the_port_of_the_url(env, cfg, monkeypatch):
    db = store.connect(env / "tq.db")
    cfg["repos"][0]["instance"] = "github"
    cfg["instances"]["github"]["url"] = "http://git.example:8080"
    seen = []
    monkeypatch.setattr(socket, "create_connection", lambda addr, timeout: seen.append(addr) or type("S", (), {"close": lambda s: None})())
    assert health.check(db, cfg, "env_network") is None and seen == [("git.example", 8080)]
