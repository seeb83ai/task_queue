import json

import pytest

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
    assert store.list_table(db, "deps") == [{"task_id": docs_t["id"], "blocked_by_id": cfg_t["id"]}]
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
    monkeypatch.setenv("TQ_RUN_ID", str(run))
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


def test_approve_pulls_unknown_external_blocker(env, setup):
    db, cfg, tid = setup
    (env / "tickets").mkdir(exist_ok=True)
    (env / "tickets" / "ext.md").write_text("---\ntitle: External\n---\nx\n")
    store.update_task(db, tid, plan_md=PLAN.replace("blocked_by: [cfg]", "blocked_by: [cfg, file:ext]"))
    actions.act(db, cfg, tid, "approve")
    ext = next(t for t in store.list_tasks(db) if t["ext_ref"] == "file:ext")
    assert ext["state"] == "proposed"
    assert any(d["blocked_by_id"] == ext["id"] for d in store.list_table(db, "deps"))
