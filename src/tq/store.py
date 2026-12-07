"""SQLite store: schema, migrations and the task state machine. The DB is the queue."""
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

STATES = ("proposed", "rejected", "new", "planning", "planned", "approving", "approved",
          "implementing", "in_review", "mergeable", "done", "cancelled", "failed")
PROGRESS = {"planned", "in_review", "mergeable", "done"}   # a task that reaches one has recovered
TERMINAL = {"rejected", "done", "cancelled", "failed"}
DROPPED = {"cancelled", "rejected"}   # a child in these states is not part of the work any more
DEAD = DROPPED | {"failed"}            # a blocker in these states never becomes done
BLOCKER = "blocker "                   # prefix of the attention text of the dead-blocker sweep

# SPEC §4. Every non-terminal state may also go to cancelled / failed.
TRANSITIONS = {
    "proposed": {"new", "rejected"},
    "new": {"planning", "planned"},
    "planning": {"planned", "new"},
    "planned": {"approving", "new"},
    "approving": {"approved"},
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
    "ALTER TABLE runs ADD COLUMN model TEXT;",
    """
    CREATE TABLE failures (
      kind TEXT NOT NULL, item_id TEXT NOT NULL, task_id INTEGER REFERENCES tasks(id),
      count INTEGER NOT NULL, next_at TEXT NOT NULL, error TEXT NOT NULL,
      PRIMARY KEY (kind, item_id)
    );
    """,
    "ALTER TABLE runs ADD COLUMN comment_ids TEXT;",
    "ALTER TABLE tasks ADD COLUMN reassigned_to TEXT;",
    "ALTER TABLE prs ADD COLUMN head_sha TEXT;",
    "ALTER TABLE prs ADD COLUMN head_sha_at TEXT;",
    "ALTER TABLE tasks ADD COLUMN run_floor INTEGER NOT NULL DEFAULT 0;",
    "ALTER TABLE prs ADD COLUMN pushed_sha TEXT;",
    "ALTER TABLE notes ADD COLUMN untrusted INTEGER NOT NULL DEFAULT 0;",
    "ALTER TABLE tasks ADD COLUMN refreshed_state TEXT;",
    "ALTER TABLE prs ADD COLUMN ci_rerun_at TEXT;",
    "ALTER TABLE deps ADD COLUMN dropped INTEGER NOT NULL DEFAULT 0;",
    "ALTER TABLE runs ADD COLUMN misses INTEGER NOT NULL DEFAULT 0;",
    "ALTER TABLE tasks ADD COLUMN tracker_priority TEXT; UPDATE tasks SET tracker_priority=priority WHERE ext_ref IS NOT NULL;",
    "ALTER TABLE tasks ADD COLUMN cause TEXT; ALTER TABLE tasks ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0; "
    "ALTER TABLE tasks ADD COLUMN retry_at TEXT;",
    "ALTER TABLE prs ADD COLUMN rebases INTEGER NOT NULL DEFAULT 0; "
    "ALTER TABLE prs ADD COLUMN rebase_agents INTEGER NOT NULL DEFAULT 0; "
    "UPDATE prs SET rebase_agents=(SELECT COUNT(*) FROM runs WHERE runs.pr_id=prs.id AND runs.role='fix_rebase');",
    "ALTER TABLE runs ADD COLUMN session_uuid TEXT;",
]


class InvalidTransition(ValueError):
    pass


def now():
    return datetime.now(UTC).isoformat(timespec="seconds")


def new_head(db, pr_id, sha):
    """A new commit is the PR head: its CI and mergeability are unknown.
    It also needs a new merge request: the platform may cancel auto-merge on a push."""
    db.execute("""UPDATE prs SET head_sha=?, head_sha_at=?, ci=NULL, ci_rerun_at=NULL, merge_requested_at=NULL,
                  state=CASE WHEN state='mergeable' THEN 'ready' ELSE state END WHERE id=?""", (sha, now(), pr_id))


