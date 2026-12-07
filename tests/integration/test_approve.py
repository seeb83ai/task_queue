import json

import pytest

from conftest import as_agent
from tq import actions, store

PLAN = """---
prs:
  - {key: api, repo: api}
  - {key: web, repo: web, depends_on: [api]}
subtasks:
  - {key: cfg, title: Migrate config, prs: [{key: api, repo: api}]}
  - {key: docs, title: Document limits, blocked_by: [cfg], prs: [{key: web, repo: web}]}
---
## Spec
Rate limiting.
## PR api
Middleware.
## PR web
429 page.
## Subtask cfg
Move config.
## Subtask docs
Write docs.
"""


@pytest.fixture
def setup(env, cfg):
    cfg["instances"]["files"] = {"type": "files", "path": str(env / "tickets")}
    cfg["repos"][0]["instance"] = "files"
    cfg["repos"].append({"name": "web", "path": str(env / "web"), "instance": "files"})
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="Rate limiting", body="Idea body", source="user", state="planned", plan_md=PLAN)
    return db, cfg, tid


def test_approve_idea_creates_tickets_rows_and_deps(env, setup):
    db, cfg, tid = setup
    actions.act(db, cfg, tid, "approve")

    task = store.get_task(db, tid)
    assert (task["state"], task["instance"], task["ext_ref"]) == ("approved", "files", "file:rate-limiting")
    ticket = (env / "tickets" / "rate-limiting.md").read_text()
    assert "Idea body" in ticket and "429 page." in ticket          # plan commented on the ticket

    prs = {(p["task_id"], p["key"]): p for p in store.list_table(db, "prs")}
    assert json.loads(prs[(tid, "web")]["depends_on"]) == ["api"]
    assert prs[(tid, "api")]["state"] == "planned"

    cfg_t, docs_t = [t for t in store.list_tasks(db) if t["parent_id"] == tid]
    assert {cfg_t["title"], docs_t["title"]} == {"Migrate config", "Document limits"}
    cfg_t = next(t for t in store.list_tasks(db) if t["title"] == "Migrate config")
    docs_t = next(t for t in store.list_tasks(db) if t["title"] == "Document limits")
    assert cfg_t["state"] == "approved" and cfg_t["ext_ref"] == "file:migrate-config"
    assert "Move config." in cfg_t["plan_md"] and "Rate limiting." in cfg_t["plan_md"]
    assert (cfg_t["id"], "api") in prs and (docs_t["id"], "web") in prs
    assert store.list_table(db, "deps") == [{"task_id": docs_t["id"], "blocked_by_id": cfg_t["id"], "dropped": 0}]
    assert "parent: file:rate-limiting" in (env / "tickets" / "migrate-config.md").read_text()


def test_approve_only_planned(setup):
    db, cfg, tid = setup
    store.update_task(db, tid, state="new")
    with pytest.raises(actions.Invalid):
        actions.act(db, cfg, tid, "approve")


def test_replan_stores_reason(setup):
    db, cfg, tid = setup
    actions.act(db, cfg, tid, "replan", reason="split the web part")
    assert store.get_task(db, tid)["state"] == "new"
    assert actions.details(db, tid)["notes"][0]["text"] == "replan requested: split the web part"


def test_note_from_agent(setup, monkeypatch):
    db, cfg, tid = setup
    run = db.execute("INSERT INTO runs (task_id, role, started_at) VALUES (?, 'plan', 'x')", (tid,)).lastrowid
    as_agent(monkeypatch, db, run)
    actions.note(db, "chose token bucket")
    [n] = actions.details(db, tid)["notes"]
    assert (n["text"], n["run_id"]) == ("chose token bucket", run)


def test_import_file_ticket(env, setup):
    db, cfg, _ = setup
    (env / "tickets").mkdir(exist_ok=True)
    (env / "tickets" / "bug.md").write_text("---\ntitle: Fix bug\npriority: P1\n---\nSteps\n")
    tid = actions.add(db, "file:bug", cfg=cfg)
    t = store.get_task(db, tid)
    assert (t["title"], t["body"], t["priority"], t["instance"], t["ext_ref"], t["state"]) == \
        ("Fix bug", "Steps", "P1", "files", "file:bug", "new")
    with pytest.raises(actions.Invalid, match="already imported"):
        actions.add(db, "file:bug", cfg=cfg)


def test_add_explicit_priority_overrides_ticket(env, setup):
    db, cfg, _ = setup
    (env / "tickets").mkdir(exist_ok=True)
    (env / "tickets" / "p1.md").write_text("---\ntitle: A\npriority: P1\n---\nx\n")
    (env / "tickets" / "none.md").write_text("---\ntitle: B\n---\nx\n")
    assert store.get_task(db, actions.add(db, "file:p1", cfg=cfg, priority="P0"))["priority"] == "P0"
    assert store.get_task(db, actions.add(db, "file:none", cfg=cfg, priority="P3"))["priority"] == "P3"


