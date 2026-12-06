"""SQLite store: schema, migrations and the task state machine. The DB is the queue."""
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

STATES = ("proposed", "rejected", "new", "planning", "planned", "approved",
          "implementing", "in_review", "mergeable", "done", "cancelled", "failed")
TERMINAL = {"rejected", "done", "cancelled", "failed"}

# SPEC §4. Every non-terminal state may also go to cancelled / failed.
TRANSITIONS = {
    "proposed": {"new", "rejected"},
    "new": {"planning", "planned"},
    "planning": {"planned", "new"},
    "planned": {"approved", "new"},
    "approved": {"implementing", "done"},
    "implementing": {"in_review", "approved"},
    "in_review": {"mergeable", "done"},
    "mergeable": {"done", "in_review"},
}

MIGRATIONS = [
    """
    CREATE TABLE tasks (
      id INTEGER PRIMARY KEY,
      parent_id INTEGER REFERENCES tasks(id),
      kind TEXT NOT NULL DEFAULT 'task' CHECK (kind IN ('epic','task')),
      title TEXT NOT NULL,
      body TEXT NOT NULL DEFAULT '',
      source TEXT NOT NULL,
      instance TEXT,
      ext_ref TEXT,
      repo TEXT,
      priority TEXT NOT NULL DEFAULT 'P2' CHECK (priority IN ('P0','P1','P2','P3')),
      state TEXT NOT NULL,
      attention TEXT,
      paused INTEGER NOT NULL DEFAULT 0,
      plan_mode TEXT NOT NULL DEFAULT 'light' CHECK (plan_mode IN ('full','light','none')),
      plan_md TEXT,
      content_hash TEXT,
      error TEXT,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL,
      UNIQUE (instance, ext_ref)
    );
    CREATE TABLE deps (
      task_id INTEGER NOT NULL REFERENCES tasks(id),
      blocked_by_id INTEGER NOT NULL REFERENCES tasks(id),
      PRIMARY KEY (task_id, blocked_by_id)
    );
    CREATE TABLE prs (
      id INTEGER PRIMARY KEY,
      task_id INTEGER NOT NULL REFERENCES tasks(id),
      key TEXT NOT NULL, repo TEXT NOT NULL, branch TEXT,
      number INTEGER, url TEXT,
      state TEXT NOT NULL DEFAULT 'planned'
        CHECK (state IN ('planned','draft','ready','mergeable','merged','closed')),
      ci TEXT, review TEXT,
      depends_on TEXT NOT NULL DEFAULT '[]',
      last_seen_comment TEXT,
      fix_rounds INTEGER NOT NULL DEFAULT 0,
      UNIQUE (task_id, key)
    );
    CREATE TABLE runs (
      id INTEGER PRIMARY KEY,
      task_id INTEGER NOT NULL REFERENCES tasks(id),
      pr_id INTEGER REFERENCES prs(id),
      role TEXT NOT NULL,
      session_id TEXT,
      started_at TEXT NOT NULL, ended_at TEXT,
      result TEXT NOT NULL DEFAULT 'running'
        CHECK (result IN ('running','done','failed','rate_limited','stopped')),
      attempts INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE notes (
      id INTEGER PRIMARY KEY,
      task_id INTEGER NOT NULL REFERENCES tasks(id),
      run_id INTEGER REFERENCES runs(id),
      text TEXT NOT NULL,
      created_at TEXT NOT NULL
    );
    CREATE TABLE posted_comments (
      instance TEXT NOT NULL, comment_id TEXT NOT NULL, PRIMARY KEY (instance, comment_id)
    );
    """,
    """
    CREATE TABLE replies (
      id INTEGER PRIMARY KEY,
      pr_id INTEGER NOT NULL REFERENCES prs(id),
      run_id INTEGER REFERENCES runs(id),
      comment_id TEXT NOT NULL,
      text TEXT NOT NULL,
      posted_id TEXT
    );
    """,
    "ALTER TABLE prs ADD COLUMN merge_requested_at TEXT;",
]


