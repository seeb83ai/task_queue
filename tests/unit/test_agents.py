import json
from datetime import UTC, datetime, timedelta

import pytest

from tq import agents

ISO = {"agents": {"sandbox": True}}   # operator-isolated: start() needs some sandbox
CFG = {
    "agents": {"permission_mode": "acceptEdits", "allowed_tools": ["Bash(tq *)", "Bash(git add*)"],
               "disallowed_tools": ["Bash(git push*)"]},
    "instances": {"gl": {"token_env": "GL_CORP"}, "jira": {"token_env": "J1", "user_env": "J_USER"}},
}


def test_command_puts_prompt_last_after_a_single_value_flag(tmp_path):
    argv = agents.command(CFG, name="tq#1 plan · x", prompt="do it", model="opus", effort="high",
                          add_dirs=[tmp_path / "a", tmp_path / "b"])
    assert argv[:2] == ["claude", "--bg"]
    assert argv[argv.index("--model") + 1] == "opus"
    assert argv[argv.index("--effort") + 1] == "high"
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    assert argv[argv.index("--allowed-tools") + 1] == "Bash(tq *),Bash(git add*)"
    assert argv[argv.index("--disallowed-tools") + 1] == "Bash(git push*)"
    assert argv.count("--add-dir") == 2
    assert "--restricted" in argv and "--strict-mcp-config" in argv
    assert argv[argv.index("--tools") + 1] == agents.TOOLS
    assert argv[-3:] == ["-n", "tq#1 plan · x", "do it"]


def test_resume_command_passes_the_given_uuid_without_a_list_call(monkeypatch):
    monkeypatch.setattr(agents.subprocess, "run", lambda *a, **k: pytest.fail("no subprocess call expected"))
    argv = agents.command(CFG, name="n", prompt="checks failed", model="m", effort="e", resume="ab12-full-uuid")
    assert argv[argv.index("--resume") + 1] == "ab12-full-uuid"


