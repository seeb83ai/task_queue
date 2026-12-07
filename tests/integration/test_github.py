import json

import httpx
import pytest
import respx

from tq.platforms import PlatformError
from tq.platforms.github import GitHub

API = "https://api.github.com"
INST = {"type": "github", "url": API, "token_env": "GH_T", "projects": ["acme/api"],
        "import_label": "agent",
        "tracker": {"assignee": "me", "priority_labels": {"priority:high": "P1"},
                    "on": {"in_progress": {"add_label": "in-progress"},
                           "in_review": {"remove_label": "in-progress", "add_label": "review"},
                           "done": {"close": True}}}}


@pytest.fixture
def gh(monkeypatch):
    monkeypatch.setenv("GH_T", "secret")
    with respx.mock(base_url=API, assert_all_called=False) as m:
        yield GitHub("github", INST), m


def issue(n, **kw):
    return {"id": 1000 + n, "number": n, "title": f"Issue {n}", "body": "Body", "state": "open",
            "labels": [], "assignee": None, "assignees": [], "user": {"login": "cy"}, "html_url": f"https://github.com/acme/api/issues/{n}", **kw}


def test_fetch_issue(gh):
    g, m = gh
    route = m.get("/repos/acme/api/issues/42").respond(json=issue(42, labels=[{"name": "priority:high"}],
                                                                  assignee={"login": "sam"}, assignees=[{"login": "sam"}]))
    m.get("/repos/acme/api/issues/42/sub_issues").respond(json=[issue(43)])
    m.get("/repos/acme/api/issues/42/parent").respond(404)
    m.post("/graphql").respond(json={"data": {"repository": {"issue": {"editor": None, "timelineItems": {"nodes": []}}}}})
    m.get("/repos/acme/api/issues/42/dependencies/blocked_by").respond(
        json=[{**issue(7), "repository_url": f"{API}/repos/acme/web"}])
    m.get("/repos/acme/api/issues/42/comments").respond(json=[{"id": 3, "user": {"login": "bo"}, "body": "hi"}])
    t = g.fetch("acme/api#42")
    assert t.editors == []
    assert route.calls[0].request.headers["Authorization"] == "Bearer secret"
    assert (t.ref, t.title, t.priority, t.assignee, t.closed) == ("acme/api#42", "Issue 42", "P1", "sam", False)
    assert t.children == ["acme/api#43"] and t.blocked_by == ["acme/web#7"] and t.parent is None
    assert t.comments == [{"id": "3", "author": "bo", "body": "hi"}] and t.author == "cy"


def test_search_uses_import_label(gh):
    g, m = gh
    route = m.get("/repos/acme/api/issues").respond(json=[issue(1), {**issue(2), "pull_request": {}}])
    assert g.search() == ["acme/api#1"]
    assert route.calls[0].request.url.params["labels"] == "agent"


def test_create_with_parent_links_sub_issue(gh):
    g, m = gh
    m.post("/repos/acme/api/issues").respond(201, json=issue(50))
    m.get("/repos/acme/api/issues/42").respond(json=issue(42))
    link = m.post("/repos/acme/api/issues/42/sub_issues").respond(201, json={})
    assert g.create("Sub", "body", parent="acme/api#42", project="acme/api") == "acme/api#50"
    assert json.loads(link.calls[0].request.content) == {"sub_issue_id": 1050}


def test_comment_and_emit(gh):
    g, m = gh
    c = m.post("/repos/acme/api/issues/42/comments").respond(201, json={"id": 1})
    g.comment("acme/api#42", "hello")
    assert json.loads(c.calls[0].request.content) == {"body": "hello"}

    m.get("/user").respond(json={"login": "me-user"})
    assign = m.post("/repos/acme/api/issues/42/assignees").respond(201, json={})
    add = m.post("/repos/acme/api/issues/42/labels").respond(200, json=[])
    g.emit("acme/api#42", "in_progress")
    assert json.loads(assign.calls[0].request.content) == {"assignees": ["me-user"]}
    assert json.loads(add.calls[0].request.content) == {"labels": ["in-progress"]}

    rm = m.delete("/repos/acme/api/issues/42/labels/in-progress").respond(404)   # already gone is fine
    g.emit("acme/api#42", "in_review")
    assert rm.called

    close = m.patch("/repos/acme/api/issues/42").respond(200, json={})
    g.emit("acme/api#42", "done")
    assert json.loads(close.calls[0].request.content) == {"state": "closed"}
    g.emit("acme/api#42", "blocked")   # no mapping: no call, no error