class InvalidTransition(ValueError):
    pass


def now():
    return datetime.now(UTC).isoformat(timespec="seconds")


def connect(path):
    """Open the DB (WAL, autocommit) and apply pending migrations."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    row = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    version = int(row[0]) if row else 0
    for i, sql in enumerate(MIGRATIONS[version:], start=version + 1):
        db.executescript(f"BEGIN; {sql}; INSERT OR REPLACE INTO meta VALUES ('schema_version', '{i}'); COMMIT;")
    return db


def add_task(db, *, title, source, state, body="", priority="P2", **fields):
    cols = {"title": title, "body": body, "source": source, "state": state,
            "priority": priority, "created_at": now(), "updated_at": now(), **fields}
    sql = f"INSERT INTO tasks ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
    return db.execute(sql, tuple(cols.values())).lastrowid


def get_task(db, task_id):
    row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return dict(row) if row else None


def list_tasks(db, state=None):
    sql = "SELECT * FROM tasks" + (" WHERE state=?" if state else "") + " ORDER BY priority, created_at, id"
    return [dict(r) for r in db.execute(sql, (state,) if state else ())]


def list_table(db, table):
    return [dict(r) for r in db.execute(f"SELECT * FROM {table} ORDER BY rowid")]


def transition(db, task_id, to):
    task = get_task(db, task_id)
    allowed = TRANSITIONS.get(task["state"], set())
    if task["state"] not in TERMINAL:
        allowed = allowed | {"cancelled", "failed"}
    if to not in allowed:
        raise InvalidTransition(f"task {task_id}: {task['state']} -> {to}")
    db.execute("UPDATE tasks SET state=?, updated_at=? WHERE id=?", (to, now(), task_id))


def claim(db, task_id, *, from_state, to_state, role, pr_id=None):
    """Atomically move a task into a step and create its run. Returns run id, or None if taken."""
    db.execute("BEGIN IMMEDIATE")
    try:
        task = get_task(db, task_id)
        busy = db.execute("SELECT 1 FROM runs WHERE task_id=? AND result='running'", (task_id,)).fetchone()
        if task["state"] != from_state or busy:
            db.execute("ROLLBACK")
            return None
        if to_state != from_state:
            transition(db, task_id, to_state)
        run_id = db.execute("INSERT INTO runs (task_id, pr_id, role, started_at) VALUES (?,?,?,?)",
                            (task_id, pr_id, role, now())).lastrowid
        db.execute("COMMIT")
        return run_id
    except Exception:
        db.execute("ROLLBACK")
        raise


def start_pr_run(db, task_id, pr_id, role):
    """Atomically create a run for a PR unless one is already running for it. Returns run id or None."""
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute("SELECT 1 FROM runs WHERE pr_id=? AND result='running'", (pr_id,)).fetchone():
            db.execute("ROLLBACK")
            return None
        run_id = db.execute("INSERT INTO runs (task_id, pr_id, role, started_at) VALUES (?,?,?,?)",
                            (task_id, pr_id, role, now())).lastrowid
        db.execute("COMMIT")
        return run_id
    except Exception:
        db.execute("ROLLBACK")
        raise


def get_run(db, run_id):
    row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    return dict(row) if row else None


def running_runs(db, role=None):
    sql = "SELECT * FROM runs WHERE result='running'" + (" AND role=?" if role else "") + " ORDER BY id"
    return [dict(r) for r in db.execute(sql, (role,) if role else ())]


def update_run(db, run_id, **fields):
    if fields.get("result") and fields["result"] != "running":
        fields.setdefault("ended_at", now())
    db.execute(f"UPDATE runs SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?", (*fields.values(), run_id))


def update_task(db, task_id, **fields):
    fields["updated_at"] = now()
    db.execute(f"UPDATE tasks SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?", (*fields.values(), task_id))