def test_env_strips_secrets_and_sets_tq_vars(monkeypatch):
    for k in ("GL_CORP", "J1", "J_USER", "GITHUB_TOKEN", "AWS_SECRET", "OPENAI_KEY", "DB_PASSWORD", "GITLAB_PAT", "GCP_CREDENTIALS", "HOME_DIR"):
        monkeypatch.setenv(k, "x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "keep")
    env = agents.environment(CFG, db="/d.db", config="/c.yaml")
    for k in ("GL_CORP", "J1", "J_USER", "GITHUB_TOKEN", "AWS_SECRET", "OPENAI_KEY", "DB_PASSWORD", "GITLAB_PAT", "GCP_CREDENTIALS"):
        assert k not in env
    assert env["HOME_DIR"] == "x" and env["ANTHROPIC_API_KEY"] == "keep"
    assert (env["TQ_DB"], env["TQ_CONFIG"]) == ("/d.db", "/c.yaml") and "TQ_RUN_ID" not in env


def test_parse_start_output():
    out = "Starting background service…\nbackgrounded · 270c0c03 · tq-probe\n  claude agents  list"
    assert agents.parse_id(out) == "270c0c03"
    with pytest.raises(agents.AgentError, match="not trusted"):
        agents.parse_id("Workspace not trusted. Run `claude` in /x once")


@pytest.mark.parametrize("entry,expected", [
    ({"id": "a", "pid": 1, "status": "busy"}, "running"),
    ({"id": "a", "pid": 1, "status": "idle", "state": "done"}, "waiting"),
    ({"id": "a", "pid": 1, "status": "waiting"}, "waiting"),
    ({"id": "a", "pid": 1, "status": "something-new"}, "running"),
    ({"id": "a", "state": "done"}, "exited"),
    ({"id": "a", "pid": 1, "state": "working"}, "running"),   # alive without status (e.g. in a picker)
])
def test_status_mapping(entry, expected):
    assert agents.map_status(entry) == expected


def test_list_sessions_skips_interactive(monkeypatch):
    out = '[{"kind": "interactive", "sessionId": "x", "status": "busy"}, {"id": "ab12", "pid": 1, "status": "idle"}]'
    monkeypatch.setattr(agents.subprocess, "run", lambda *a, **k: type("P", (), {"stdout": out, "stderr": "", "returncode": 0}))
    assert agents.list_sessions() == {"ab12": "waiting"}


def test_start_puts_a_large_prompt_into_a_file(tmp_path, monkeypatch):
    seen = []
    def fake_run(argv, **k):
        seen.append(argv)
        return type("P", (), {"stdout": "backgrounded · ab12 · n" if argv[1] == "--bg" else "[]", "stderr": "", "returncode": 0})
    monkeypatch.setattr(agents.subprocess, "run", fake_run)
    big = "x" * 200_000
    agents.start(ISO, cwd=tmp_path, run_id=7, db="d", config="c", name="n", model="m", effort="e", prompt=big)
    assert all(len(a.encode()) <= agents.MAX_ARG for a in seen[0])
    assert (tmp_path / ".tq-prompt-7.md").read_text() == big
    assert str(tmp_path / ".tq-prompt-7.md") in seen[0][-1]
    agents.start(ISO, cwd=tmp_path, run_id=8, db="d", config="c", name="n", model="m", effort="e", prompt="small one")
    assert seen[2][-1] == "small one" and not (tmp_path / ".tq-prompt-8.md").exists()


def _fake_list(monkeypatch, *, rc, out="", err=""):
    monkeypatch.setattr(agents.subprocess, "run", lambda *a, **k: type("P", (), {"stdout": out, "stderr": err, "returncode": rc}))


def test_full_id_reports_a_failed_list_not_a_missing_session(monkeypatch):
    _fake_list(monkeypatch, rc=1, err="service down")
    with pytest.raises(agents.AgentError) as e:
        agents.full_id("ab12")
    assert "exit 1" in str(e.value) and "service down" in str(e.value) and "no session" not in str(e.value)


def test_list_sessions_raises_on_a_failed_list(monkeypatch):
    _fake_list(monkeypatch, rc=1, err="service down")
    with pytest.raises(agents.AgentError, match="service down"):
        agents.list_sessions()


def test_full_id_of_an_unlisted_session_says_no_session(monkeypatch):
    _fake_list(monkeypatch, rc=0, out='[{"id": "cd34", "sessionId": "x"}]')
    with pytest.raises(agents.AgentError, match="no session ab12 to resume"):
        agents.full_id("ab12")


def _resume_run(monkeypatch, stop_rc, list_rc=0):
    seen = []
    def fake_run(argv, **k):
        seen.append(argv)
        P = lambda out="", err="", rc=0: type("P", (), {"stdout": out, "stderr": err, "returncode": rc})
        if argv[:2] == ["claude", "stop"]:
            return P(err="boom" if stop_rc else "", rc=stop_rc)
        if argv[:2] == ["claude", "agents"]:
            return P(out='[{"id":"cd34","sessionId":"cd34-full-uuid"}]', rc=list_rc)
        return P(out="backgrounded · cd34 · n")
    monkeypatch.setattr(agents.subprocess, "run", fake_run)
    return seen


def test_resume_with_a_failed_stop_raises_and_starts_nothing(tmp_path, monkeypatch):
    seen = _resume_run(monkeypatch, 1)
    with pytest.raises(agents.AgentError) as e:
        agents.start(ISO, cwd=tmp_path, run_id=1, db="d", config="c", name="n", model="m", effort="e", prompt="p", resume="ab12-full-uuid")
    assert "exit 1" in str(e.value) and "boom" in str(e.value)
    assert not any("--bg" in a for a in seen)


def test_resume_with_a_good_stop_starts_the_session(tmp_path, monkeypatch):
    seen = _resume_run(monkeypatch, 0)
    got = agents.start(ISO, cwd=tmp_path, run_id=1, db="d", config="c", name="n", model="m", effort="e", prompt="p", resume="ab12-full-uuid")
    assert got == ("cd34", "cd34-full-uuid")
    assert ["claude", "stop", "ab12-full"[:8]] in seen
    bg = next(a for a in seen if "--bg" in a)
    assert bg[bg.index("--resume") + 1] == "ab12-full-uuid"
    assert sum(a[:2] == ["claude", "agents"] for a in seen) == 1   # the one read of the new UUID


def test_resume_of_a_removed_session_ignores_the_stop_that_finds_no_session(tmp_path, monkeypatch):
    def fake_run(argv, **k):
        P = lambda out="", err="", rc=0: type("P", (), {"stdout": out, "stderr": err, "returncode": rc})
        if argv[:2] == ["claude", "stop"]:
            return P(err="No session matching 'ab12full'. Run 'claude agents' to list running sessions.", rc=1)
        return P(out="backgrounded · ab12 · n" if "--bg" in argv else "[]")
    monkeypatch.setattr(agents.subprocess, "run", fake_run)
    assert agents.start(ISO, cwd=tmp_path, run_id=1, db="d", config="c", name="n", model="m", effort="e", prompt="p",
                        resume="ab12full-uuid")[0] == "ab12"


def test_start_without_a_uuid_when_the_list_fails_after_a_good_start(tmp_path, monkeypatch):
    _resume_run(monkeypatch, 0, list_rc=1)
    assert agents.start(ISO, cwd=tmp_path, run_id=1, db="d", config="c", name="n", model="m", effort="e", prompt="p") == ("cd34", None)


def test_resume_id_prefers_the_stored_uuid_then_looks_it_up(monkeypatch):
    _fake_list(monkeypatch, rc=0, out='[{"id": "ab12", "sessionId": "ab12-full-uuid"}]')
    assert agents.resume_id({"session_uuid": "u", "session_id": "ab12"}) == "u"
    assert agents.resume_id({"session_uuid": None, "session_id": "ab12"}) == "ab12-full-uuid"


def test_resumable_needs_a_transcript(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    assert not agents.resumable("u1")
    (tmp_path / "projects" / "x").mkdir(parents=True)
    (tmp_path / "projects" / "x" / "u1.jsonl").touch()
    assert agents.resumable("u1") and not agents.resumable("u2")


def _argv(cfg, **kw):
    return agents.command(cfg, name="N", prompt="P", model="m", effort="e", **kw)


def test_no_settings_flag_without_claude_settings():
    assert "--settings" not in _argv(CFG)
    assert "--settings" not in _argv(CFG, settings={})


def test_settings_json_goes_before_name_and_prompt_stays_last():
    import json
    cfg = {"agents": {"claude_settings": {"env": {"X": "1"}}}}
    argv = _argv(cfg, settings=agents.settings(cfg, "db"))
    assert json.loads(argv[argv.index("--settings") + 1])["env"]["X"] == "1"
    assert argv[-3:] == ["-n", "N", "P"] and argv.index("--settings") < argv.index("-n")


def test_settings_blank_token_env_vars():
    cfg = {"instances": {"gh": {"type": "github", "token_env": "GH_X"},
                         "j": {"type": "jira", "token_env": "J_T", "user_env": "J_U"}},
           "agents": {"claude_settings": {"env": {"GH_X": "mine", "OTHER": "1"}}}}
    before = __import__("copy").deepcopy(cfg)
    env = agents.settings(cfg, "db")["env"]
    assert cfg == before
    assert env["OTHER"] == "1"
    for k in ("GH_X", "J_T", "J_U", "GITHUB_TOKEN", "GH_TOKEN", "GITLAB_TOKEN", "JIRA_TOKEN"):
        assert env[k] == ""


def test_settings_never_blank_claude_or_anthropic_names():
    cfg = {"instances": {"a": {"token_env": "CLAUDE_X"}, "b": {"token_env": "ANTHROPIC_Y"}}}
    assert "CLAUDE_X" not in agents.settings(cfg, "db")["env"]
    assert "ANTHROPIC_Y" not in agents.settings(cfg, "db")["env"]


def _sandbox_cfg(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".git" / "hooks").mkdir(parents=True)
    (repo / ".git" / "config").write_text("")
    monkeypatch.setenv("TQ_CONFIG", str(tmp_path / "cfg" / "config.yaml"))
    return {"agents": {"claude_settings": {"sandbox": {
        "enabled": True, "failIfUnavailable": False, "allowUnsandboxedCommands": True,
        "filesystem": {"allowWrite": ["/mine"], "denyRead": ["/secret"]}}}},
        "repos": [{"name": "a", "path": str(repo)}, {"name": "b", "path": str(tmp_path / "missing")}]}, repo


def test_sandbox_settings_force_and_add_paths(tmp_path, monkeypatch):
    from pathlib import Path
    cfg, repo = _sandbox_cfg(tmp_path, monkeypatch)
    before = __import__("copy").deepcopy(cfg)
    db = tmp_path / "data" / "tq.db"
    s = agents.settings(cfg, db)
    assert cfg == before
    sb = s["sandbox"]
    assert sb["failIfUnavailable"] is True and sb["allowUnsandboxedCommands"] is False
    assert sb["filesystem"]["allowWrite"] == ["/mine", str(db.parent), str(repo / ".git")]
    assert sb["filesystem"]["denyWrite"] == [str(repo / ".git/hooks"), str(repo / ".git/config")]
    deny = sb["filesystem"]["denyRead"]
    home = Path("~").expanduser()
    assert deny[0] == "/secret"
    assert {str(home / ".ssh"), str(home / ".config/gh"), str(home / ".claude/.credentials.json"),
            str(tmp_path / "cfg" / "env")} <= set(deny)
    assert str(tmp_path / "cfg") not in deny
    assert {str(home / ".git-credentials"), str(home / ".claude.json")} <= set(deny)
    assert str(home / ".claude") not in deny


def test_start_without_any_sandbox_raises_before_running(tmp_path, monkeypatch):
    monkeypatch.setattr(agents.subprocess, "run", lambda *a, **k: pytest.fail("subprocess.run called"))
    with pytest.raises(agents.AgentError, match="agents need a sandbox"):
        agents.start({"agents": {"claude_settings": {"sandbox": {"enabled": False}}}}, cwd=tmp_path, run_id=1,
                     db=tmp_path / "tq.db", config="c", name="n", model="m", effort="e", prompt="p")
    assert agents.isolation_error({"agents": {"sandbox": True}}) is None


def test_start_without_socat_raises_before_running(tmp_path, monkeypatch):
    cfg, _ = _sandbox_cfg(tmp_path, monkeypatch)
    monkeypatch.setattr(agents.sys, "platform", "linux")
    monkeypatch.setattr(agents.shutil, "which", lambda n: None if n == "socat" else "/bin/" + n)
    def boom(*a, **k):
        raise AssertionError("subprocess.run called")
    monkeypatch.setattr(agents.subprocess, "run", boom)
    with pytest.raises(agents.AgentError, match="socat"):
        agents.start(cfg, cwd=tmp_path, run_id=1, db=tmp_path / "tq.db", config="c", name="n", model="m",
                     effort="e", prompt="p", resume="abc")


@pytest.mark.parametrize("code, out", [(1, "[]"), (0, "[]"), (0, "not json")])
def test_list_sessions_no_answer_raises(monkeypatch, code, out):
    monkeypatch.setattr(agents.subprocess, "run",
                        lambda *a, **k: type("P", (), {"stdout": out, "stderr": "boom", "returncode": code}))
    with pytest.raises(agents.AgentError):
        agents.list_sessions()


def _transcript(tmp_path, lines):
    d = tmp_path / "projects" / "x"
    d.mkdir(parents=True)
    (d / "sid1.jsonl").write_text("\n".join(lines) + "\n")


def _asst(n, side=False):
    u = {"input_tokens": n, "cache_read_input_tokens": 10, "cache_creation_input_tokens": 1}
    return json.dumps({"type": "assistant", "isSidechain": side, "message": {"usage": u}})


def test_context_tokens_sums_the_last_main_chain_assistant_line(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _transcript(tmp_path, [_asst(1), _asst(2), _asst(999, side=True), "{broken", json.dumps({"type": "user"})])
    assert agents.context_tokens("sid1") == 13


def test_context_tokens_unknown_without_transcript_or_usage(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    assert agents.context_tokens("sid1") is None
    _transcript(tmp_path, [json.dumps({"type": "assistant", "message": {}})])
    assert agents.context_tokens("sid1") is None


def transcript(tmp_path, monkeypatch, *lines):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    d = tmp_path / "projects" / "-x"
    d.mkdir(parents=True)
    (d / "abcd1234-0000-4000-8000-000000000000.jsonl").write_text("\n".join(lines) + "\n")


def limit_line(**info):
    return json.dumps({"type": "assistant", "error": "rate_limit", "apiError": "usage_limit_reached",
                       "apiErrorParams": {"rate_limit_info": info}})


NORMAL = json.dumps({"type": "assistant", "message": {"content": []}})


def test_rate_limit_reset_is_resets_at(tmp_path, monkeypatch):
    transcript(tmp_path, monkeypatch, NORMAL, limit_line(resetsAt=1794723000), "not json {")
    assert agents.rate_limit_reset("abcd1234") == "2026-11-15T06:10:00+00:00"


def test_rate_limit_reset_without_resets_at_is_in_15_minutes(tmp_path, monkeypatch):
    transcript(tmp_path, monkeypatch, limit_line(status="rejected"))
    got = datetime.fromisoformat(agents.rate_limit_reset("abcd1234"))
    assert abs(got - datetime.now(UTC) - timedelta(minutes=15)) < timedelta(seconds=10)


def test_rate_limit_reset_none_when_work_went_on_or_no_transcript(tmp_path, monkeypatch):
    transcript(tmp_path, monkeypatch, limit_line(resetsAt=1794723000), NORMAL)
    assert agents.rate_limit_reset("abcd1234") is None
    assert agents.rate_limit_reset("ffffffff") is None


def test_sandbox_settings_hide_existing_sockets_only(tmp_path, monkeypatch):
    sock = tmp_path / "agent.sock"
    sock.touch()
    monkeypatch.setenv("SSH_AUTH_SOCK", str(sock))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "missing"))
    cfg = {"agents": {"claude_settings": {"sandbox": {"enabled": True, "network": {"allowAllUnixSockets": True}}}}}
    st = agents.settings(cfg, tmp_path / "tq.db")
    deny = st["sandbox"]["filesystem"]["denyRead"]
    assert str(sock) in deny
    assert not any(d.startswith(str(tmp_path / "missing")) for d in deny)
    assert st["sandbox"]["network"]["allowAllUnixSockets"] is True


def test_socket_hiding_needs_the_flag_and_skips_dangling_links(tmp_path, monkeypatch):
    (tmp_path / "gone").symlink_to(tmp_path / "missing-target")
    monkeypatch.setenv("SSH_AUTH_SOCK", str(tmp_path / "gone"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "none"))
    on = {"agents": {"claude_settings": {"sandbox": {"enabled": True, "network": {"allowAllUnixSockets": True}}}}}
    assert not any(str(tmp_path) in d for d in agents.settings(on, tmp_path / "tq.db")["sandbox"]["filesystem"]["denyRead"])
    monkeypatch.setenv("SSH_AUTH_SOCK", str(tmp_path / "real"))
    (tmp_path / "real").touch()
    off = {"agents": {"claude_settings": {"sandbox": {"enabled": True}}}}
    assert str(tmp_path / "real") not in agents.settings(off, tmp_path / "tq.db")["sandbox"]["filesystem"]["denyRead"]
