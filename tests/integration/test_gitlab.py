import json

import pytest
import respx

from tq import platforms
from tq.platforms import PlatformError
from tq.platforms.gitlab import GitLab

P = "group%2Fapi"


@pytest.fixture(params=["https://gitlab.com", "https://git.corp.example"])
def gl(request, monkeypatch):
    monkeypatch.setenv("GL_T", "secret")
    inst = {"type": "gitlab", "url": request.param, "token_env": "GL_T", "projects": ["group/api"],
            "import_label": "agent",
            "tracker": {"assignee": "me", "priority_labels": {"priority::1": "P0"},
                        "on": {"in_progress": {"add_label": "workflow::in progress"},
                               "in_review": {"remove_label": "workflow::in progress", "add_label": "workflow::review"},
                               "done": {"close": True}}}}
    with respx.mock(base_url=request.param + "/api/v4", assert_all_called=False) as m:
        yield GitLab("gl", inst), m


def issue(iid, **kw):
    return {"iid": iid, "title": f"Issue {iid}", "description": "Body", "state": "opened", "labels": [],
            "assignee": None, "author": {"username": "cy"}, "web_url": f"https://x/group/api/-/issues/{iid}",
            "references": {"full": f"group/api#{iid}"}, **kw}


def test_fetch(gl):
    g, m = gl
    r = m.get(f"/projects/{P}/issues/4").respond(json=issue(4, labels=["priority::1"], assignee={"username": "sam"}))
    m.get(f"/projects/{P}/issues/4/links").respond(json=[
        {**issue(9), "link_type": "is_blocked_by", "references": {"full": "group/web#9"}},
        {**issue(10), "link_type": "relates_to"}])
    m.get(f"/projects/{P}/issues/4/notes").respond(json=[
        {"id": 1, "body": "hi", "system": False, "author": {"username": "bo"}},
        {"id": 2, "body": "changed label", "system": True, "author": {"username": "bo"}}])
    t = g.fetch("group/api#4")
    assert t.editors == []
    assert r.calls[0].request.headers["PRIVATE-TOKEN"] == "secret"
    assert (t.title, t.priority, t.assignee, t.closed, t.blocked_by) == ("Issue 4", "P0", "sam", False, ["group/web#9"])
    assert t.comments == [{"id": "1", "author": "bo", "body": "hi"}] and t.author == "cy"


def test_search_create_comment(gl):
    g, m = gl
    s = m.get(f"/projects/{P}/issues").respond(json=[issue(1)])
    assert g.search() == ["group/api#1"] and s.calls[0].request.url.params["labels"] == "agent"
    m.post(f"/projects/{P}/issues").respond(201, json=issue(5))
    link = m.post(f"/projects/{P}/issues/5/links").respond(201, json={})
    assert g.create("Sub", "b", parent="group/api#1", project="group/api") == "group/api#5"
    assert json.loads(link.calls[0].request.content) == {"target_project_id": "group/api", "target_issue_iid": 1}
    c = m.post(f"/projects/{P}/issues/5/notes").respond(201, json={"id": 1})
    g.comment("group/api#5", "hello")
    assert json.loads(c.calls[0].request.content) == {"body": "hello"}


def test_emit(gl):
    g, m = gl
    m.get("/user").respond(json={"id": 7, "username": "me-user"})
    put = m.put(f"/projects/{P}/issues/4").respond(json={})
    g.emit("group/api#4", "in_progress")
    assert json.loads(put.calls[0].request.content) == {"assignee_ids": [7], "add_labels": "workflow::in progress"}
    g.emit("group/api#4", "in_review")
    assert json.loads(put.calls[1].request.content) == {"remove_labels": "workflow::in progress",
                                                        "add_labels": "workflow::review"}
    g.emit("group/api#4", "done")
    assert json.loads(put.calls[2].request.content) == {"state_event": "close"}
    assert g.me() == "me-user"


