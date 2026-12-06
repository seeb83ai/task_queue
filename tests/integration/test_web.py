import json
import urllib.error
import urllib.request

import pytest

from tq import store, web


@pytest.fixture
def server(env):
    db = store.connect(env / "tq.db")
    store.add_task(db, title="hello", source="user", state="new")
    srv = web.start(env / "tq.db", host="127.0.0.1", port=0)
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def get(url):
    with urllib.request.urlopen(url) as r:
        return r.status, r.headers.get("Content-Type"), r.read()


def test_state(server):
    status, ctype, body = get(server + "/api/state")
    data = json.loads(body)
    assert status == 200 and ctype.startswith("application/json")
    assert [t["title"] for t in data["tasks"]] == ["hello"]
    assert data["prs"] == [] and data["runs"] == []


def test_task_detail_and_404(server):
    assert json.loads(get(server + "/api/tasks/1")[2])["title"] == "hello"
    with pytest.raises(urllib.error.HTTPError) as e:
        get(server + "/api/tasks/9")
    assert e.value.code == 404


def test_static(server):
    assert b"<html" in get(server + "/")[2]
    assert get(server + "/dashboard.js")[1].startswith("text/javascript")


def post(url, body=None):
    req = urllib.request.Request(url, data=json.dumps(body or {}).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req) as r:
        return r.status, json.loads(r.read())


def test_post_task_and_actions(server):
    status, body = post(server + "/api/tasks", {"input": "From the dashboard", "priority": "P1"})
    assert status == 201
    task = json.loads(get(server + f"/api/tasks/{body['id']}")[2])
    assert (task["state"], task["priority"], task["source"]) == ("new", "P1", "user")

    with pytest.raises(urllib.error.HTTPError) as e:
        post(server + f"/api/tasks/{body['id']}/accept")
    assert e.value.code == 400 and "error" in json.loads(e.value.read())
    with pytest.raises(urllib.error.HTTPError) as e:
        post(server + "/api/tasks/99/accept")
    assert e.value.code == 404
    with pytest.raises(urllib.error.HTTPError) as e:
        post(server + "/api/tasks", {"input": ""})
    assert e.value.code == 400


def test_task_detail_has_notes_prs_runs(server):
    data = json.loads(get(server + "/api/tasks/1")[2])
    assert data["notes"] == [] and data["prs"] == [] and data["runs"] == [] and data["deps"] == []


def test_global_pause(server):
    assert post(server + "/api/pause")[1]["paused"] is True
    assert json.loads(get(server + "/api/state")[2])["paused"] is True
    post(server + "/api/resume")
    assert json.loads(get(server + "/api/state")[2])["paused"] is False


def test_state_has_limits_and_usage(server):
    data = json.loads(get(server + "/api/state")[2])
    assert data["limits"]["implement"] == [0, 5] and data["usage"] is None