def test_emit_error_raises(gh):
    g, m = gh
    m.post("/repos/acme/api/issues/42/labels").respond(403, json={"message": "forbidden"})
    m.get("/user").respond(json={"login": "x"})
    m.post("/repos/acme/api/issues/42/assignees").respond(201, json={})
    with pytest.raises(httpx.HTTPStatusError):
        g.emit("acme/api#42", "in_progress")


def test_open_pr(gh):
    g, m = gh
    r = m.post("/repos/acme/api/pulls").respond(201, json={"number": 9, "html_url": "https://github.com/acme/api/pull/9"})
    assert g.open_pr("acme/api", "tq/x", "main", "T", "B", draft=True) == (9, "https://github.com/acme/api/pull/9")
    assert json.loads(r.calls[0].request.content) == {"title": "T", "body": "B", "head": "tq/x", "base": "main", "draft": True}


def test_find_pr(gh):
    g, m = gh
    r = m.get("/repos/acme/api/pulls").respond(json=[{"number": 9, "html_url": "https://github.com/acme/api/pull/9"}])
    assert g.find_pr("acme/api", "tq/x") == (9, "https://github.com/acme/api/pull/9")
    assert (r.calls[0].request.url.params["head"], r.calls[0].request.url.params["state"]) == ("acme:tq/x", "open")
    r.respond(json=[])
    assert g.find_pr("acme/api", "tq/x") is None


def pr_routes(m, *, merged=False, draft=True, mergeable_state="clean", runs=(), status="pending", status_count=0,
              reviews=(), threads=(), issue_comments=(), review_comments=(), workflow_runs=()):
    m.get("/repos/acme/api/pulls/9").respond(json={"state": "closed" if merged else "open", "merged": merged,
        "draft": draft, "mergeable_state": mergeable_state, "head": {"sha": "abc"}, "node_id": "PR_9"})
    m.get("/repos/acme/api/commits/abc/check-runs").respond(json={"check_runs": list(runs)})
    m.get("/repos/acme/api/commits/abc/status").respond(json={"state": status, "total_count": status_count})
    m.get("/repos/acme/api/actions/runs", params={"head_sha": "abc"}).respond(json={"workflow_runs": list(workflow_runs)})
    m.get("/repos/acme/api/pulls/9/reviews").respond(json=list(reviews))
    m.post("/graphql").respond(json={"data": {"repository": {"pullRequest": {"reviewThreads": {
        "nodes": [{"isResolved": r} for r in threads]}}}}})
    m.get("/repos/acme/api/issues/9/comments").respond(json=list(issue_comments))
    m.get("/repos/acme/api/pulls/9/comments").respond(json=list(review_comments))


def run_(status="completed", conclusion="success", id=1, name="test"):
    return {"id": id, "name": name, "status": status, "conclusion": conclusion}


STARTUP_FAILURE = {"id": 5, "conclusion": "startup_failure"}


