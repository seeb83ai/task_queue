"""One failing item (PR, run, reply, ticket, merged PR, task) must not stop the other items of the same tick."""
import pytest

from tq import actions, agents, git, store
from tq.platforms.fake import Fake
from tq.platforms.files import Files
from tq.steps import implement, merge, plan, sync, watch

from conftest import git as sh

PLAN = "---\nprs: []\n---\n## Spec\nS\n## PR api\nP\n"


def fail_on(monkeypatch, owner, name, bad):
    """Patch owner.name to raise when `bad(*args)` is true; returns the list of call args."""
    orig, calls = getattr(owner, name), []

    def f(*a, **kw):
        calls.append(a)
        if bad(*a):
            raise RuntimeError(f"{name} 403 forbidden")
        return orig(*a, **kw)
    monkeypatch.setattr(owner, name, f)
    return calls


def rewind(db):
    db.execute("UPDATE failures SET next_at='2000-01-01T00:00:00+00:00'")


@pytest.fixture
def prs(env, cfg, repo):
    """Factory: a task in review with one open draft PR on the fake platform."""
    cfg["instances"]["fake"] = {"type": "fake", "path": str(env / "fake"), "required_approvals": 1}
    cfg["repos"][0] |= {"instance": "fake", "project": "acme/api"}
    db = store.connect(env / "tq.db")
    fake = Fake("fake", cfg["instances"]["fake"])

    def make(title):
        tid = store.add_task(db, title=title, source="user", state="in_review", plan_md=PLAN)
        branch = f"tq/t{tid}"
        wt = git.worktree(repo, env / "wt" / branch / "api", ref="origin/main", branch=branch)
        sh("commit", "--allow-empty", "-qm", title, cwd=wt)
        git.push(repo, wt, branch)
        number, url = fake.open_pr("acme/api", branch, "main", title, "", draft=True)
        fake.set_pr(number, ci="green")
        pid = db.execute("INSERT INTO prs (task_id, key, repo, branch, number, url, state) VALUES (?, 'api', 'api', ?, ?, ?, 'draft')",
                         (tid, branch, number, url)).lastrowid
        return tid, pid, wt

    return db, cfg, fake, make


def pr_state(db, pid):
    return db.execute("SELECT state FROM prs WHERE id=?", (pid,)).fetchone()[0]


def test_failing_poll_does_not_stop_other_prs(prs, monkeypatch):
    db, cfg, fake, make = prs
    (t1, _, _), (_, p2, _) = make("One"), make("Two")
    fail_on(monkeypatch, Fake, "status", lambda self, project, number, since: number == 1)
    watch.tick(db, cfg)
    assert pr_state(db, p2) == "ready"
    task = store.get_task(db, t1)
    assert "poll" in task["error"] and "403" in task["error"] and task["attention"] is None


def test_failing_item_backs_off(prs, monkeypatch):
    db, cfg, fake, make = prs
    make("One")
    calls = fail_on(monkeypatch, Fake, "status", lambda *a: True)
    watch.tick(db, cfg)
    watch.tick(db, cfg)
    assert len(calls) == 1


def test_cap_needs_user_until_retry(prs, monkeypatch):
    db, cfg, fake, make = prs
    cfg["workflow"] = {"item_retries": 2}
    tid, pid, _ = make("One")
    broken = [True]
    calls = fail_on(monkeypatch, Fake, "status", lambda *a: broken[0])
    watch.tick(db, cfg)
    assert store.get_task(db, tid)["attention"] is None
    rewind(db)
    watch.tick(db, cfg)
    assert "failed 2x" in store.get_task(db, tid)["attention"]
    rewind(db)
    watch.tick(db, cfg)
    assert len(calls) == 2                       # capped: no API call
    actions.retry(db, tid)
    assert db.execute("SELECT COUNT(*) FROM failures").fetchone()[0] == 0
    broken[0] = False
    watch.tick(db, cfg)
    assert len(calls) == 3 and pr_state(db, pid) == "ready"


def test_success_clears_failure_and_error(prs, monkeypatch):
    db, cfg, fake, make = prs
    tid, pid, _ = make("One")
    broken = [True]
    fail_on(monkeypatch, Fake, "status", lambda *a: broken[0])
    watch.tick(db, cfg)
    assert store.get_task(db, tid)["error"]
    broken[0] = False
    rewind(db)
    watch.tick(db, cfg)
    assert db.execute("SELECT COUNT(*) FROM failures").fetchone()[0] == 0
    assert store.get_task(db, tid)["error"] is None and pr_state(db, pid) == "ready"


