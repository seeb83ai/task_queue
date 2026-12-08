import http.client
import json
import os
import re
import socket
import urllib.error
import urllib.request

import pytest

from tq import store, web


@pytest.fixture
def server(env, cfg):
    db = store.connect(env / "tq.db")
    store.add_task(db, title="hello", source="user", state="new")
    srv = web.start(env / "tq.db", host="127.0.0.1", port=0, cfg=cfg)
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def cookie(url):
    """The login cookie header for the server at `url` (token read from the DB, as `tq dashboard` does)."""
    db = store.connect(os.environ["TQ_DB"])
    return f"tq_{url.rsplit(':', 1)[1].split('/')[0]}={web.token(db)}"


def get(url):
    base = url.split("/", 3)[:3]
    req = urllib.request.Request(url, headers={"Cookie": cookie("/".join(base))})
    with urllib.request.urlopen(req) as r:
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


def test_no_cookie_is_forbidden(server):
    for path in ("/", "/dashboard.js", "/api/state"):
        for headers in ({"Cookie": ""}, {"Cookie": f"tq_{port(server)}=wrong"}, {"Cookie": "\x00junk;;="}):
            assert raw(server, "GET", path, {"Host": f"127.0.0.1:{port(server)}", **headers})[0] == 403


def test_login_link(server):
    host = {"Host": f"127.0.0.1:{port(server)}"}
    assert raw(server, "GET", "/?key=wrong", host)[0] == 403
    assert raw(server, "GET", "/?key=", host)[0] == 403
    conn = http.client.HTTPConnection(server.removeprefix("http://"))
    conn.request("GET", "/?key=" + cookie(server).split("=")[1])
    r = conn.getresponse()
    cookie_hdr = r.getheader("Set-Cookie")
    assert r.status == 303 and r.getheader("Location") == "/"
    assert cookie_hdr.startswith(f"tq_{port(server)}=") and "HttpOnly" in cookie_hdr and "SameSite=Strict" in cookie_hdr


def test_post_without_cookie_is_forbidden_and_changes_nothing(server):
    tok = token(server)
    status, _ = raw(server, "POST", "/api/tasks/1/cancel",
                    {"Host": f"127.0.0.1:{port(server)}", "Content-Type": "application/json", "X-TQ-Token": tok,
                     "Cookie": ""}, {})
    assert status == 403 and json.loads(get(server + "/api/tasks/1")[2])["state"] == "new"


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
                                 headers={"Content-Type": "application/json", "X-TQ-Token": token(url.split("/api/")[0]),
                                          "Cookie": cookie(url.split("/api/")[0])})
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
    assert data["limits"]["runs/24 h"] == [0, 40]
    assert data["usage"] == {"session_pct": 0.0, "weekly_pct": 0.0} and data["throttled"] is None
    assert data["retries"] == 3


def test_state_shows_an_environment_hold_as_the_reason_for_no_new_sessions(server, env):
    from tq import recovery
    recovery.hold(store.connect(env / "tq.db"), "env_auth", "Not logged in")
    assert "environment: Not logged in" in json.loads(get(server + "/api/state")[2])["throttled"]


def raw(url, method, path, headers, body=None):
    """Request with exact headers (urllib sets Host itself)."""
    conn = http.client.HTTPConnection(url.removeprefix("http://"))
    conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    for k, v in ({"Cookie": cookie(url)} | headers).items():   # headers={"Cookie": ""} sends none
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
        url = f"http://127.0.0.1:{other.server_port}"
        key = web.token(store.connect(env / "other.db"))
        assert key != web.token(store.connect(env / "tq.db"))
        assert raw(url, "GET", "/", {"Host": f"127.0.0.1:{other.server_port}", "Cookie": f"tq_{other.server_port}={key}"})[0] == 200
        assert raw(url, "GET", "/", {"Host": f"127.0.0.1:{other.server_port}", "Cookie": f"tq_{other.server_port}={token(server)}"})[0] == 403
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


# --- errors, validation, no web lock ---

def rawpost(url, path, data=b"{}", length=None):
    """POST with exact bytes and an arbitrary Content-Length; returns (status, parsed JSON body)."""
    conn = http.client.HTTPConnection(url.removeprefix("http://"), timeout=5)
    conn.putrequest("POST", path, skip_accept_encoding=True)
    conn.putheader("Content-Type", "application/json")
    conn.putheader("X-TQ-Token", token(url))
    conn.putheader("Cookie", cookie(url))
    conn.putheader("Content-Length", str(len(data)) if length is None else length)
    conn.endheaders(data)
    r = conn.getresponse()
    out = r.status, json.loads(r.read())
    conn.close()
    return out


@pytest.mark.parametrize("path,data,length", [
    ("/api/tasks", b"[]", None),
    ("/api/tasks", b'"x"', None),
    ("/api/tasks/1/priority", b'{"db": 1}', None),
    ("/api/tasks/1/priority", b'{"cfg": 1}', None),
    ("/api/tasks", b'{"foo": 1}', None),
    ("/api/tasks", b'{"input": 5}', None),
    ("/api/tasks", b'{"input": "x", "priority": "P9"}', None),
    ("/api/tasks/1/priority", b'{"priority": "P9"}', None),
    ("/api/pause", b'{"x": "y"}', None),
    ("/api/tasks", b"{}", "-1"),
    ("/api/tasks", b"{}", "abc"),
    ("/api/tasks", b"", str(2 << 20)),
    ("/api/tasks", b"\xff", None),
    ("/api/tasks", b"{nope", None),
])
def test_bad_body_is_400(server, path, data, length):
    status, body = rawpost(server, path, data, length)
    assert status == 400 and isinstance(body["error"], str)
    assert [t["title"] for t in json.loads(get(server + "/api/state")[2])["tasks"]] == ["hello"]


