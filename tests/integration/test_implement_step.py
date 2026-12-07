import time
from pathlib import Path

import pytest
import yaml

from tq import actions, daemon, store
from tq.platforms import PlatformError
from tq.platforms.fake import Fake
from tq.steps import implement
from tq.steps.common import WAITING

from conftest import bwrap_works, git as sh

PLAN = """---
prs:
  - {key: api, repo: api}
---
## Spec
Add ok.txt.
## PR api
Create ok.txt.
"""
COMMIT_OK = 'cd api && echo ok > ok.txt && git add ok.txt && git commit -qm "add ok" && tq done'


@pytest.fixture
def setup(env, cfg):
    cfg["instances"]["fake"] = {"type": "fake", "path": str(env / "fake")}
    cfg["repos"][0] |= {"instance": "fake", "project": "acme/api", "checks": ["test -f ok.txt"]}
    cfg["workflow"] = {"check_retries": 2}
    cfg["models"]["implement"] = {"model": "sonnet", "effort": "medium"}
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="Add ok file", source="user", state="planned", plan_md=PLAN)
    actions.act(db, cfg, tid, "approve")
    return db, cfg, tid, Fake("fake", cfg["instances"]["fake"])


def test_claim_starts_agent_on_branch_worktree(env, setup, fake_claude):
    db, cfg, tid, fake = setup
    fake_claude.behave("sleep 5")
    implement.tick(db, cfg)
    task = store.get_task(db, tid)
    assert task["state"] == "implementing"
    assert fake.fetch(task["ext_ref"]).status == "in_progress"
    wt = env / "wt" / "tq" / "add-ok-file-add-ok-file" / "api"
    call = next(c for c in fake_claude.calls() if "--bg" in c["argv"])
    assert call["cwd"] == str(wt.parent)
    assert sh("rev-parse", "--abbrev-ref", "HEAD", cwd=wt) == "tq/add-ok-file-add-ok-file"
    assert "Create ok.txt." in call["argv"][-1]


def test_green_checks_push_and_open_draft_pr(env, setup, fake_claude, repo):
    db, cfg, tid, fake = setup
    fake_claude.behave(COMMIT_OK)
    implement.tick(db, cfg)
    fake_claude.wait_idle()
    implement.tick(db, cfg)

    task = store.get_task(db, tid)
    assert task["state"] == "in_review"
    [pr] = store.list_table(db, "prs")
    assert (pr["state"], pr["number"], pr["branch"]) == ("draft", 1, "tq/add-ok-file-add-ok-file")
    [opened] = fake.prs()
    assert opened["draft"] and opened["base"] == "main" and opened["project"] == "acme/api"
    assert opened["body"].startswith(f"Closes {task['ext_ref']}")
    assert sh("ls-remote", "origin", "tq/add-ok-file-add-ok-file", cwd=repo)       # pushed
    assert fake.fetch(task["ext_ref"]).status == "in_review"
    assert any(c["argv"][:1] == ["stop"] for c in fake_claude.calls())
    assert (env / "wt" / "tq" / "add-ok-file-add-ok-file" / "api").exists()          # kept for step 4


def _crash_then_finish(db, cfg, fake, fake_claude, close=False):
    fake_claude.behave(COMMIT_OK)
    implement.tick(db, cfg)
    fake.open_pr("acme/api", "tq/add-ok-file-add-ok-file", "main", "x", "", draft=True)   # crash: row keeps number NULL
    if close:
        fake.set_pr(1, state="closed")
    fake_claude.wait_idle()
    implement.tick(db, cfg)


def test_existing_open_pr_is_reused_after_a_crash(env, setup, fake_claude):
    db, cfg, tid, fake = setup
    _crash_then_finish(db, cfg, fake, fake_claude)
    [opened] = fake.prs()
    [pr] = store.list_table(db, "prs")
    assert (pr["number"], pr["url"], pr["state"]) == (1, opened["url"], "draft")
    assert store.get_task(db, tid)["state"] == "in_review"


def test_closed_pr_on_the_branch_is_not_reused(env, setup, fake_claude):
    db, cfg, tid, fake = setup
    _crash_then_finish(db, cfg, fake, fake_claude, close=True)
    [pr] = store.list_table(db, "prs")
    assert (len(fake.prs()), pr["number"]) == (2, 2)