def test_failing_reply_does_not_stop_other_replies_or_fixes(prs, fake_claude, monkeypatch):
    db, cfg, fake, make = prs
    tid, pid, _ = make("One")
    for cid in ("r:1", "r:2"):
        db.execute("INSERT INTO replies (pr_id, comment_id, text) VALUES (?, ?, 'thanks')", (pid, cid))
    db.execute("INSERT INTO runs (task_id, pr_id, role, session_id, started_at, result) VALUES (?, ?, 'fix_ci', 'abc', 'x', 'done')",
               (tid, pid))
    fail_on(monkeypatch, Fake, "reply", lambda self, project, number, cid, text: cid == "r:1")
    watch.runs_tick(db, cfg)
    assert fake.prs()[0]["replies"] == [{"to": "r:2", "text": "thanks"}]
    assert store.list_table(db, "runs")[0]["result"] == "stopped"      # the fix run was still finished
    assert "reply" in store.get_task(db, tid)["error"]


def test_failing_session_status_does_not_stop_other_runs(prs, fake_claude, monkeypatch):
    db, cfg, fake, make = prs
    (t1, p1, _), (t2, p2, _) = make("One"), make("Two")
    runs = [store.start_pr_run(db, t, p, "fix_ci") for t, p in ((t1, p1), (t2, p2))]
    for run in runs:
        store.update_run(db, run, session_id=f"s{run}")
    fake_claude.add("other")                                     # a non-empty list; s2 is not in it
    store.update_run(db, runs[1], misses=4)                      # the 5th miss fails the run
    fail_on(monkeypatch, agents, "status", lambda sid, sessions: sid == f"s{runs[0]}")
    watch.runs_tick(db, cfg)
    result = {r["id"]: r["result"] for r in store.list_table(db, "runs")}
    assert result == {runs[0]: "running", runs[1]: "failed"}     # s2 is unknown to claude
    assert "session" in store.get_task(db, t1)["error"]


def test_failing_finish_does_not_stop_other_runs(prs, fake_claude, monkeypatch):
    db, cfg, fake, make = prs
    (t1, p1, _), (t2, p2, _) = make("One"), make("Two")
    for tid, pid in ((t1, p1), (t2, p2)):
        db.execute("INSERT INTO runs (task_id, pr_id, role, session_id, started_at, result) VALUES (?, ?, 'fix_ci', ?, 'x', 'done')",
                   (tid, pid, f"s{tid}"))
    fail_on(monkeypatch, git, "push", lambda repo, wt, branch, **kw: branch == f"tq/t{t1}")
    watch.runs_tick(db, cfg)
    results = {r["pr_id"]: r["result"] for r in store.list_table(db, "runs")}
    assert results == {p1: "done", p2: "stopped"}
    assert "finish" in store.get_task(db, t1)["error"]


def test_failing_ticket_does_not_stop_sync(env, cfg, monkeypatch):
    cfg["instances"]["files"] = {"type": "files", "path": str(env / "tickets"), "import": True, "user": "me"}
    db = store.connect(env / "tq.db")
    tracker = Files("files", cfg["instances"]["files"])
    ref = tracker.create("Existing", "b")
    t = tracker.fetch(ref)
    tid = store.add_task(db, title=t.title, body=t.body, source="user", state="new", instance="files",
                         ext_ref=ref, content_hash=t.content_hash)
    path = env / "tickets" / "existing.md"
    path.write_text(path.read_text().replace("status: new", "status: new\npriority: P0"))
    bad, good = tracker.create("Bad", "b"), tracker.create("Good", "b")
    fail_on(monkeypatch, actions, "import_ticket", lambda db, cfg, name, ref, **kw: ref == bad)
    sync.tick(db, cfg)
    refs = {t["ext_ref"] for t in store.list_tasks(db)}
    assert good in refs and bad not in refs
    assert store.get_task(db, tid)["priority"] == "P0"


@pytest.fixture
def merges(env, cfg, repo):
    cfg["instances"]["fake"] = {"type": "fake", "path": str(env / "fake"), "automerge": True,
                                "merge_via": "service", "merge_method": "squash"}
    cfg["repos"][0] |= {"instance": "fake", "project": "acme/api"}
    db = store.connect(env / "tq.db")
    fake = Fake("fake", cfg["instances"]["fake"])

    def make(title, state="mergeable", task_state="mergeable"):
        tid = store.add_task(db, title=title, source="user", state=task_state)
        branch = f"tq/m{tid}"
        wt = git.worktree(repo, env / "wt" / branch / "api", ref="origin/main", branch=branch)
        sh("commit", "--allow-empty", "-qm", title, cwd=wt)
        sha = git.push(repo, wt, branch)
        number, url = fake.open_pr("acme/api", branch, "main", title, "", draft=False)
        fake.set_pr(number, ci="green", approvals=1, sha=sha)
        db.execute("""INSERT INTO prs (task_id, key, repo, branch, number, url, state, head_sha)
                      VALUES (?, 'api', 'api', ?, ?, ?, ?, ?)""", (tid, branch, number, url, state, sha))
        return tid, wt

    return db, cfg, make