@pytest.mark.parametrize("runs,status,count,ci,wf", [
    ((), "pending", 0, "none", ()),
    ((run_(),), "pending", 0, "green", ()),
    ((run_(), run_(status="in_progress", conclusion=None)), "pending", 0, "pending", ()),
    ((run_(), run_(conclusion="failure")), "pending", 0, "red", ()),
    ((run_(),), "failure", 1, "red", ()),
    ((run_(),), "pending", 1, "pending", ()),
    ((), "pending", 0, "infra", (STARTUP_FAILURE,)),                       # outage: no check runs at all
    ((run_(),), "pending", 0, "infra", (STARTUP_FAILURE,)),                # partial outage is not green
    ((run_(conclusion="startup_failure"),), "pending", 0, "infra", ()),
    ((run_(conclusion="failure"),), "pending", 0, "red", (STARTUP_FAILURE,)),
])
def test_status_ci(gh, runs, status, count, ci, wf):
    g, m = gh
    pr_routes(m, runs=runs, status=status, status_count=count, workflow_runs=wf)
    assert g.status("acme/api", 9, None).ci == ci


def test_status_without_actions_access_is_not_infra(gh):
    g, m = gh
    pr_routes(m, runs=(run_(),))
    m.get("/repos/acme/api/actions/runs", params={"head_sha": "abc"}).respond(403, json={"message": "no access"})
    assert g.status("acme/api", 9, None).ci == "green"


def test_rerun_ci(gh):
    g, m = gh
    m.get("/repos/acme/api/actions/runs", params={"head_sha": "abc"}).respond(json={"workflow_runs": [
        {"id": 5, "conclusion": "startup_failure"}, {"id": 6, "conclusion": "success"}]})
    rr = m.post("/repos/acme/api/actions/runs/5/rerun").respond(201)
    assert g.rerun_ci("acme/api", "abc") == 1
    assert rr.call_count == 1
    assert not [c for c in m.calls if c.request.url.path.endswith("/6/rerun")]


@pytest.mark.parametrize("assoc", [{"author_association": "NONE"}, {"author_association": "CONTRIBUTOR"}, {}])
def test_status_ignores_approval_without_write_access(gh, assoc):
    g, m = gh
    pr_routes(m, draft=False, reviews=[{"user": {"login": "x"}, "state": "APPROVED", **assoc}])
    assert g.status("acme/api", 9, None).approvals == 0


@pytest.mark.parametrize("assoc,expected", [({"author_association": "NONE"}, False), ({"author_association": "CONTRIBUTOR"}, False),
                                            ({}, False), ({"author_association": "MEMBER"}, True)])
def test_status_changes_requested_only_from_trusted(gh, assoc, expected):
    g, m = gh
    pr_routes(m, draft=False, reviews=[{"user": {"login": "x"}, "state": "CHANGES_REQUESTED", **assoc}])
    assert g.status("acme/api", 9, None).changes_requested is expected


def test_status_reviews_threads_comments(gh):
    g, m = gh
    pr_routes(m, draft=False, mergeable_state="behind",
              reviews=[{"user": {"login": "a"}, "state": "CHANGES_REQUESTED"},
                       {"user": {"login": "a"}, "state": "APPROVED", "author_association": "MEMBER"},
                       {"user": {"login": "b"}, "state": "APPROVED", "author_association": "COLLABORATOR"},
                       {"user": {"login": "c"}, "state": "COMMENTED"}],
              threads=[True, False, False],
              issue_comments=[{"id": 1, "user": {"login": "a", "type": "User"}, "body": "old", "created_at": "2026-01-01T00:00:00Z"},
                              {"id": 2, "user": {"login": "ci", "type": "Bot"}, "body": "cov", "created_at": "2026-01-03T00:00:00Z"}],
              review_comments=[{"id": 5, "user": {"login": "a", "type": "User"}, "body": "rename", "path": "x.py",
                                "line": 3, "created_at": "2026-01-02T00:00:00Z"}])
    s = g.status("acme/api", 9, "2026-01-01T00:00:00Z")
    assert (s.state, s.draft, s.approvals, s.changes_requested, s.open_threads, s.behind, s.conflict) == \
        ("open", False, 2, False, 2, True, False)
    assert [(c.id, c.is_bot, c.path, c.line) for c in s.new_comments] == [("i:1", False, None, None), ("r:5", False, "x.py", 3), ("i:2", True, None, None)]


def test_status_merged_and_conflict(gh):
    g, m = gh
    pr_routes(m, merged=True, mergeable_state="dirty")
    s = g.status("acme/api", 9, None)
    assert s.state == "merged" and s.conflict and s.sha == "abc"