def test_open_mr_and_mark_ready(gl):
    g, m = gl
    r = m.post(f"/projects/{P}/merge_requests").respond(201, json={"iid": 3, "web_url": "https://x/mr/3"})
    assert g.open_pr("group/api", "tq/x", "main", "T", "B", draft=True) == (3, "https://x/mr/3")
    assert json.loads(r.calls[0].request.content) == {"source_branch": "tq/x", "target_branch": "main",
                                                      "title": "Draft: T", "description": "B", "remove_source_branch": True}
    m.get(f"/projects/{P}/merge_requests/3").respond(json={"title": "Draft: T"})
    put = m.put(f"/projects/{P}/merge_requests/3").respond(json={})
    g.mark_ready("group/api", 3)
    assert json.loads(put.calls[0].request.content) == {"title": "T"}


def test_find_mr(gl):
    g, m = gl
    r = m.get(f"/projects/{P}/merge_requests").respond(json=[{"iid": 3, "web_url": "https://x/mr/3"}])
    assert g.find_pr("group/api", "tq/x") == (3, "https://x/mr/3")
    assert (r.calls[0].request.url.params["source_branch"], r.calls[0].request.url.params["state"]) == ("tq/x", "opened")
    r.respond(json=[])
    assert g.find_pr("group/api", "tq/x") is None


def mr_routes(m, *, state="opened", draft=False, pipeline="success", merge_status="mergeable", conflicts=False,
              approvals=0, discussions=(), pipeline_sha="abc"):
    m.get(f"/projects/{P}/merge_requests/3").respond(json={
        "state": state, "draft": draft, "detailed_merge_status": merge_status, "has_conflicts": conflicts, "sha": "abc",
        "head_pipeline": {"id": 99, "status": pipeline, "sha": pipeline_sha} if pipeline else None})
    m.get(f"/projects/{P}/merge_requests/3/approvals").respond(json={"approved_by": [{}] * approvals})
    m.get(f"/projects/{P}/merge_requests/3/discussions").respond(json=list(discussions))


@pytest.mark.parametrize("pipeline,ci", [(None, "none"), ("success", "green"), ("failed", "red"),
                                         ("canceled", "red"), ("running", "pending"), ("pending", "pending")])
def test_status_ci(gl, pipeline, ci):
    g, m = gl
    mr_routes(m, pipeline=pipeline)
    assert g.status("group/api", 3, None).ci == ci


def test_status_sha_and_old_pipeline_is_none(gl):
    g, m = gl
    mr_routes(m, pipeline="success", pipeline_sha="old")
    s = g.status("group/api", 3, None)
    assert (s.sha, s.ci) == ("abc", "none")       # no pipeline for this commit yet: grace timer, then needs_user


def test_status_details(gl):
    g, m = gl
    note = lambda id, body, at, user="alice", **kw: {"id": id, "body": body, "system": False, "created_at": at,  # noqa: E731
                                                     "author": {"username": user}, **kw}
    mr_routes(m, state="merged", merge_status="need_rebase", conflicts=True, approvals=2, discussions=[
        {"id": "d1", "notes": [note(1, "old", "2026-01-01T00:00:00Z", resolvable=True, resolved=True)]},
        {"id": "d2", "notes": [note(2, "fix this", "2026-01-02T00:00:00Z", resolvable=True, resolved=False,
                                    position={"new_path": "a.py", "new_line": 4})]},
        {"id": "d3", "notes": [note(3, "pipeline report", "2026-01-03T00:00:00Z", user="project_5_bot_abc")]},
        {"id": "d4", "notes": [{"id": 4, "body": "added commit", "system": True, "created_at": "2026-01-04T00:00:00Z",
                                "author": {"username": "alice"}}]}])
    s = g.status("group/api", 3, "2026-01-01T00:00:00Z")
    assert (s.state, s.approvals, s.open_threads, s.behind, s.conflict) == ("merged", 2, 1, True, True)
    assert [(c.id, c.is_bot, c.path, c.line) for c in s.new_comments] == [("d:d1:1", False, None, None), ("d:d2:2", False, "a.py", 4), ("d:d3:3", True, None, None)]