def test_failing_cleanup_does_not_stop_complete(merges, monkeypatch):
    db, cfg, make = merges
    (t1, wt1), (t2, wt2) = make("One"), make("Two")
    fail_on(monkeypatch, git, "remove", lambda repo, wt: wt == wt1)
    merge.tick(db, cfg)
    merge.tick(db, cfg)                       # one merge per repo per tick
    assert [store.get_task(db, t)["state"] for t in (t1, t2)] == ["done", "done"]
    assert wt1.exists() and not wt2.exists()
    assert "cleanup" in store.get_task(db, t1)["error"]


def test_failing_dependent_rebase_does_not_stop_others(merges, repo, monkeypatch):
    db, cfg, make = merges
    blocker, _ = make("Blocker")
    d1, wt1 = make("Dep one", state="ready", task_state="in_review")
    d2, _ = make("Dep two", state="ready", task_state="in_review")
    for d in (d1, d2):
        db.execute("INSERT INTO deps (task_id, blocked_by_id) VALUES (?, ?)", (d, blocker))
    sh("fetch", "-q", cwd=repo)                  # the fake merge does not move main: fast-forward it like a merge
    sh("push", "-q", "origin", f"origin/tq/m{blocker}:refs/heads/main", cwd=repo)
    fail_on(monkeypatch, git, "rebase", lambda repo, wt, onto: wt == wt1)
    merge.tick(db, cfg)
    sh("fetch", "-q", cwd=repo)
    assert "Blocker" in sh("log", "--format=%s", f"origin/tq/m{d2}", cwd=repo).splitlines()
    assert store.get_task(db, blocker)["state"] == "done"
    assert "rebase" in store.get_task(db, d1)["error"]


def test_removed_repo_does_not_stop_other_merges(merges):
    db, cfg, make = merges
    (t1, _), (t2, _) = make("One"), make("Two")
    db.execute("UPDATE prs SET repo='gone' WHERE task_id=?", (t1,))
    merge.tick(db, cfg)
    assert "gone" in store.get_task(db, t1)["attention"]
    assert store.get_task(db, t2)["state"] == "done"


def implementing(env, cfg, n=2):
    cfg["instances"]["fake"] = {"type": "fake", "path": str(env / "fake")}
    cfg["repos"][0] |= {"instance": "fake", "project": "acme/api", "checks": ["test -f ok.txt"]}
    cfg["models"]["implement"] = {"model": "sonnet", "effort": "medium"}
    db = store.connect(env / "tq.db")
    tids = []
    for i in range(n):
        tid = store.add_task(db, title=f"Task {i}", source="user", state="planned",
                             plan_md="---\nprs:\n  - {key: api, repo: api}\n---\n## Spec\nS\n## PR api\nP\n")
        actions.act(db, cfg, tid, "approve")
        tids.append(tid)
    return db, tids


def test_implement_failing_session_status_does_not_stop_other_runs(env, cfg, fake_claude, monkeypatch):
    db, (t1, t2) = implementing(env, cfg)
    runs = []
    for t in (t1, t2):
        store.transition(db, t, "implementing")
        runs.append(db.execute("INSERT INTO runs (task_id, role, session_id, started_at, result) VALUES (?, 'implement', ?, 'x', 'running')",
                               (t, f"s{t}")).lastrowid)
    fake_claude.add("other")                                     # a non-empty list; the sessions are not in it
    store.update_run(db, runs[1], misses=4)                      # the 5th miss fails the run
    fail_on(monkeypatch, agents, "status", lambda sid, sessions: sid == f"s{t1}")
    implement.tick(db, cfg)
    result = {r["id"]: r["result"] for r in store.list_table(db, "runs")}
    assert result[runs[0]] == "running" and result[runs[1]] == "failed"
    assert "session" in store.get_task(db, t1)["error"]


def test_implement_failing_finish_does_not_stop_other_runs(env, cfg, fake_claude, monkeypatch):
    db, (t1, t2) = implementing(env, cfg)
    fake_claude.behave('cd api && echo ok > ok.txt && git add ok.txt && git commit -qm ok && tq done')
    implement.tick(db, cfg)
    fake_claude.wait_idle()
    fail_on(monkeypatch, implement, "run_checks", lambda cfg, task, prs: task["id"] == t1)
    implement.tick(db, cfg)
    assert store.get_task(db, t1)["state"] == "implementing" and store.get_task(db, t2)["state"] == "in_review"
    assert "finish" in store.get_task(db, t1)["error"]


def test_plan_failing_cleanup_does_not_stop_tick(env, cfg, repo, fake_claude, monkeypatch):
    db = store.connect(env / "tq.db")
    t1 = store.add_task(db, title="One", source="user", state="new")
    fake_claude.behave("sleep 0")
    plan.tick(db, cfg)
    fake_claude.wait_idle()
    db.execute("UPDATE runs SET result='done'")
    t2 = store.add_task(db, title="Two", source="user", state="new")
    fail_on(monkeypatch, git, "remove", lambda repo, wt: True)
    plan.tick(db, cfg)
    assert store.get_task(db, t2)["state"] == "planning"
    assert "plan-cleanup" in store.get_task(db, t1)["error"]