def test_mark_ready_and_native_merge_use_graphql(gh):
    g, m = gh
    m.get("/repos/acme/api/pulls/9").respond(json={"node_id": "PR_9"})
    gql = m.post("/graphql").respond(json={"data": {}})
    g.mark_ready("acme/api", 9)
    g.merge("acme/api", 9, "squash", native=True, sha="abc")
    q1, q2 = (json.loads(c.request.content) for c in gql.calls)
    assert "markPullRequestReadyForReview" in q1["query"] and q1["variables"] == {"id": "PR_9"}
    assert "enablePullRequestAutoMerge" in q2["query"] and "expectedHeadOid:$sha" in q2["query"]
    assert q2["variables"] == {"id": "PR_9", "method": "SQUASH", "sha": "abc"}


def test_graphql_errors_raise(gh):
    g, m = gh
    m.get("/repos/acme/api/pulls/9").respond(json={"node_id": "PR_9"})
    m.post("/graphql").respond(json={"errors": [{"message": "nope"}]})
    with pytest.raises(RuntimeError, match="nope"):
        g.mark_ready("acme/api", 9)


def test_service_merge(gh):
    g, m = gh
    r = m.put("/repos/acme/api/pulls/9/merge").respond(200, json={"merged": True})
    g.merge("acme/api", 9, "rebase", native=False, sha="abc")
    assert json.loads(r.calls[0].request.content) == {"merge_method": "rebase", "sha": "abc"}


def test_ci_log_tails_failed_jobs(gh):
    g, m = gh
    m.get("/repos/acme/api/pulls/9").respond(json={"head": {"sha": "abc"}})
    m.get("/repos/acme/api/commits/abc/check-runs").respond(json={"check_runs": [
        run_(id=11, name="lint"), run_(id=12, name="test", conclusion="failure")]})
    m.get("/repos/acme/api/actions/jobs/12/logs").respond(text="\n".join(f"line {i}" for i in range(500)))
    log = g.ci_log("acme/api", 9, max_lines=3)
    assert log == "## test\nline 497\nline 498\nline 499"


def test_reply(gh):
    g, m = gh
    rr = m.post("/repos/acme/api/pulls/9/comments/5/replies").respond(201, json={"id": 77})
    ic = m.post("/repos/acme/api/issues/9/comments").respond(201, json={"id": 78})
    assert g.reply("acme/api", 9, "r:5", "done") == "r:77"
    assert g.reply("acme/api", 9, "i:2", "why?") == "i:78"
    assert json.loads(rr.calls[0].request.content) == {"body": "done"}
    assert json.loads(ic.calls[0].request.content)["body"].startswith("> ")


@pytest.mark.parametrize("cid", ["r:1/../../../x/issues/9/comments?", "i:5/../x", "r:5\n", "x:5", "r:"])
def test_reply_rejects_bad_id(gh, cid):
    g, m = gh
    with pytest.raises(PlatformError):
        g.reply("acme/api", 9, cid, "x")
    assert m.calls.call_count == 0


def test_enterprise_graphql_url(monkeypatch):
    monkeypatch.setenv("GH_T", "x")
    assert GitHub("ghe", {**INST, "url": "https://ghe.corp/api/v3"}).graphql_url == "https://ghe.corp/api/graphql"
    assert GitHub("gh", INST).graphql_url == "https://api.github.com/graphql"


@pytest.mark.parametrize("error", ["Auto merge is not allowed for this repository", "Pull request is in clean status"])
def test_native_merge_falls_back_to_direct_merge(gh, error):
    """tq already checked CI and approvals; GitHub refuses auto-merge without branch protection or once clean."""
    g, m = gh
    m.get("/repos/acme/api/pulls/9").respond(json={"node_id": "PR_9"})
    m.post("/graphql").respond(json={"errors": [{"message": error}]})
    r = m.put("/repos/acme/api/pulls/9/merge").respond(200, json={"merged": True})
    assert g.merge("acme/api", 9, "squash", native=True, sha="abc") is True
    assert json.loads(r.calls[0].request.content) == {"merge_method": "squash", "sha": "abc"}


