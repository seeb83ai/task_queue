"""The whole pipeline on the fake platform with the fake claude."""
from tq import actions, store
from tq.platforms.fake import Fake
from tq.steps import implement, plan

BEHAVIOR = r'''
case "$FAKE_PROMPT" in
  *"You are the planner"*)
    printf -- '---\nprs:\n  - {key: api, repo: api}\n---\n## Spec\nAdd ok.txt\n## PR api\nCreate ok.txt\n' > TQ_PLAN.md
    tq note "decided: plain text file"
    tq plan submit TQ_PLAN.md ;;
  *) cd api && echo ok > ok.txt && git add ok.txt && git commit -qm "add ok" && tq done ;;
esac
'''


def test_idea_to_draft_pr(env, cfg, fake_claude):
    cfg["instances"]["fake"] = {"type": "fake", "path": str(env / "fake")}
    cfg["repos"][0] |= {"instance": "fake", "project": "acme/api", "checks": ["test -f ok.txt"]}
    fake_claude.behave(BEHAVIOR)
    db = store.connect(env / "tq.db")

    tid = actions.add(db, "Add an ok file", cfg=cfg)
    plan.tick(db, cfg)
    fake_claude.wait_idle()
    assert store.get_task(db, tid)["state"] == "planned"

    actions.act(db, cfg, tid, "approve")
    implement.tick(db, cfg)
    fake_claude.wait_idle()
    implement.tick(db, cfg)

    task = actions.details(db, tid)
    assert task["state"] == "in_review"
    assert [n["text"] for n in task["notes"]] == ["decided: plain text file"]
    [pr] = Fake("fake", cfg["instances"]["fake"]).prs()
    assert pr["draft"] and pr["title"] == "Add an ok file"


def test_idea_to_done_with_automerge(env, cfg, fake_claude):
    from tq.git import run as git_run
    from tq.steps import merge, watch
    cfg["instances"]["fake"] = {"type": "fake", "path": str(env / "fake"), "automerge": True, "merge_via": "service"}
    cfg["repos"][0] |= {"instance": "fake", "project": "acme/api", "checks": ["test -f ok.txt"]}
    fake_claude.behave(BEHAVIOR)
    db = store.connect(env / "tq.db")
    fake = Fake("fake", cfg["instances"]["fake"])

    tid = actions.add(db, "Ship an ok file", cfg=cfg)
    plan.tick(db, cfg); fake_claude.wait_idle()
    actions.act(db, cfg, tid, "approve")
    implement.tick(db, cfg); fake_claude.wait_idle(); implement.tick(db, cfg)
    branch = store.list_table(db, "prs")[0]["branch"]
    sha = git_run("rev-parse", f"origin/{branch}", cwd=cfg["repos"][0]["path"])
    fake.set_pr(1, ci="green", sha=sha)
    watch.tick(db, cfg)                     # draft -> ready
    fake.set_pr(1, approvals=1)
    watch.tick(db, cfg)                     # ready -> mergeable
    merge.tick(db, cfg)
    task = store.get_task(db, tid)
    assert task["state"] == "done" and fake.fetch(task["ext_ref"]).closed