def test_finished_session_leaves_the_agent_overview(env, setup, fake_claude):
    db, cfg, tid, fake = setup
    fake_claude.behave(COMMIT_OK)
    implement.tick(db, cfg)
    fake_claude.wait_idle()
    [sid] = fake_claude.sessions()
    implement.tick(db, cfg)
    assert sid not in fake_claude.sessions()


def test_remove_finished_can_be_switched_off(env, setup, fake_claude):
    db, cfg, tid, fake = setup
    cfg["agents"]["remove_finished"] = False
    fake_claude.behave(COMMIT_OK)
    implement.tick(db, cfg)
    fake_claude.wait_idle()
    [sid] = fake_claude.sessions()
    implement.tick(db, cfg)
    assert sid in fake_claude.sessions() and "status" not in fake_claude.sessions()[sid]   # stopped, still listed


def test_red_checks_resume_then_needs_user(env, setup, fake_claude):
    db, cfg, tid, fake = setup
    fake_claude.behave('cd api && git commit -q --allow-empty -m wip && tq done')        # never creates ok.txt
    implement.tick(db, cfg)
    for _ in range(3):
        fake_claude.wait_idle()
        implement.tick(db, cfg)
    resumes = [c for c in fake_claude.calls() if "--resume" in c["argv"]]
    assert len(resumes) == 2 and "test -f ok.txt" in resumes[0]["argv"][-1]
    task = store.get_task(db, tid)
    assert task["state"] == "approved" and "checks failed" in task["attention"]
    assert fake.prs() == []
    assert any(c["argv"][:1] == ["stop"] for c in fake_claude.calls())


def test_retry_after_exhausted_checks_starts_new_run(env, setup, fake_claude):
    db, cfg, tid, fake = setup
    fake_claude.behave('cd api && git commit -q --allow-empty -m wip && tq done')
    implement.tick(db, cfg)
    for _ in range(3):
        fake_claude.wait_idle()
        implement.tick(db, cfg)
    starts = lambda: [c for c in fake_claude.calls() if "--bg" in c["argv"] and "--resume" not in c["argv"]]
    assert len(starts()) == 1
    fake_claude.behave(COMMIT_OK)
    actions.act(db, cfg, tid, "retry")
    implement.tick(db, cfg)
    assert len(starts()) == 2
    runs = [r for r in store.list_table(db, "runs") if r["role"] == "implement" and r["result"] == "running"]
    assert len(runs) == 1
    assert store.get_task(db, tid)["state"] == "implementing"
    fake_claude.wait_idle()
    implement.tick(db, cfg)
    assert store.get_task(db, tid)["state"] == "in_review"


def test_red_checks_resume_stores_new_session_and_stops_old(env, setup, fake_claude):
    db, cfg, tid, fake = setup
    fake_claude.behave('case "$FAKE_PROMPT" in *"checks failed"*) sleep 5 ;; '
                       '*) cd api && git commit -q --allow-empty -m wip && tq done ;; esac')
    implement.tick(db, cfg)
    old = db.execute("SELECT session_id FROM runs WHERE task_id=?", (tid,)).fetchone()[0]
    fake_claude.wait_idle()
    implement.tick(db, cfg)                                       # red checks: resume
    new = next(k for k, s in fake_claude.sessions().items() if s.get("status") == "busy")
    run = db.execute("SELECT * FROM runs WHERE task_id=?", (tid,)).fetchone()
    assert new != old and run["session_id"] == new
    assert run["session_uuid"] == f"{new}-0000-4000-8000-000000000000"
    stored = f"{old}-0000-4000-8000-000000000000"
    assert any(c["argv"][c["argv"].index("--resume") + 1] == stored for c in fake_claude.calls() if "--resume" in c["argv"])
    assert "pid" not in fake_claude.sessions()[old]
    argvs = [c["argv"] for c in fake_claude.calls()]
    assert argvs.index(["stop", old]) < next(i for i, a in enumerate(argvs) if "--resume" in a)
    implement.tick(db, cfg)
    assert not (store.get_task(db, tid)["attention"] or "").startswith(WAITING)
    assert db.execute("SELECT result FROM runs WHERE id=?", (run["id"],)).fetchone()[0] == "running"


