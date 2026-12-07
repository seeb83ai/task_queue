"""Dashboard HTTP server (stdlib). No logic of its own: it reads the store."""
import hmac
import ipaddress
import json
import re
import secrets
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from urllib.parse import urlsplit

from tq import actions, store, usage
from tq.steps import common

STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8")}


STEP_ROLES = {"plan": ("plan",), "implement": ("implement",), "review": ("fix_ci", "fix_review", "fix_rebase")}
DEFAULT_LIMITS = {"plan": 2, "implement": 5, "review": 3}


def state(db, cfg=None):
    limits = (cfg or {}).get("limits", {})
    runs = [r for r in store.list_table(db, "runs") if r["result"] in ("running", "rate_limited")]
    running = [r for r in runs if r["result"] == "running"]
    u = usage.usage()
    tasks = [t | {"blocked": store.is_blocked(db, t["id"])} for t in store.list_tasks(db)]
    return {"tasks": tasks, "prs": store.list_table(db, "prs"),
            "runs": runs, "rate_limited_until": store.get_meta(db, "rate_limited_until"),
            "paused": bool(store.get_meta(db, "paused")),
            "limits": {step: [sum(r["role"] in roles for r in running), limits.get(step, DEFAULT_LIMITS[step])]
                       for step, roles in STEP_ROLES.items()},
            "usage": u and {"session_pct": u.session_pct, "weekly_pct": u.weekly_pct},
            "throttled": common.start_blocker(db, cfg or {}, usage_age=usage.MAX_AGE_S)}


def loopback(name):
    """True for `localhost` or a loopback IP literal (127.0.0.0/8, ::1)."""
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name or "").is_loopback
    except ValueError:
        return False


def start(db_path, host, port, cfg=None):
    """Start the server in a daemon thread; returns the server (has .thread, .shutdown())."""
    if not loopback(host):
        raise ValueError(f"dashboard host {host!r} is not loopback: bind it to 127.0.0.1 "
                         "and reach it from other machines through an SSH tunnel")
    db = store.connect(db_path)
    # kept in the DB so a page opened before a service restart keeps working (the service restarts often)
    db.execute("INSERT OR IGNORE INTO meta VALUES ('web_token', ?)", (secrets.token_urlsafe(32),))   # first start wins
    token = store.get_meta(db, "web_token")
    lock = threading.Lock()  # ponytail: one shared connection behind a lock, fine for a local dashboard

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def forbidden(self):
            """Block DNS rebinding (Host) and cross-site writes (Content-Type, Origin, token)."""
            h = self.headers
            ok = loopback(urlsplit("//" + (h.get("Host") or "")).hostname)
            if ok and self.command == "POST":
                origin = h.get("Origin")
                ok = ((h.get("Content-Type") or "").split(";")[0].strip().lower() == "application/json"
                      and (origin is None or loopback(urlsplit(origin).hostname))
                      and hmac.compare_digest(h.get("X-TQ-Token") or "", token))
            if not ok:
                self.send(403, {"error": "forbidden"})
            return not ok

        def do_GET(self):
            if self.forbidden():
                return
            if self.path in STATIC:
                name, ctype = STATIC[self.path]
                data = (files("tq") / "static" / name).read_bytes()
                return self.send(200, data.replace(b"__TQ_TOKEN__", token.encode()) if self.path == "/" else data, ctype)
            with lock:
                if self.path == "/api/state":
                    return self.send(200, state(db, cfg))
                if m := re.fullmatch(r"/api/tasks/(\d+)", self.path):
                    try:
                        return self.send(200, actions.details(db, int(m[1])))
                    except actions.NotFound as e:
                        return self.send(404, {"error": str(e)})
            self.send(404, {"error": "not found"})

        def do_POST(self):
            if self.forbidden():
                return
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                with lock:
                    if self.path == "/api/tasks":
                        tid = actions.add(db, body.get("input", ""), priority=body.get("priority", "P2"),
                                          source="user", cfg=cfg or {})
                        return self.send(201, {"id": tid})
                    if self.path in ("/api/pause", "/api/resume"):
                        (actions.pause if self.path == "/api/pause" else actions.resume)(db)
                        return self.send(200, {"paused": self.path == "/api/pause"})
                    if m := re.fullmatch(r"/api/tasks/(\d+)/(\w+)", self.path):
                        actions.act(db, cfg or {}, int(m[1]), m[2], **body)
                        return self.send(200, store.get_task(db, int(m[1])))
                self.send(404, {"error": "not found"})
            except (actions.Invalid, json.JSONDecodeError) as e:
                self.send(400, {"error": str(e)})
            except actions.NotFound as e:
                self.send(404, {"error": str(e)})

    Server = type("Server", (ThreadingHTTPServer,), {"address_family": socket.AF_INET6}) if ":" in host \
        else ThreadingHTTPServer
    srv = Server((host, port), Handler)
    srv.thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv.thread.start()
    return srv
