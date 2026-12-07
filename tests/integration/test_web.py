import http.client
import json
import re
import socket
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


def token(url):
    return re.search(rb'name="tq-token" content="([^"]+)"', get(url + "/")[2])[1].decode()


def test_token_survives_a_service_restart(env):
    """An open dashboard page must keep working when the service restarts (it holds the old token)."""
    store.connect(env / "tq.db")
    first = web.start(env / "tq.db", host="127.0.0.1", port=0)
    old = token(f"http://127.0.0.1:{first.server_port}")
    first.shutdown()
    second = web.start(env / "tq.db", host="127.0.0.1", port=0)
    try:
        assert token(f"http://127.0.0.1:{second.server_port}") == old
    finally:
        second.shutdown()


def post(url, body=None):
    req = urllib.request.Request(url, data=json.dumps(body or {}).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "X-TQ-Token": token(url.split("/api/")[0])})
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
    assert data["limits"]["implement"] == [0, 5]
    assert data["usage"] == {"session_pct": 0.0, "weekly_pct": 0.0} and data["throttled"] is None


def raw(url, method, path, headers, body=None):
    """Request with exact headers (urllib sets Host itself)."""
    conn = http.client.HTTPConnection(url.removeprefix("http://"))
    conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    for k, v in headers.items():
        conn.putheader(k, v)
    data = json.dumps(body).encode() if body is not None else b""
    if method == "POST":
        conn.putheader("Content-Length", str(len(data)))
    conn.endheaders(data)
    r = conn.getresponse()
    out = r.status, r.read()
    conn.close()
    return out


def port(url):
    return url.rsplit(":", 1)[1]


def test_foreign_host_is_forbidden(server):
    for path in ("/api/state", "/"):
        status, body = raw(server, "GET", path, {"Host": f"evil.example:{port(server)}"})
        assert (status, json.loads(body)) == (403, {"error": "forbidden"})
    assert raw(server, "GET", "/api/state", {})[0] == 403  # no Host header


def test_localhost_host_is_allowed(server):
    assert raw(server, "GET", "/api/state", {"Host": f"localhost:{port(server)}"})[0] == 200
    assert raw(server, "GET", "/api/state", {"Host": f"[::1]:{port(server)}"})[0] == 200


def paused(url):
    return json.loads(get(url + "/api/state")[2])["paused"]


def test_post_guards(server):
    tok, host = token(server), f"127.0.0.1:{port(server)}"
    good = {"Host": host, "Content-Type": "application/json", "X-TQ-Token": tok}
    bad = [
        good | {"Content-Type": "text/plain"},
        {k: v for k, v in good.items() if k != "Content-Type"},
        good | {"Origin": "http://evil.example"},
        good | {"Origin": "null"},
        {k: v for k, v in good.items() if k != "X-TQ-Token"},
        good | {"X-TQ-Token": "wrong"},
        good | {"Host": "evil.example"},
    ]
    for headers in bad:
        status, body = raw(server, "POST", "/api/pause", headers, {})
        assert (status, json.loads(body)) == (403, {"error": "forbidden"}), headers
        assert paused(server) is False, headers
    ok = good | {"Content-Type": "application/json; charset=utf-8", "Origin": f"http://{host}"}
    assert raw(server, "POST", "/api/pause", ok, {})[0] == 200
    assert paused(server) is True


def test_token_stable_per_server_and_unique_per_database(server, env):
    assert token(server) == token(server)
    other = web.start(env / "other.db", host="127.0.0.1", port=0)
    try:
        assert token(f"http://127.0.0.1:{other.server_port}") != token(server)
    finally:
        other.shutdown()


def test_start_refuses_non_loopback_host(env):
    with pytest.raises(ValueError, match="SSH tunnel"):
        web.start(env / "tq.db", host="0.0.0.0", port=0)
    web.start(env / "tq.db", host="localhost", port=0).shutdown()


def test_start_binds_ipv6_loopback(env):
    try:
        socket.socket(socket.AF_INET6).bind(("::1", 0))
    except OSError:
        pytest.skip("no IPv6 loopback on this host")
    web.start(env / "tq.db", host="::1", port=0).shutdown()


@pytest.mark.parametrize("name,ok", [("localhost", True), ("127.0.0.1", True), ("127.1.2.3", True), ("::1", True),
                                     ("0.0.0.0", False), ("evil.example", False), ("", False), (None, False),
                                     ("192.168.1.2", False), ("localhost.evil.example", False)])
def test_loopback(name, ok):
    assert web.loopback(name) is ok


def test_state_includes_rate_limited_runs(server, env):
    db = store.connect(env / "tq.db")
    for result in ("running", "rate_limited", "done"):
        db.execute("INSERT INTO runs (task_id, role, started_at, result) VALUES (1,'implement','2026-01-01',?)", (result,))
    store.set_meta(db, "rate_limited_until", "2099-01-01T00:00:00+00:00")
    data = json.loads(get(server + "/api/state")[2])
    assert sorted(r["result"] for r in data["runs"]) == ["rate_limited", "running"]
    assert data["rate_limited_until"] == "2099-01-01T00:00:00+00:00"
    assert data["limits"]["implement"][0] == 1