def test_ci_log_reply_merge(gl):
    g, m = gl
    m.get(f"/projects/{P}/merge_requests/3").respond(json={"head_pipeline": {"id": 99, "status": "failed"}})
    m.get(f"/projects/{P}/pipelines/99/jobs").respond(json=[{"id": 5, "name": "test", "status": "failed"}])
    m.get(f"/projects/{P}/jobs/5/trace").respond(text="a\nb\nc")
    assert g.ci_log("group/api", 3, max_lines=2) == "## test\nb\nc"
    rp = m.post(f"/projects/{P}/merge_requests/3/discussions/d2/notes").respond(201, json={"id": 8})
    assert g.reply("group/api", 3, "d:d2:2", "done") == "d:d2:8"
    assert json.loads(rp.calls[0].request.content) == {"body": "done"}
    mg = m.put(f"/projects/{P}/merge_requests/3/merge").respond(json={})
    g.merge("group/api", 3, "squash", native=True, sha="abc")
    g.merge("group/api", 3, "merge", native=False, sha="abc")
    assert json.loads(mg.calls[0].request.content) == {"squash": True, "sha": "abc", "auto_merge": True,
                                                       "merge_when_pipeline_succeeds": True}
    assert json.loads(mg.calls[1].request.content) == {"squash": False, "sha": "abc"}


@pytest.mark.parametrize("cid", ["d:../../x:1", "d:d2:2/../x", "d:D2:2", "r:5"])
def test_reply_rejects_bad_id(gl, cid):
    g, m = gl
    with pytest.raises(PlatformError):
        g.reply("group/api", 3, cid, "x")
    assert m.calls.call_count == 0


def test_resolve_self_hosted_refs():
    cfg = {"instances": {"gl": {"type": "gitlab", "url": "https://git.corp.example"}},
           "repos": [{"name": "api", "instance": "gl", "project": "group/sub/api"}]}
    assert platforms.resolve(cfg, "https://git.corp.example/group/sub/api/-/issues/7") == ("gl", "group/sub/api#7")
    assert platforms.resolve(cfg, "group/sub/api#7") == ("gl", "group/sub/api#7")
    assert platforms.match_remote(cfg, "git@git.corp.example:group/sub/api.git") == ("gl", "group/sub/api")


def test_me_equals_fetch_assignee_for_same_user(gl):
    g, m = gl
    m.get("/user").respond(json={"id": 7, "username": "Sam-Dev"})
    m.get(f"/projects/{P}/issues/4").respond(json=issue(4, assignee={"username": "Sam-Dev"}))
    m.get(f"/projects/{P}/issues/4/links").respond(json=[])
    m.get(f"/projects/{P}/issues/4/notes").respond(json=[])
    assert g.me() == g.fetch("group/api#4").assignee == "Sam-Dev"


def test_close_mr(gl):
    g, m = gl
    r = m.put(f"/projects/{P}/merge_requests/3").respond(json={})
    g.close_pr("group/api", 3)
    assert (r.calls[0].request.method, json.loads(r.calls[0].request.content)) == ("PUT", {"state_event": "close"})

def test_fetch_editors_from_system_notes(gl):
    g, m = gl
    m.get(f"/projects/{P}/issues/4").respond(json=issue(4))
    m.get(f"/projects/{P}/issues/4/links").respond(json=[])
    sysnote = lambda i, body, who, at: {"id": i, "body": body, "system": True, "author": {"username": who}, "created_at": at}
    m.get(f"/projects/{P}/issues/4/notes").respond(json=[
        sysnote(1, "changed title from **a** to **b**", "old", "2026-01-01T00:00:00Z"),
        sysnote(2, "changed title from **b** to **c**", "eve", "2026-01-02T00:00:00Z"),
        sysnote(3, "changed the description", "mallory", "2026-01-03T00:00:00Z"),
        {"id": 4, "body": "hi", "system": False, "author": {"username": "bo"}, "created_at": "2026-01-04T00:00:00Z"}])
    t = g.fetch("group/api#4")
    assert set(t.editors) == {"eve", "mallory"} and len(t.comments) == 1
