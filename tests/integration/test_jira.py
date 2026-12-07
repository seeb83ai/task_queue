import base64
import json

import pytest
import respx

from tq import actions, platforms, store
from tq.platforms.jira import Jira, adf_to_text, text_to_adf

BASE = "https://corp.atlassian.net"
INST = {"type": "jira", "url": BASE, "token_env": "J_T", "user_env": "J_U",
        "project_repos": {"PROJ": "api"}, "import_jql": "labels = agent",
        "priorities": {"Highest": "P0", "Medium": "P2"},
        "tracker": {"assignee": "me", "on": {"in_progress": {"transition": "In Progress"}, "done": {"transition": "Done"}}}}


@pytest.fixture(params=["cloud", "datacenter"])
def jira(request, monkeypatch):
    monkeypatch.setenv("J_T", "tok")
    monkeypatch.setenv("J_U", "me@corp")
    v = "3" if request.param == "cloud" else "2"
    with respx.mock(base_url=f"{BASE}/rest/api/{v}", assert_all_called=False) as m:
        yield Jira("jira", {**INST, "flavor": request.param}), m, request.param


def body(flavor, text):
    return text_to_adf(text) if flavor == "cloud" else text


def issue(flavor, key="PROJ-1", **fields):
    return {"key": key, "fields": {
        "summary": "Rate limiting", "description": body(flavor, "First para\n\nSecond"),
        "status": {"name": "To Do", "statusCategory": {"key": "new"}}, "priority": {"name": "Highest"},
        "assignee": {"accountId": "acc-1", "name": "sam"}, "issuetype": {"name": "Story"},
        "subtasks": [{"key": "PROJ-2"}],
        "issuelinks": [{"type": {"inward": "is blocked by"}, "inwardIssue": {"key": "PROJ-9"}},
                       {"type": {"inward": "is blocked by"}, "outwardIssue": {"key": "PROJ-8"}}],
        "creator": {"accountId": "acc-7", "name": "cy"},
        "comment": {"comments": [{"id": "10", "author": {"displayName": "Bo", "accountId": "acc-2", "name": "bo"},
                                  "body": body(flavor, "hi")}]},
        **fields}}


def test_auth(jira):
    j, m, flavor = jira
    r = m.get("/issue/PROJ-1").respond(json=issue(flavor))
    m.get("/search/jql" if flavor == "cloud" else "/search").respond(json={"issues": []})
    j.fetch("PROJ-1")
    auth = r.calls[0].request.headers["Authorization"]
    assert auth == ("Basic " + base64.b64encode(b"me@corp:tok").decode() if flavor == "cloud" else "Bearer tok")


def test_fetch(jira):
    j, m, flavor = jira
    m.get("/issue/PROJ-1").respond(json=issue(flavor))
    m.get("/search/jql" if flavor == "cloud" else "/search").respond(json={"issues": [{"key": "PROJ-3"}]})
    t = j.fetch("PROJ-1")
    assert (t.title, t.body, t.priority, t.closed, t.is_epic) == ("Rate limiting", "First para\n\nSecond", "P0", False, False)
    assert t.children == ["PROJ-2", "PROJ-3"] and t.blocked_by == ["PROJ-9"]
    assert t.assignee == ("acc-1" if flavor == "cloud" else "sam")
    assert t.author == ("acc-7" if flavor == "cloud" else "cy")
    assert t.comments == [{"id": "10", "author": "acc-2" if flavor == "cloud" else "bo", "name": "Bo", "body": "hi"}]


def test_fetch_missing(jira):
    j, m, _ = jira
    m.get("/issue/PROJ-404").respond(404)
    with pytest.raises(LookupError):
        j.fetch("PROJ-404")


def test_search_create_comment(jira):
    j, m, flavor = jira
    s = m.get("/search/jql" if flavor == "cloud" else "/search").respond(json={"issues": [{"key": "PROJ-5"}]})
    assert j.search() == ["PROJ-5"] and s.calls[0].request.url.params["jql"] == "labels = agent"
    c = m.post("/issue").respond(201, json={"key": "PROJ-6"})
    assert j.create("Sub", "Body", parent="PROJ-1") == "PROJ-6"
    sent = json.loads(c.calls[0].request.content)["fields"]
    assert sent["project"] == {"key": "PROJ"} and sent["parent"] == {"key": "PROJ-1"}
    assert sent["issuetype"] == {"name": "Sub-task"} and sent["description"] == body(flavor, "Body")
    cm = m.post("/issue/PROJ-6/comment").respond(201, json={})
    j.comment("PROJ-6", "hello")
    assert json.loads(cm.calls[0].request.content) == {"body": body(flavor, "hello")}