def test_constraint_failure_is_409(server, env):
    store.connect(env / "tq.db").execute(
        "CREATE TRIGGER no_insert BEFORE INSERT ON tasks BEGIN SELECT RAISE(ABORT, 'nope'); END")
    status, body = rawpost(server, "/api/tasks", b'{"input": "x"}')
    assert status == 409 and "nope" in body["error"]


def test_unexpected_error_is_500(server, monkeypatch):
    from tq import actions

    def boom(db):
        raise RuntimeError("secret detail")
    monkeypatch.setattr(actions, "pause", boom)
    assert rawpost(server, "/api/pause") == (500, {"error": "internal error"})


@pytest.fixture
def files_server(env, cfg):
    from test_approve import PLAN
    cfg["instances"]["files"] = {"type": "files", "path": str(env / "tickets")}
    cfg["repos"][0]["instance"] = "files"
    cfg["repos"].append({"name": "web", "path": str(env / "web"), "instance": "files"})
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="Rate limiting", body="Idea body", source="user", state="planned", plan_md=PLAN)
    srv = web.start(env / "tq.db", host="127.0.0.1", port=0, cfg=cfg)
    yield f"http://127.0.0.1:{srv.server_port}", tid, db
    srv.shutdown()


@pytest.mark.parametrize("exc", ["platform", "httpx"])
def test_tracker_failure_is_502(files_server, monkeypatch, exc):
    import httpx
    from tq import platforms
    from tq.platforms.files import Files
    url, tid, _ = files_server

    def fail(self, *a, **kw):
        raise platforms.PlatformError("down") if exc == "platform" else httpx.ConnectError("down")
    monkeypatch.setattr(Files, "create", fail)
    status, body = rawpost(url, f"/api/tasks/{tid}/approve")
    assert status == 502 and "down" in body["error"]


def test_blocked_approve_does_not_block_other_requests(files_server, monkeypatch):
    import threading
    from test_approve import _blocking
    url, tid, db = files_server
    entered, release = _blocking(monkeypatch, "create", lambda *a: True)
    out = {}
    t = threading.Thread(target=lambda: out.update(r=rawpost(url, f"/api/tasks/{tid}/approve")))
    t.start()
    try:
        assert entered.wait(10)
        assert get(url + "/api/state")[0] == 200
        assert rawpost(url, "/api/pause")[0] == 200
    finally:
        release.set()
        t.join()
    assert out["r"][0] == 200 and store.get_task(db, tid)["state"] == "approved"


def test_usage_is_single_flight_and_outside_any_web_lock(server, monkeypatch):
    import threading
    from tq import usage
    calls, entered, release = [], threading.Event(), threading.Event()

    def read():
        calls.append(1)
        entered.set()
        assert release.wait(10)
        return "Current session: 7% used\nCurrent week (all models): 8% used"
    monkeypatch.setattr(usage, "_read", read)
    out = []
    ts = [threading.Thread(target=lambda: out.append(json.loads(get(server + "/api/state")[2])))
          for _ in range(2)]
    for t in ts:
        t.start()
    try:
        assert entered.wait(10)
        assert rawpost(server, "/api/pause")[0] == 200
    finally:
        release.set()
        for t in ts:
            t.join()
    assert [o["usage"] for o in out] == [{"session_pct": 7.0, "weekly_pct": 8.0}] * 2
    assert len(calls) == 1


def task_row(server, tid):
    return json.loads(get(f"{server}/api/tasks/{tid}")[2])


def test_state_has_repos(server):
    assert json.loads(get(server + "/api/state")[2])["repos"] == ["api"]


def test_post_repo_and_priority(server):
    tid = post(server + "/api/tasks", {"input": "idea", "repo": "api", "priority": "P1"})[1]["id"]
    t = task_row(server, tid)
    assert (t["repo"], t["priority"]) == ("api", "P1")


def test_post_empty_repo_is_null(server):
    tid = post(server + "/api/tasks", {"input": "idea", "repo": ""})[1]["id"]
    assert task_row(server, tid)["repo"] is None


@pytest.mark.parametrize("body", [{"input": "x", "repo": "nope"}, {"input": "x", "priority": "P9"}])
def test_post_invalid_is_400(server, body):
    with pytest.raises(urllib.error.HTTPError) as e:
        post(server + "/api/tasks", body)
    assert e.value.code == 400


def test_ext_url_in_state_and_detail(server, env):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="new", instance="github", ext_ref="o/r#5")
    db.commit()
    tasks = {t["title"]: t for t in json.loads(get(server + "/api/state")[2])["tasks"]}
    assert tasks["t"]["ext_url"] == "https://github.com/o/r/issues/5" and tasks["hello"]["ext_url"] is None
    assert json.loads(get(server + f"/api/tasks/{tid}")[2])["ext_url"] == "https://github.com/o/r/issues/5"
    assert json.loads(get(server + "/api/tasks/1")[2])["ext_url"] is None