def test_approve_pulls_unknown_external_blocker(env, setup):
    db, cfg, tid = setup
    (env / "tickets").mkdir(exist_ok=True)
    (env / "tickets" / "ext.md").write_text("---\ntitle: External\n---\nx\n")
    store.update_task(db, tid, plan_md=PLAN.replace("blocked_by: [cfg]", "blocked_by: [cfg, file:ext]"))
    actions.act(db, cfg, tid, "approve")
    ext = next(t for t in store.list_tasks(db) if t["ext_ref"] == "file:ext")
    assert ext["state"] == "proposed"
    assert any(d["blocked_by_id"] == ext["id"] for d in store.list_table(db, "deps"))


def _ticket_files(env):
    return sorted(p.stem for p in (env / "tickets").glob("*.md"))


def _blocking(monkeypatch, name, when):
    """Wrap Files.<name>: the first call for which when(*args) holds sets `entered` and waits for `release`."""
    import threading
    from tq.platforms.files import Files
    entered, release, real = threading.Event(), threading.Event(), getattr(Files, name)

    def wrapped(self, *args, **kw):
        if when(*args) and not entered.is_set():
            entered.set()
            assert release.wait(10)
        return real(self, *args, **kw)
    monkeypatch.setattr(Files, name, wrapped)
    return entered, release


def _in_thread(fn, *args):
    import threading
    box = {}

    def run():
        try:
            fn(*args)
        except Exception as e:  # noqa: BLE001 – re-raised by the test
            box["error"] = e
    t = threading.Thread(target=run)
    t.start()
    return t, box


def test_parallel_approvals_create_one_set_of_tickets(env, setup, monkeypatch):
    db, cfg, tid = setup
    other = store.add_task(db, title="Other", source="user", state="approved")
    store.update_task(db, tid, error="tracker event blocked: stale")    # an old error is no resume claim
    entered, release = _blocking(monkeypatch, "create", lambda *a: True)
    db_a, db_b = store.connect(env / "tq.db"), store.connect(env / "tq.db")
    t, box = _in_thread(actions.act, db_a, cfg, tid, "approve")
    try:
        assert entered.wait(10)
        assert store.claim(db_b, other, from_state="approved", to_state="implementing", role="implement")
        with pytest.raises(actions.Invalid):
            actions.act(db_b, cfg, tid, "approve")
    finally:
        release.set()
        t.join()
    assert "error" not in box
    assert len(_ticket_files(env)) == 3
    assert {t["state"] for t in store.list_tasks(db) if tid in (t["id"], t["parent_id"])} == {"approved"}


def test_sync_does_not_import_tickets_during_an_approval(env, setup, monkeypatch):
    from tq.steps import sync
    db, cfg, tid = setup
    del cfg["instances"]["github"]
    cfg["instances"]["files"]["import"] = True
    from tq.platforms.files import Files
    real, entered, release = Files.create, *_blocking(monkeypatch, "comment", lambda *a: False)

    def create(self, title, body, parent=None, project=None):
        ref = real(self, title, body, parent=parent, project=project)
        if parent and not entered.is_set():      # first subtask ticket exists, its ref is not written yet
            entered.set()
            assert release.wait(10)
        return ref
    monkeypatch.setattr(Files, "create", create)
    t, box = _in_thread(actions.act, store.connect(env / "tq.db"), cfg, tid, "approve")
    try:
        assert entered.wait(10)
        sync.tick(db, cfg)
    finally:
        release.set()
        t.join()
    assert "error" not in box
    sync.tick(db, cfg)
    refs = [t["ext_ref"] for t in store.list_tasks(db)]
    assert sorted(r for r in refs if r) == sorted(f"file:{s}" for s in _ticket_files(env))
    assert len(refs) == 3 and store.get_task(db, tid)["state"] == "approved"


def test_blocker_import_holds_no_lock(env, setup, monkeypatch):
    import time
    db, cfg, tid = setup
    (env / "tickets").mkdir(exist_ok=True)
    (env / "tickets" / "ext.md").write_text("---\ntitle: External\n---\nx\n")
    store.update_task(db, tid, plan_md=PLAN.replace("blocked_by: [cfg]", "blocked_by: [cfg, file:ext]"))
    other = store.add_task(db, title="Other", source="user", state="approved")
    entered, release = _blocking(monkeypatch, "fetch", lambda ref: ref == "file:ext")
    t, box = _in_thread(actions.act, store.connect(env / "tq.db"), cfg, tid, "approve")
    try:
        assert entered.wait(10)
        start = time.monotonic()
        assert store.claim(store.connect(env / "tq.db"), other, from_state="approved", to_state="implementing",
                           role="implement")
        assert time.monotonic() - start < 1
    finally:
        release.set()
        t.join()
    assert "error" not in box
    assert store.get_task(db, tid)["state"] == "approved"