def test_emit_transitions_and_assignee(jira):
    j, m, flavor = jira
    m.get("/myself").respond(json={"accountId": "acc-me", "name": "me"})
    a = m.put("/issue/PROJ-1/assignee").respond(204)
    m.get("/issue/PROJ-1/transitions").respond(json={"transitions": [
        {"id": "21", "name": "Start", "to": {"name": "In Progress"}}, {"id": "31", "name": "Done", "to": {"name": "Done"}}]})
    t = m.post("/issue/PROJ-1/transitions").respond(204)
    j.emit("PROJ-1", "in_progress")
    assert json.loads(a.calls[0].request.content) == ({"accountId": "acc-me"} if flavor == "cloud" else {"name": "me"})
    assert json.loads(t.calls[0].request.content) == {"transition": {"id": "21"}}
    j.emit("PROJ-1", "in_review")          # unmapped: nothing happens
    with pytest.raises(LookupError, match="Blocked"):
        Jira("jira", {**INST, "flavor": flavor, "tracker": {"on": {"blocked": {"transition": "Blocked"}}}}).emit("PROJ-1", "blocked")
    assert j.me() == ("acc-me" if flavor == "cloud" else "me")


def test_epic(jira):
    j, m, flavor = jira
    m.get("/issue/PROJ-1").respond(json=issue(flavor, issuetype={"name": "Epic"}, subtasks=[], issuelinks=[]))
    m.get("/search/jql" if flavor == "cloud" else "/search").respond(json={"issues": [{"key": "PROJ-4"}]})
    t = j.fetch("PROJ-1")
    assert t.is_epic and t.children == ["PROJ-4"]


def test_adf_roundtrip():
    doc = {"type": "doc", "version": 1, "content": [
        {"type": "heading", "content": [{"type": "text", "text": "Title"}]},
        {"type": "paragraph", "content": [{"type": "text", "text": "a"}, {"type": "hardBreak"}, {"type": "text", "text": "b"}]},
        {"type": "bulletList", "content": [{"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "x"}]}]}]}]}
    assert adf_to_text(doc) == "Title\n\na\nb\n\n- x"
    assert adf_to_text(text_to_adf("one\n\ntwo")) == "one\n\ntwo"
    assert adf_to_text(None) == ""


def test_add_jira_key_routes_repo(env, cfg, monkeypatch):
    monkeypatch.setenv("J_T", "tok"); monkeypatch.setenv("J_U", "me@corp")
    cfg["instances"]["jira"] = {**INST, "flavor": "cloud"}
    db = store.connect(env / "tq.db")
    with respx.mock(base_url=f"{BASE}/rest/api/3", assert_all_called=False) as m:
        m.get("/issue/PROJ-1").respond(json=issue("cloud", subtasks=[], issuelinks=[]))
        m.get("/issue/OTHER-1").respond(json=issue("cloud", key="OTHER-1", subtasks=[], issuelinks=[]))
        m.get("/search/jql").respond(json={"issues": []})
        assert platforms.resolve(cfg, "PROJ-1") == ("jira", "PROJ-1")
        t = store.get_task(db, actions.add(db, "PROJ-1", cfg=cfg))
        assert (t["repo"], t["priority"], t["attention"]) == ("api", "P0", None)
        o = store.get_task(db, actions.add(db, "OTHER-1", cfg=cfg))
        assert o["repo"] is None and "OTHER" in o["attention"]


def test_me_equals_fetch_assignee_for_same_user(jira):
    j, m, flavor = jira
    m.get("/myself").respond(json={"accountId": "acc-1", "name": "sam"})
    m.get("/issue/PROJ-1").respond(json=issue(flavor))
    m.get("/search/jql" if flavor == "cloud" else "/search").respond(json={"issues": []})
    assert j.me() == j.fetch("PROJ-1").assignee


def test_fetch_editors_from_changelog(jira):
    j, m, flavor = jira
    uid = "accountId" if flavor == "cloud" else "name"
    hist = lambda at, field, who: {"created": at, "author": {uid: who}, "items": [{"field": field}]}
    data = issue(flavor) | {"changelog": {"histories": [
        hist("2026-01-01T00:00:00.000+0000", "description", "A"), hist("2026-01-03T00:00:00.000+0000", "description", "B"),
        hist("2026-01-02T00:00:00.000+0000", "summary", "S"), hist("2026-01-04T00:00:00.000+0000", "status", "X")]}}
    r = m.get("/issue/PROJ-1").respond(json=data)
    m.get("/search/jql" if flavor == "cloud" else "/search").respond(json={"issues": []})
    assert set(j.fetch("PROJ-1").editors) == {"S", "B"}
    assert r.calls[0].request.url.params["expand"] == "changelog"