def test_me_equals_fetch_assignee_for_same_user(gh):
    g, m = gh
    m.get("/user").respond(json={"login": "Sam-Dev"})
    m.get("/repos/acme/api/issues/42").respond(json=issue(42, assignee={"login": "Sam-Dev"}, assignees=[{"login": "Sam-Dev"}]))
    m.get("/repos/acme/api/issues/42/sub_issues").respond(json=[])
    m.get("/repos/acme/api/issues/42/parent").respond(404)
    m.post("/graphql").respond(json={"data": {"repository": {"issue": {"editor": None, "timelineItems": {"nodes": []}}}}})
    m.get("/repos/acme/api/issues/42/dependencies/blocked_by").respond(json=[])
    m.get("/repos/acme/api/issues/42/comments").respond(json=[])
    assert g.me() == g.fetch("acme/api#42").assignee == "Sam-Dev"


def _fetch_multi(gh, logins, assignee=None):
    g, m = gh
    if assignee:
        g = GitHub("github", {**INST, "tracker": {**INST["tracker"], "assignee": assignee}})
    m.get("/user").respond(json={"login": "me-user"})
    m.get("/repos/acme/api/issues/42").respond(json=issue(42, assignees=[{"login": x} for x in logins]))
    m.get("/repos/acme/api/issues/42/sub_issues").respond(json=[])
    m.get("/repos/acme/api/issues/42/parent").respond(404)
    m.post("/graphql").respond(json={"data": {"repository": {"issue": {"editor": None, "timelineItems": {"nodes": []}}}}})
    m.get("/repos/acme/api/issues/42/dependencies/blocked_by").respond(json=[])
    m.get("/repos/acme/api/issues/42/comments").respond(json=[])
    return g.fetch("acme/api#42").assignee


def test_fetch_multi_assignee_with_me(gh):
    assert _fetch_multi(gh, ["sam", "me-user"]) == "me-user"


def test_fetch_multi_assignee_foreign(gh):
    assert _fetch_multi(gh, ["sam", "bo"]) == "sam"


def test_fetch_multi_assignee_configured_login_case_insensitive(gh):
    assert _fetch_multi(gh, ["sam", "Bot-Acct"], assignee="bot-acct") == "Bot-Acct"


def test_emit_fixed_assignee_skips_user_call(gh):
    g, m = gh
    g = GitHub("github", {**INST, "tracker": {**INST["tracker"], "assignee": "bot-acct"}})
    me = m.get("/user").respond(json={"login": "me-user"})
    assign = m.post("/repos/acme/api/issues/42/assignees").respond(201, json={})
    m.post("/repos/acme/api/issues/42/labels").respond(200, json=[])
    g.emit("acme/api#42", "in_progress")
    assert json.loads(assign.calls[0].request.content) == {"assignees": ["bot-acct"]}
    assert not me.called


def test_close_pr(gh):
    g, m = gh
    r = m.patch("/repos/acme/api/pulls/9").respond(json={})
    g.close_pr("acme/api", 9)
    assert (r.calls[0].request.method, json.loads(r.calls[0].request.content)) == ("PATCH", {"state": "closed"})

def test_fetch_editors(gh):
    g, m = gh
    m.get("/repos/acme/api/issues/42").respond(json=issue(42))
    for path in ("sub_issues", "dependencies/blocked_by", "comments"):
        m.get(f"/repos/acme/api/issues/42/{path}").respond(json=[])
    m.get("/repos/acme/api/issues/42/parent").respond(404)
    m.post("/graphql").respond(json={"data": {"repository": {"issue": {
        "editor": {"login": "eve"}, "timelineItems": {"nodes": [{"actor": {"login": "mallory"}}]}}}}})
    assert g.fetch("acme/api#42").editors == ["eve", "mallory"]