def test_approve_resumes_after_a_tracker_failure(env, setup, monkeypatch):
    from tq.platforms.files import Files
    db, cfg, tid = setup
    real = Files.create

    def failing(self, title, body, parent=None, project=None):
        if title == "Document limits":
            raise RuntimeError("tracker down")
        return real(self, title, body, parent=parent, project=project)
    monkeypatch.setattr(Files, "create", failing)
    with pytest.raises(RuntimeError):
        actions.act(db, cfg, tid, "approve")
    task = store.get_task(db, tid)
    assert task["state"] == "approving" and "tracker down" in task["error"]
    subs = [t for t in store.list_tasks(db) if t["parent_id"] == tid]
    assert len(subs) == 2 and all(s["state"] == "approving" for s in subs)
    assert len(_ticket_files(env)) == 2

    store.update_task(db, tid, error=None)          # an approval is running
    with pytest.raises(actions.Invalid, match="approving"):
        actions.act(db, cfg, tid, "approve")
    store.update_task(db, tid, error="tracker down")

    monkeypatch.setattr(Files, "create", real)
    actions.act(db, cfg, tid, "approve")
    assert len(_ticket_files(env)) == 3
    task = store.get_task(db, tid)
    assert (task["state"], task["error"]) == ("approved", None)
    assert {t["state"] for t in store.list_tasks(db) if t["parent_id"] == tid} == {"approved"}
    assert len(store.list_table(db, "deps")) == 1


def test_failed_approval_blocks_imports_only_until_cancel(env, setup, monkeypatch):
    from tq.platforms.files import Files
    from tq.steps import sync
    db, cfg, tid = setup
    del cfg["instances"]["github"]
    cfg["instances"]["files"]["import"] = True
    real = Files.create

    def failing(self, title, body, parent=None, project=None):
        if title == "Document limits":
            raise RuntimeError("tracker down")
        return real(self, title, body, parent=parent, project=project)
    monkeypatch.setattr(Files, "create", failing)
    with pytest.raises(RuntimeError):
        actions.act(db, cfg, tid, "approve")
    actions.act(db, cfg, tid, "cancel")
    (env / "tickets" / "bug.md").write_text("---\ntitle: Bug\n---\nx\n")
    sync.tick(db, cfg)
    assert any(t["ext_ref"] == "file:bug" for t in store.list_tasks(db))
    assert {t["state"] for t in store.list_tasks(db) if t["parent_id"] == tid} == {"cancelled"}


def test_retry_keeps_a_failed_approval_resumable(env, setup, monkeypatch):
    from tq.platforms.files import Files
    db, cfg, tid = setup
    real = Files.create

    def failing(self, title, body, parent=None, project=None):
        if title == "Document limits":
            raise RuntimeError("tracker down")
        return real(self, title, body, parent=parent, project=project)
    monkeypatch.setattr(Files, "create", failing)
    with pytest.raises(RuntimeError):
        actions.act(db, cfg, tid, "approve")
    store.update_task(db, tid, attention="auto approve failed")
    actions.act(db, cfg, tid, "retry")
    assert store.get_task(db, tid)["attention"] is None
    monkeypatch.setattr(Files, "create", real)
    actions.act(db, cfg, tid, "approve")
    assert len(_ticket_files(env)) == 3 and store.get_task(db, tid)["state"] == "approved"


def test_approve_dedupes_blocked_by(env, setup):
    db, cfg, tid = setup
    (env / "tickets").mkdir(exist_ok=True)
    (env / "tickets" / "ext.md").write_text("---\ntitle: External\n---\nx\n")
    store.update_task(db, tid, plan_md=PLAN.replace("blocked_by: [cfg]", "blocked_by: [cfg, cfg, file:ext, file:ext]"))
    actions.act(db, cfg, tid, "approve")
    assert store.get_task(db, tid)["state"] == "approved"
    exts = [t for t in store.list_tasks(db) if t["ext_ref"] == "file:ext"]
    assert len(exts) == 1
    deps = store.list_table(db, "deps")
    assert len([d for d in deps if exts[0]["id"] == d["blocked_by_id"]]) == 1
    assert len({(d["task_id"], d["blocked_by_id"]) for d in deps}) == len(deps)
