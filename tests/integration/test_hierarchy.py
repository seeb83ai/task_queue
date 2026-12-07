import pytest

from tq import actions, store, web
from tq.platforms.files import Files
from tq.steps import merge, plan, sync


@pytest.fixture
def setup(env, cfg):
    cfg["instances"]["files"] = {"type": "files", "path": str(env / "tickets")}
    db = store.connect(env / "tq.db")
    tickets = env / "tickets"
    tickets.mkdir()

    def ticket(name, **meta):
        lines = "".join(f"{k}: {v}\n" for k, v in {"title": name.title(), **meta}.items())
        (tickets / f"{name}.md").write_text(f"---\n{lines}---\nBody of {name}\n")

    return db, cfg, ticket, Files("files", cfg["instances"]["files"])


def by_ref(db, ref):
    return dict(db.execute("SELECT * FROM tasks WHERE ext_ref=?", (ref,)).fetchone())


def test_epic_imports_children_and_is_never_planned(setup, fake_claude):
    db, cfg, ticket, _ = setup
    ticket("epic", type="epic")
    ticket("child-a", parent="file:epic")
    ticket("child-b", parent="file:epic")
    epic = actions.add(db, "file:epic", cfg=cfg)
    e = store.get_task(db, epic)
    assert e["kind"] == "epic"
    kids = [t for t in store.list_tasks(db) if t["parent_id"] == epic]
    assert sorted(t["ext_ref"] for t in kids) == ["file:child-a", "file:child-b"]
    assert all(t["state"] == "new" and t["kind"] == "task" for t in kids)
    fake_claude.behave("sleep 5")
    plan.tick(db, cfg)
    assert all(r["task_id"] != epic for r in store.running_runs(db))


def test_unknown_blocker_is_pulled_into_inbox(setup):
    db, cfg, ticket, tracker = setup
    ticket("blocker")
    ticket("work", blocked_by="[file:blocker]")
    tid = actions.add(db, "file:work", cfg=cfg)
    b = by_ref(db, "file:blocker")
    assert (b["state"], b["source"]) == ("proposed", f"dependency:{tid}")
    assert store.list_table(db, "deps") == [{"task_id": tid, "blocked_by_id": b["id"], "dropped": 0}]
    assert tracker.fetch("file:work").status == "blocked"


def test_known_blocker_only_links(setup):
    db, cfg, ticket, _ = setup
    ticket("blocker")
    ticket("work", blocked_by="[file:blocker]")
    first = actions.add(db, "file:blocker", cfg=cfg)
    tid = actions.add(db, "file:work", cfg=cfg)
    assert store.list_table(db, "deps") == [{"task_id": tid, "blocked_by_id": first, "dropped": 0}]
    assert len(store.list_tasks(db)) == 2


def test_sync_adds_new_blocker(setup):
    db, cfg, ticket, _ = setup
    ticket("work")
    tid = actions.add(db, "file:work", cfg=cfg)
    ticket("late")
    ticket("work", blocked_by="[file:late]")
    sync.tick(db, cfg)
    assert not db.execute("SELECT 1 FROM tasks WHERE ext_ref='file:late'").fetchone()   # the ticket is fetched again only when the task enters its next state
    store.transition(db, tid, "planning")
    sync.tick(db, cfg)
    assert by_ref(db, "file:late")["state"] == "proposed"
    assert store.list_table(db, "deps")[0]["task_id"] == tid


def test_epic_state_is_derived(setup):
    db, cfg, ticket, tracker = setup
    ticket("epic", type="epic")
    ticket("a", parent="file:epic")
    ticket("b", parent="file:epic")
    epic = actions.add(db, "file:epic", cfg=cfg)
    a, b = by_ref(db, "file:a")["id"], by_ref(db, "file:b")["id"]
    store.update_task(db, a, state="in_review")
    store.update_task(db, b, state="planned")
    merge.tick(db, cfg)
    assert store.get_task(db, epic)["state"] == "planned"
    store.update_task(db, a, state="done")
    store.update_task(db, b, state="done")
    merge.tick(db, cfg)
    assert store.get_task(db, epic)["state"] == "done" and tracker.fetch("file:epic").status == "done"


def test_state_api_marks_blocked(setup):
    db, cfg, ticket, _ = setup
    ticket("blocker")
    ticket("work", blocked_by="[file:blocker]")
    tid = actions.add(db, "file:work", cfg=cfg)
    tasks = {t["id"]: t for t in web.state(db, cfg, None)["tasks"]}
    assert tasks[tid]["blocked"] is True and tasks[by_ref(db, "file:blocker")["id"]]["blocked"] is False


def blocked_pair(setup):
    db, cfg, ticket, _ = setup
    ticket("blocker")
    ticket("work", blocked_by="[file:blocker]")
    work = actions.add(db, "file:work", cfg=cfg)
    return db, cfg, work, by_ref(db, "file:blocker")["id"]


def test_cancelled_blocker_needs_user_who_can_drop_it(setup):
    db, cfg, work, blocker = blocked_pair(setup)
    actions.act(db, cfg, blocker, "accept")
    actions.act(db, cfg, blocker, "cancel")
    merge.tick(db, cfg)
    assert store.get_task(db, work)["attention"].startswith("blocker cancelled")
    actions.act(db, cfg, work, "unblock")
    assert store.get_task(db, work)["attention"] is None
    assert {t["id"]: t for t in web.state(db, cfg, None)["tasks"]}[work]["blocked"] is False
    sync.tick(db, cfg)
    assert store.get_task(db, work)["attention"] is None and not store.is_blocked(db, work)


def test_rejected_blocker_needs_user(setup):
    db, cfg, work, blocker = blocked_pair(setup)
    actions.act(db, cfg, blocker, "reject")
    merge.tick(db, cfg)
    assert store.get_task(db, work)["attention"].startswith("blocker rejected")


def test_unblock_without_dead_blocker_is_invalid(setup):
    db, cfg, work, _ = blocked_pair(setup)
    with pytest.raises(actions.Invalid):
        actions.act(db, cfg, work, "unblock")
    assert store.is_blocked(db, work)


def test_epic_done_via_sync_emits_done(setup):
    db, cfg, ticket, tracker = setup
    ticket("epic", type="epic")
    ticket("a", parent="file:epic")
    ticket("b", parent="file:epic")
    epic = actions.add(db, "file:epic", cfg=cfg)
    store.update_task(db, by_ref(db, "file:a")["id"], state="done")
    actions.act(db, cfg, by_ref(db, "file:b")["id"], "cancel")
    sync.tick(db, cfg)
    assert store.get_task(db, epic)["state"] == "done"
    assert tracker.fetch("file:epic").status == "done"


def test_epic_with_failed_child_is_not_done(setup):
    db, cfg, ticket, _ = setup
    ticket("epic", type="epic")
    ticket("a", parent="file:epic")
    ticket("b", parent="file:epic")
    epic = actions.add(db, "file:epic", cfg=cfg)
    store.update_task(db, by_ref(db, "file:a")["id"], state="done")
    store.update_task(db, by_ref(db, "file:b")["id"], state="failed")
    merge.tick(db, cfg)
    assert store.get_task(db, epic)["state"] == "failed"
