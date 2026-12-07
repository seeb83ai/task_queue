import itertools
import sqlite3
import threading
import time

import pytest

from tq import store

# SPEC §4 – the single source of truth for allowed transitions.
ALLOWED = {
    ("proposed", "new"), ("proposed", "rejected"),
    ("new", "planning"), ("new", "planned"),
    ("planning", "planned"), ("planning", "new"),          # recovery
    ("planned", "approving"), ("planned", "new"),
    ("approving", "approved"),
    ("approved", "implementing"), ("approved", "done"),       # container without own PRs
    ("implementing", "in_review"), ("implementing", "approved"),  # recovery
    ("in_review", "mergeable"), ("in_review", "done"),
    ("mergeable", "done"), ("mergeable", "in_review"),     # approval or CI lost
}
TERMINAL = {"rejected", "done", "cancelled", "failed"}
for s in set(store.STATES) - TERMINAL:
    ALLOWED |= {(s, "cancelled"), (s, "failed")}


@pytest.fixture
def db(tmp_path):
    return store.connect(tmp_path / "t.db")


def task_in(db, state):
    tid = store.add_task(db, title="t", source="user", state="new")
    db.execute("UPDATE tasks SET state=? WHERE id=?", (state, tid))
    return tid


@pytest.mark.parametrize("src,dst", list(itertools.product(store.STATES, repeat=2)))
def test_transition_table(db, src, dst):
    tid = task_in(db, src)
    if (src, dst) in ALLOWED:
        store.transition(db, tid, dst)
        assert store.get_task(db, tid)["state"] == dst
    else:
        with pytest.raises(store.InvalidTransition):
            store.transition(db, tid, dst)


def test_add_and_list(db):
    a = store.add_task(db, title="first", source="user", state="new")
    b = store.add_task(db, title="second", source="user", state="new", priority="P0")
    assert [t["id"] for t in store.list_tasks(db)] == [b, a]  # priority, then age
    assert store.list_tasks(db, state="planning") == []
    assert store.get_task(db, a)["title"] == "first"
    assert store.get_task(db, 999) is None


def test_schema_is_migrated_once(tmp_path):
    store.connect(tmp_path / "t.db")
    db = store.connect(tmp_path / "t.db")  # second open must not fail
    assert db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == str(len(store.MIGRATIONS))
    assert {"head_sha", "head_sha_at"} <= {r[1] for r in db.execute("PRAGMA table_info(prs)")}


def test_tracker_priority_backfill(tmp_path):
    path = tmp_path / "t.db"
    raw = sqlite3.connect(path, isolation_level=None)
    n = next(i for i, sql in enumerate(store.MIGRATIONS) if "tracker_priority" in sql)
    for sql in store.MIGRATIONS[:n]:
        for stmt in sql.split(";"):
            if stmt.strip():
                raw.execute(stmt)
    raw.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    raw.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(n),))
    for ref in ("X-1", None):
        raw.execute("INSERT INTO tasks (title, source, state, priority, ext_ref, created_at, updated_at) "
                    "VALUES ('t', 'user', 'new', 'P0', ?, 'n', 'n')", (ref,))
    raw.close()
    db = store.connect(path)
    assert [r[0] for r in db.execute("SELECT tracker_priority FROM tasks ORDER BY id")] == ["P0", None]


def test_connect_adds_runs_session_uuid_to_an_old_db(tmp_path):
    db = store.connect(tmp_path / "t.db")
    db.execute("ALTER TABLE runs DROP COLUMN session_uuid")
    db.execute("UPDATE meta SET value=? WHERE key='schema_version'", (str(len(store.MIGRATIONS) - 1),))
    db.commit()
    db = store.connect(tmp_path / "t.db")
    assert "session_uuid" in {r[1] for r in db.execute("PRAGMA table_info(runs)")}


def test_concurrent_connect_migrates_once(tmp_path):
    path = tmp_path / "t.db"
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("PRAGMA journal_mode=WAL")
    holder.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    holder.execute("BEGIN IMMEDIATE")
    result = {}

    def run():
        try:
            result["db"] = store.connect(path)
        except Exception as e:
            result["err"] = e

    th = threading.Thread(target=run)
    th.start()
    time.sleep(0.5)  # thread is now waiting on the lock
    for sql in store.MIGRATIONS:
        for stmt in sql.split(";"):
            if stmt.strip():
                holder.execute(stmt)
    holder.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(len(store.MIGRATIONS)),))
    holder.execute("COMMIT")
    th.join()
    assert "err" not in result
    row = result["db"].execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    assert row[0] == str(len(store.MIGRATIONS))


def test_transition_stale_read_loses(db, monkeypatch):
    tid = task_in(db, "done")
    monkeypatch.setattr(store, "get_task", lambda *_: {"state": "in_review"})
    with pytest.raises(store.InvalidTransition):
        store.transition(db, tid, "mergeable")
    monkeypatch.undo()
    assert store.get_task(db, tid)["state"] == "done"


def test_transition_loses_race(db, tmp_path, monkeypatch):
    tid = task_in(db, "implementing")
    real_now = store.now

    def racing_now():
        other = store.connect(tmp_path / "t.db")
        other.execute("UPDATE tasks SET state='cancelled' WHERE id=?", (tid,))
        other.close()
        return real_now()

    monkeypatch.setattr(store, "now", racing_now)
    with pytest.raises(store.InvalidTransition):
        store.transition(db, tid, "in_review")
    assert store.get_task(db, tid)["state"] == "cancelled"


def test_prs_have_rebase_counters(tmp_path):
    db = store.connect(tmp_path / "t.db")
    tid = store.add_task(db, title="t", source="user", state="new")
    db.execute("INSERT INTO prs (task_id, key, repo, state, depends_on) VALUES (?, 'a', 'api', 'planned', '[]')", (tid,))
    row = db.execute("SELECT rebases, rebase_agents FROM prs").fetchone()
    assert tuple(row) == (0, 0)
