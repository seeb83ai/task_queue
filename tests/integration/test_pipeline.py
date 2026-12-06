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
  *) echo ok > ok.txt && git add ok.txt && git commit -qm "add ok" && tq done ;;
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