def connect(path):
    """Open the DB (WAL, autocommit) and apply pending migrations."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    with tx(db):  # ponytail: one write lock per connect, so concurrent processes migrate once
        db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        row = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        version = int(row[0]) if row else 0
        for i, sql in enumerate(MIGRATIONS[version:], start=version + 1):
            # ponytail: executescript() would COMMIT the open tx; split is safe while no ';' sits in a literal
            for stmt in sql.split(";"):
                if stmt.strip():
                    db.execute(stmt)
            db.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', ?)", (str(i),))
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
    cur = db.execute("UPDATE tasks SET state=?, updated_at=? WHERE id=? AND state=?",
                     (to, now(), task_id, task["state"]))   # compare-and-set: other processes write too
    if cur.rowcount == 0:
        raise InvalidTransition(f"task {task_id}: state changed from {task['state']}, not moved to {to}")
    if to in PROGRESS:   # the step worked: the next failure starts the retry count again
        db.execute("UPDATE tasks SET error=CASE WHEN cause IS NOT NULL THEN NULL ELSE error END, "
                   "cause=NULL, attempts=0, retry_at=NULL WHERE id=?", (task_id,))   # error: the one recovery.fail wrote


@contextmanager
def tx(db):
    """BEGIN IMMEDIATE ... COMMIT, ROLLBACK on any exception."""
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK")
        raise
    db.execute("COMMIT")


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
        if db.execute("SELECT 1 FROM runs WHERE pr_id=? AND result IN ('running','rate_limited')", (pr_id,)).fetchone():
            db.execute("ROLLBACK")
            return None
        run_id = db.execute("INSERT INTO runs (task_id, pr_id, role, started_at) VALUES (?,?,?,?)",
                            (task_id, pr_id, role, now())).lastrowid
        db.execute("UPDATE prs SET fix_rounds=fix_rounds+1 WHERE id=?", (pr_id,))   # counted at spawn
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


LIFECYCLE = ("proposed", "new", "planning", "planned", "approving", "approved",
             "implementing", "in_review", "mergeable", "done")


def update_epics(db):
    """Epics sit outside the state machine: cancelled if all children are dropped, else the earliest
    open lifecycle state, else done if all kept children are done, else failed.
    Returns epics that became done."""
    became_done = []
    for epic in db.execute("SELECT id, state FROM tasks WHERE kind='epic'").fetchall():
        kids = [r[0] for r in db.execute("SELECT state FROM tasks WHERE parent_id=?", (epic[0],))]
        if not kids:
            continue
        live = [k for k in kids if k in LIFECYCLE and k != "done"]
        if all(k in DROPPED for k in kids):
            state = "cancelled"
        elif live:
            state = min(live, key=LIFECYCLE.index)
        else:
            state = "done" if all(k == "done" for k in kids if k not in DROPPED) else "failed"
        if state != epic[1]:
            update_task(db, epic[0], state=state)
            if state == "done":
                became_done.append(epic[0])
    return became_done


def is_blocked(db, task_id):
    return db.execute("""SELECT 1 FROM deps d JOIN tasks b ON b.id=d.blocked_by_id
                         WHERE d.task_id=? AND d.dropped=0 AND b.state!='done'""", (task_id,)).fetchone() is not None


def flag_dead_blockers(db):
    """A dead blocker never becomes done: show it on the dependent unless it already shows something."""
    marks = ",".join("?" * len(DEAD))
    terminal = ",".join("?" * len(TERMINAL))
    for dep in db.execute(f"""SELECT d.task_id, d.blocked_by_id, b.state FROM deps d
                              JOIN tasks b ON b.id=d.blocked_by_id JOIN tasks t ON t.id=d.task_id
                              WHERE d.dropped=0 AND b.state IN ({marks}) AND t.state NOT IN ({terminal})
                              AND t.attention IS NULL ORDER BY d.rowid""", (*DEAD, *TERMINAL)).fetchall():
        task = get_task(db, dep[0])
        if task["attention"] is None:   # first dead blocker wins
            update_task(db, dep[0], attention=f"{BLOCKER}{dep[2]}: task {dep[1]}; "
                                              f"`tq unblock {dep[0]}` drops the dependency")


def get_meta(db, key):
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(db, key, value):
    if value is None:
        db.execute("DELETE FROM meta WHERE key=?", (key,))
    else:
        db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))
