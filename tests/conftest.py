import pytest


@pytest.fixture(autouse=True)
def no_real_usage(monkeypatch):
    """Never ask the real `claude` for the user's subscription usage."""
    from tq import usage
    monkeypatch.setattr(usage, "_cache", None)
    monkeypatch.setattr(usage, "_read", lambda: "Current session: 0% used\nCurrent week (all models): 0% used")


@pytest.fixture(autouse=True)
def no_agent_context(tmp_path, monkeypatch):
    """pytest may run inside a tq agent session (CLAUDE_CODE_SESSION_ID): never let that make tests agent-side."""
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("TQ_RUN_ID", raising=False)
    monkeypatch.chdir(tmp_path)


def as_agent(monkeypatch, db, run_id, sid="aaaaaaaa"):
    """Make the test an agent shell of run `run_id`: the run gets short session id `sid`."""
    db.execute("UPDATE runs SET session_id=? WHERE id=?", (sid, run_id))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", f"{sid}-0000-4000-8000-000000000000")


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolated config + DB for one test."""
    monkeypatch.setenv("TQ_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.setenv("TQ_DB", str(tmp_path / "tq.db"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    from tq import store
    opened, real = [], store.connect

    def connect(*a, **kw):
        opened.append(real(*a, **kw))
        return opened[-1]
    monkeypatch.setattr(store, "connect", connect)
    yield tmp_path
    for db in opened:       # three fds per connection (db, wal, shm): the suite would hit a 1024 fd limit
        try:
            db.close()
        except Exception:   # noqa: BLE001 – a test may have closed it
            pass


import json
import os
import subprocess
import sys
import time
from pathlib import Path

import yaml

BIN = Path(__file__).parent / "bin"


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    """A clone of a bare origin with one commit on main."""
    origin, clone = tmp_path / "origin.git", tmp_path / "api"
    git("init", "-q", "--bare", "-b", "main", str(origin))
    git("clone", "-q", str(origin), str(clone))
    for k, v in (("user.email", "t@t"), ("user.name", "t")):
        git("config", k, v, cwd=clone)
    (clone / "README.md").write_text("hello\n")
    git("add", ".", cwd=clone)
    git("commit", "-qm", "init", cwd=clone)
    git("push", "-q", "origin", "main", cwd=clone)
    return clone


@pytest.fixture
def fake_claude(env, monkeypatch):
    """Put the fake claude and the venv's tq first on PATH; returns a helper object."""
    home = env / "fake-claude"
    monkeypatch.setenv("FAKE_CLAUDE_HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(env / "claude-config"))
    monkeypatch.setenv("PATH", f"{BIN}:{Path(sys.executable).parent}:" + __import__("os").environ["PATH"])

    class Fake:
        def behave(self, script):
            monkeypatch.setenv("FAKE_CLAUDE_BEHAVIOR", script)

        def calls(self):
            p = home / "calls.jsonl"
            return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []

        def sessions(self):
            p = home / "sessions.json"
            for _ in range(50):             # the fake claude rewrites the file: an empty read is a race
                try:
                    return json.loads(p.read_text()) if p.exists() else {}
                except json.JSONDecodeError:
                    time.sleep(0.02)
            return json.loads(p.read_text())

        def transcript(self, sid):
            """The conversation file of the session with this short id."""
            d = env / "claude-config" / "projects" / "fake"
            d.mkdir(parents=True, exist_ok=True)
            (d / f"{sid}-0000-4000-8000-000000000000.jsonl").touch()

        def add(self, sid, **fields):
            """A session tq did not start in this test (default: alive and idle); it has a conversation."""
            self.transcript(sid)
            home.mkdir(parents=True, exist_ok=True)
            data = self.sessions() | {sid: {"kind": "background", "pid": 1, "status": "idle"} | fields}
            (home / "sessions.json").write_text(json.dumps(data))

        def rate_limit(self, sid, resets_at=None):
            """The session transcript ends in Claude Code's rate-limit error line."""
            d = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "-tmp-x"
            d.mkdir(parents=True, exist_ok=True)
            info = {"status": "rejected", "rateLimitType": "five_hour"} | ({"resetsAt": resets_at} if resets_at else {})
            err = {"type": "assistant", "error": "rate_limit", "apiError": "usage_limit_reached", "isApiErrorMessage": True,
                   "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "You've hit your 5-hour limit"}]},
                   "apiErrorParams": {"rate_limit_info": info}, "quotaLimits": info}
            ok = {"type": "assistant", "message": {"model": "x", "content": [{"type": "text", "text": "working"}]}}
            (d / f"{sid}-0000-4000-8000-000000000000.jsonl").write_text(json.dumps(ok) + "\n" + json.dumps(err) + "\n")

        def list_empty(self, times=1):
            """`claude agents` prints [] the next `times` calls."""
            home.mkdir(parents=True, exist_ok=True)
            (home / "agents-empty").write_text(str(times))

        def list_fail(self, times=1):
            """`claude agents` exits 1 the next `times` calls."""
            home.mkdir(parents=True, exist_ok=True)
            (home / "agents-fail").write_text(str(times))

        def forget(self, sid):
            """The session vanishes from the list; a dummy keeps the list non-empty."""
            data = self.sessions()
            data.pop(sid)
            (home / "sessions.json").write_text(json.dumps(data | {"dummy": {"kind": "background", "pid": 1, "status": "idle"}}))

        def exit(self, sid):
            """The session's process is gone."""
            data = self.sessions()
            data[sid].pop("status", None), data[sid].pop("pid", None)
            (home / "sessions.json").write_text(json.dumps(data))

        def wait_idle(self, timeout=10):
            end = time.time() + timeout
            while time.time() < end:
                if all(s.get("status") != "busy" for s in self.sessions().values()):
                    return
                time.sleep(0.05)
            raise TimeoutError(self.sessions())

    return Fake()


@pytest.fixture
def cfg(env, repo):
    """Minimal config with one repo; also written to TQ_CONFIG for agent-side `tq` calls."""
    c = {
        "service": {"worktrees": str(env / "wt")},
        "limits": {"plan": 2, "implement": 5, "review": 3},
        "models": {"plan": {"model": "opus", "effort": "high"}},
        "agents": {"sandbox": True, "permission_mode": "acceptEdits", "allowed_tools": ["Bash(tq *)"],
                   "disallowed_tools": ["Bash(git push*)"]},
        "instances": {"github": {"type": "github", "token_env": "GITHUB_TOKEN"}},
        "repos": [{"name": "api", "path": str(repo), "default_branch": "main"}],
    }
    (env / "config.yaml").write_text(yaml.safe_dump(c))
    return c


def bwrap_works():
    """False where bwrap cannot start (e.g. inside another sandbox: no nested namespaces)."""
    if not hasattr(bwrap_works, "ok"):
        from tq.steps.implement import BWRAP
        try:
            bwrap_works.ok = subprocess.run(BWRAP + ["true"], capture_output=True).returncode == 0
        except OSError:
            bwrap_works.ok = False
    return bwrap_works.ok


@pytest.fixture(autouse=True)
def no_nested_bwrap(request, monkeypatch):
    """Without a working bwrap the checks of integration tests run unsandboxed; tests of the sandbox itself skip."""
    if "integration" in request.node.path.parts and not bwrap_works():
        from tq.steps import implement
        monkeypatch.setattr(implement, "sandbox", lambda cfg, binds, net=True: ["env"])
        monkeypatch.setattr(implement, "probe_sandbox", lambda cfg: None)


@pytest.fixture(autouse=True)
def dashboard_login(request, monkeypatch):
    """e2e only: every dashboard a test starts gets the login cookie in the browser (what `tq dashboard` does by hand)."""
    if "page" not in request.fixturenames:
        return
    from tq import store, web
    context, start = request.getfixturevalue("context"), web.start

    def start_logged_in(db_path, *a, **kw):
        srv = start(db_path, *a, **kw)
        context.add_cookies([{"name": f"tq_{srv.server_port}", "value": web.token(store.connect(db_path)),
                              "url": f"http://127.0.0.1:{srv.server_port}"}])
        return srv
    monkeypatch.setattr(web, "start", start_logged_in)