def test_hanging_check_times_out_and_tick_continues(env, setup, fake_claude):
    db, cfg, tid, fake = setup
    cfg["workflow"]["check_timeout"] = 1
    cfg["repos"][0]["checks"] = ["sleep 30; true"]   # `; true` keeps sh alive: only a group kill ends sleep
    fake_claude.behave(COMMIT_OK)
    implement.tick(db, cfg)
    fake_claude.wait_idle()
    t = time.monotonic()
    implement.tick(db, cfg)
    assert time.monotonic() - t < 10
    resume = next(c for c in fake_claude.calls() if "--resume" in c["argv"])
    assert "timed out" in resume["argv"][-1]
    run = db.execute("SELECT attempts FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    assert run["attempts"] == 1
    assert store.get_task(db, tid)["state"] == "implementing"


def test_checks_run_without_secrets_and_stdin(env, setup, fake_claude, monkeypatch):
    db, cfg, tid, fake = setup
    for k in ("GITHUB_TOKEN", "DB_PASSWORD", "GITLAB_PAT", "GCP_CREDENTIALS", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(k, "x")
    monkeypatch.setenv("TQ_TEST_PLAIN", "1")
    cfg["repos"][0]["checks"] = ["! env | grep -qE '_(TOKEN|PASSWORD|PAT|CREDENTIALS|KEY)=' && test \"$TQ_TEST_PLAIN\" = 1"]
    fake_claude.behave(COMMIT_OK)
    implement.tick(db, cfg)
    fake_claude.wait_idle()
    implement.tick(db, cfg)
    assert store.get_task(db, tid)["state"] == "in_review"


CANARY = "tq-leak-canary-5b1e9d"

LEAK_CHECK = ('! cat ~/.git-credentials ~/.config/gh/hosts.yml "$TQ_CFG_DIR/env" 2>/dev/null | grep -q ' + CANARY + ' '
              '&& ! cat /proc/[0-9]*/environ 2>/dev/null | grep -qa ' + CANARY + ' && test -f ok.txt && touch written')


@pytest.mark.parametrize("sandboxed", [True, False])
def test_checks_cannot_read_credentials(env, setup, fake_claude, monkeypatch, sandboxed):
    db, cfg, tid, fake = setup
    if sandboxed and not bwrap_works():
        pytest.skip("bwrap cannot start here")
    home = env / "home"
    (home / ".config/gh").mkdir(parents=True)
    for f in (home / ".git-credentials", home / ".config/gh/hosts.yml", env / "env"):
        f.write_text(CANARY)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TQ_CFG_DIR", str(env))
    monkeypatch.setenv("GITHUB_TOKEN", CANARY)
    cfg["workflow"]["check_sandbox"] = sandboxed
    cfg["repos"][0]["checks"] = [LEAK_CHECK]
    fake_claude.behave(COMMIT_OK)
    implement.tick(db, cfg)
    fake_claude.wait_idle()
    implement.tick(db, cfg)
    # without the sandbox the check must fail: that proves the check detects the leak
    assert (store.get_task(db, tid)["state"] == "in_review") == sandboxed
    if sandboxed:
        assert (home / ".git-credentials").read_text() == CANARY
        assert (next((env / "wt").rglob("written"), None)) is not None


@pytest.mark.parametrize("check_network", [True, False])
def test_checks_can_run_without_network(env, setup, fake_claude, check_network):
    db, cfg, tid, fake = setup
    if not check_network and not bwrap_works():
        pytest.skip("bwrap cannot start here")
    if check_network and len(Path("/proc/net/dev").read_text().splitlines()) <= 3:
        pytest.skip("host has only lo")
    cfg["repos"][0]["check_network"] = check_network
    cfg["repos"][0]["checks"] = ['test "$(tail -n +3 /proc/net/dev | wc -l)" -eq 1']
    fake_claude.behave(COMMIT_OK)
    implement.tick(db, cfg)
    fake_claude.wait_idle()
    implement.tick(db, cfg)
    assert (store.get_task(db, tid)["state"] == "in_review") == (not check_network)


def test_setsid_grandchild_does_not_hang_timeout(env, setup, fake_claude):
    db, cfg, tid, fake = setup
    if not bwrap_works():
        pytest.skip("bwrap cannot start here")
    cfg["workflow"]["check_timeout"] = 1
    cfg["repos"][0]["checks"] = ["setsid sleep 30 & sleep 30"]
    fake_claude.behave(COMMIT_OK)
    implement.tick(db, cfg)
    fake_claude.wait_idle()
    t = time.monotonic()
    implement.tick(db, cfg)
    assert time.monotonic() - t < 10


def test_no_commits_counts_as_failed_check(env, setup, fake_claude):
    db, cfg, tid, fake = setup
    fake_claude.behave("tq done")
    implement.tick(db, cfg)
    fake_claude.wait_idle()
    implement.tick(db, cfg)
    resume = next(c for c in fake_claude.calls() if "--resume" in c["argv"])
    assert "no commits" in resume["argv"][-1]


def test_blocked_and_prless_tasks_are_not_claimed(env, setup, fake_claude):
    db, cfg, tid, fake = setup
    blocker = store.add_task(db, title="blocker", source="user", state="new")
    db.execute("INSERT INTO deps (task_id, blocked_by_id) VALUES (?, ?)", (tid, blocker))
    store.add_task(db, title="container", source="user", state="approved")   # no PRs
    fake_claude.behave("sleep 5")
    implement.tick(db, cfg)
    assert store.running_runs(db) == []


def _second_repo(env, cfg):
    origin, clone = env / "web-origin.git", env / "web"
    sh("init", "-q", "--bare", "-b", "main", str(origin))
    sh("clone", "-q", str(origin), str(clone))
    for k, v in (("user.email", "t@t"), ("user.name", "t")):
        sh("config", k, v, cwd=clone)
    (clone / "README.md").write_text("hello\n")
    sh("add", ".", cwd=clone)
    sh("commit", "-qm", "init", cwd=clone)
    sh("push", "-q", "origin", "main", cwd=clone)
    cfg["repos"].append({"name": "web", "path": str(clone), "default_branch": "main", "instance": "fake",
                         "project": "acme/web", "checks": ["test -f ok.txt"]})
    (env / "config.yaml").write_text(yaml.safe_dump(cfg))


def test_second_pr_fails_once_first_pr_opened_once(env, setup, fake_claude, monkeypatch):
    db, cfg, tid, fake = setup
    _second_repo(env, cfg)
    two = PLAN.replace("{key: api, repo: api}", "{key: api, repo: api}\n  - {key: web, repo: web}") + "## PR web\nWeb.\n"
    db.execute("UPDATE tasks SET plan_md=? WHERE id=?", (two, tid))
    actions.add_prs(db, tid, [{"key": "web", "repo": "web"}])
    fake_claude.behave('for r in api web; do (cd $r && echo ok > ok.txt && git add ok.txt && git commit -qm ok); done; tq done')
    implement.tick(db, cfg)
    other = store.add_task(db, title="Other task", source="user", state="planned", plan_md=PLAN)
    actions.act(db, cfg, other, "approve")

    real, calls = Fake.open_pr, []

    def flaky(self, project, *a, **kw):
        if project == "acme/web" and not calls:
            calls.append(1)
            raise PlatformError("boom")
        return real(self, project, *a, **kw)
    monkeypatch.setattr(Fake, "open_pr", flaky)

    fake_claude.wait_idle()
    implement.tick(db, cfg)
    task = store.get_task(db, tid)
    assert task["state"] == "implementing" and task["attention"].startswith("push/PR failed:")
    assert [p["project"] for p in fake.prs()] == ["acme/api"]
    assert store.get_task(db, other)["state"] == "implementing"

    implement.tick(db, cfg)
    assert [p["project"] for p in fake.prs()] == ["acme/api"]            # no endless retry

    actions.act(db, cfg, tid, "retry")
    implement.tick(db, cfg)
    assert store.get_task(db, tid)["state"] == "in_review"
    branch = task["branch"] if "branch" in task.keys() else "tq/add-ok-file-add-ok-file"
    mine = [p["project"] for p in fake.prs() if p["branch"] == branch]
    assert sorted(mine) == ["acme/api", "acme/web"]


def test_unexpected_error_after_claim_fails_run_and_resets_task(setup, fake_claude):
    db, cfg, tid, _ = setup
    cfg["repos"] = []                               # the plan names a repo that is gone: KeyError
    implement.tick(db, cfg)
    t = store.get_task(db, tid)
    assert store.running_runs(db) == [] and t["state"] == "approved"
    assert t["cause"] == "start_failed" and "KeyError" in t["error"] and t["retry_at"]   # retried with backoff, then asks


def test_one_tick_does_not_overshoot_daily_cap(env, setup, fake_claude):
    db, cfg, tid, _ = setup
    tid2 = store.add_task(db, title="Second", source="user", state="planned", plan_md=store.get_task(db, tid)["plan_md"])
    actions.act(db, cfg, tid2, "approve")
    cfg["limits"]["max_runs_per_day"] = 1
    fake_claude.behave("sleep 5")
    implement.tick(db, cfg)
    assert len(store.list_table(db, "runs")) == 1


def test_task_cap_blocks_claim_until_retry(env, setup, fake_claude):
    db, cfg, tid, _ = setup
    cfg["limits"]["max_runs_per_task"] = 1
    db.execute("INSERT INTO runs (task_id, role, session_id, started_at, result) VALUES (?, 'plan', 's1', ?, 'done')", (tid, store.now()))
    fake_claude.behave("sleep 5")
    implement.tick(db, cfg)
    task = store.get_task(db, tid)
    assert task["state"] == "approved" and task["attention"].startswith("run cap 1 reached")
    actions.retry(db, tid)
    implement.tick(db, cfg)
    assert store.get_task(db, tid)["state"] == "implementing"


def test_failed_resume_backs_off_one_run_only(env, cfg, monkeypatch):
    from tq import agents
    db = store.connect(env / "tq.db")
    ids = []
    for n in (1, 2):
        tid = store.add_task(db, title=f"T{n}", source="user", state="implementing", plan_md=PLAN)
        db.execute("INSERT INTO prs (task_id, key, repo, branch, state) VALUES (?, 'api', 'api', ?, 'draft')", (tid, f"tq/t{tid}"))
        db.execute("INSERT INTO runs (task_id, role, result, attempts, session_id, session_uuid, started_at, ended_at) VALUES (?, 'implement', 'done', 0, ?, ?, '2024-01-01T00:00:00+00:00', '2024-01-01T00:00:00+00:00')", (tid, f"old{n}", f"old{n}-uuid"))
        ids.append(tid)
    monkeypatch.setattr(implement, "run_checks", lambda *a: "red")
    monkeypatch.setattr(implement, "worktrees", lambda *a: ["/tmp"])
    monkeypatch.setattr(agents, "list_sessions", lambda: {})
    calls = []

    def start(*a, **kw):
        calls.append(kw["resume"])
        if kw["resume"] == "old1-uuid":
            raise agents.AgentError("claude stop failed")
        return "new2", "new2-uuid"
    monkeypatch.setattr(agents, "start", start)
    implement.tick(db, cfg)
    run = lambda t: db.execute("SELECT result, attempts, session_id FROM runs WHERE task_id=?", (t,)).fetchone()
    assert tuple(run(ids[1])) == ("running", 1, "new2")
    assert tuple(run(ids[0])) == ("done", 0, "old1")
    err = store.get_task(db, ids[0])["error"]
    assert "finish" in err and "claude stop failed" in err
    implement.tick(db, cfg)
    assert calls.count("old1-uuid") == 1


def test_cancel_between_push_and_transition_closes_new_prs(env, setup, fake_claude, monkeypatch):
    db, cfg, tid, fake = setup
    db2 = store.connect(env / "tq.db")
    real = Fake.open_pr

    def open_then_cancel(self, *a, **kw):
        result = real(self, *a, **kw)
        actions.act(db2, cfg, tid, "cancel")
        return result
    monkeypatch.setattr(Fake, "open_pr", open_then_cancel)

    fake_claude.behave(COMMIT_OK)
    implement.tick(db, cfg)
    fake_claude.wait_idle()
    daemon.run_due(db, cfg, [("implement", implement.tick, 0)], {}, 0)

    task = store.get_task(db, tid)
    assert task["state"] == "cancelled"
    assert fake.prs()[0]["state"] == "closed"
    assert store.list_table(db, "prs")[0]["state"] == "closed"
    assert fake.fetch(task["ext_ref"]).status != "in_review"
    assert any("stop" in c["argv"] for c in fake_claude.calls())
    assert store.list_table(db, "runs")[0]["result"] == "stopped"


def test_pr_opened_ready_when_draft_until_green_off(env, setup, fake_claude, repo):
    db, cfg, tid, fake = setup
    cfg.setdefault("workflow", {})["pr_draft_until_ci_green"] = False
    fake_claude.behave(COMMIT_OK)
    implement.tick(db, cfg)
    fake_claude.wait_idle()
    implement.tick(db, cfg)

    assert store.get_task(db, tid)["state"] == "in_review"
    [pr] = store.list_table(db, "prs")
    assert pr["state"] == "ready"
    [opened] = fake.prs()
    assert not opened["draft"]
