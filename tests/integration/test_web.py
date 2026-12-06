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
