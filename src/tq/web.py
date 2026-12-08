"""Dashboard HTTP server (stdlib). No logic of its own: it reads the store."""
import contextlib
import http.cookies
import hmac
import ipaddress
import json
import math
import re
import secrets
import socket
import sqlite3
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from urllib.parse import parse_qs, urlsplit

import httpx

from tq import actions, platforms, store, usage
from tq.steps import common

STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8")}


STEP_ROLES = {"plan": ("plan",), "implement": ("implement",), "review": ("fix_ci", "fix_review", "fix_rebase")}
DEFAULT_LIMITS = {"plan": 2, "implement": 5, "review": 3}


MAX_BODY = 1 << 20
ACTION_KEYS = {"reason", "priority"}   # the only params actions.act reads
# one place: exception -> HTTP status (first match wins; anything else is a 500)
ERROR_STATUS = ((actions.Invalid, 400), (actions.NotFound, 404), (sqlite3.IntegrityError, 409),
                (platforms.PlatformError, 502), (httpx.HTTPError, 502))


def state(db, cfg, u):
    limits = (cfg or {}).get("limits", {})
    runs = [r for r in store.list_table(db, "runs") if r["result"] in ("running", "rate_limited")]
    running = [r for r in runs if r["result"] == "running"]
    tasks = [t | {"blocked": store.is_blocked(db, t["id"]),
                  "ext_url": platforms.ticket_url(cfg or {}, t["instance"], t["ext_ref"])} for t in store.list_tasks(db)]
    return {"tasks": tasks, "prs": store.list_table(db, "prs"),
            "runs": runs, "rate_limited_until": store.get_meta(db, "rate_limited_until"),
            "repos": [r["name"] for r in (cfg or {}).get("repos") or []],
            "paused": bool(store.get_meta(db, "paused")),
            "retries": ((cfg or {}).get("recovery") or {}).get("retries", 3),
            "limits": {step: [sum(r["role"] in roles for r in running), limits.get(step, DEFAULT_LIMITS[step])]
                       for step, roles in STEP_ROLES.items()}
            | {"runs/24 h": list(common.daily_runs(db, cfg or {}))},
            "usage": u and {"session_pct": u.session_pct, "weekly_pct": u.weekly_pct},
            "throttled": common.start_blocker(db, cfg or {}, usage_age=math.inf)}   # the caller just filled the usage cache


def loopback(name):
    """True for `localhost` or a loopback IP literal (127.0.0.0/8, ::1)."""
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name or "").is_loopback
    except ValueError:
        return False


def token(db):
    """The dashboard login secret; kept in the DB so it survives service restarts (first start wins)."""
    db.execute("INSERT OR IGNORE INTO meta VALUES ('web_token', ?)", (secrets.token_urlsafe(32),))
    return store.get_meta(db, "web_token")


def start(db_path, host, port, cfg=None):
    """Start the server in a daemon thread; returns the server (has .thread, .shutdown())."""
    if not loopback(host):
        raise ValueError(f"dashboard host {host!r} is not loopback: bind it to 127.0.0.1 "
                         "and reach it from other machines through an SSH tunnel")
    with contextlib.closing(store.connect(db_path)) as db:
        tok = token(db)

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
            """Block DNS rebinding (Host), cookie-less clients (repo checks share the loopback) and cross-site writes."""
            h = self.headers
            ok = loopback(urlsplit("//" + (h.get("Host") or "")).hostname)
            if ok:
                try:
                    jar = http.cookies.SimpleCookie(h.get("Cookie") or "")
                except http.cookies.CookieError:
                    jar = {}
                c = jar.get(f"tq_{self.server.server_port}")
                if not (c and hmac.compare_digest(c.value, tok)):
                    return self.send(403, {"error": "forbidden: open the link from `tq dashboard`"}) or True
            if ok and self.command == "POST":
                origin = h.get("Origin")
                ok = ((h.get("Content-Type") or "").split(";")[0].strip().lower() == "application/json"
                      and (origin is None or loopback(urlsplit(origin).hostname))
                      and hmac.compare_digest(h.get("X-TQ-Token") or "", tok))
            if not ok:
                self.send(403, {"error": "forbidden"})
            return not ok

        def serve(self, route):
            """Run route() -> (code, body); the one place that maps errors to a status and a JSON body."""
            try:
                code, body = route()
            except Exception as e:  # noqa: BLE001 – every failure must answer, never drop the connection
                code = next((c for t, c in ERROR_STATUS if isinstance(e, t)), 500)
                if code == 500:
                    traceback.print_exc(file=sys.stderr)
                body = {"error": str(e) if code != 500 else "internal error"}
            self.send(code, body)

        def body(self, allowed):
            """The JSON object of a POST: size-capped, keys limited to `allowed`, string values only."""
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise actions.Invalid("Content-Length is not a number") from None
            if not 0 <= n <= MAX_BODY:
                raise actions.Invalid(f"body must be 0..{MAX_BODY} bytes")
            try:
                body = json.loads(self.rfile.read(n).decode() or "{}")
            except ValueError as e:    # JSONDecodeError and UnicodeDecodeError
                raise actions.Invalid(f"invalid JSON: {e}") from e
            if not isinstance(body, dict):
                raise actions.Invalid("body must be a JSON object")
            if bad := set(body) - allowed:
                raise actions.Invalid(f"unknown field: {', '.join(sorted(bad))}")
            if any(not isinstance(v, str) for v in body.values()):
                raise actions.Invalid("field values must be strings")
            return body

        def do_GET(self):
            u = urlsplit(self.path)
            if u.path == "/" and (key := parse_qs(u.query, keep_blank_values=True).get("key")):   # login: host guard, then the key
                if not loopback(urlsplit("//" + (self.headers.get("Host") or "")).hostname):
                    return self.send(403, {"error": "forbidden"})
                if not hmac.compare_digest(key[0], tok):
                    return self.send(403, {"error": "forbidden"})
                self.send_response(303)
                self.send_header("Location", "/")
                self.send_header("Set-Cookie", f"tq_{self.server.server_port}={tok}; HttpOnly; SameSite=Strict; Path=/")
                self.send_header("Content-Length", "0")
                return self.end_headers()
            if self.forbidden():
                return
            if u.path in STATIC:
                name, ctype = STATIC[u.path]
                data = (files("tq") / "static" / name).read_bytes()
                return self.send(200, data.replace(b"__TQ_TOKEN__", tok.encode()) if u.path == "/" else data, ctype)
            self.serve(self.get)

        def get(self):
            if self.path == "/api/state":
                u = usage.usage()   # before the DB: a slow `claude -p /usage` holds no connection
                with contextlib.closing(store.connect(db_path)) as db:
                    return 200, state(db, cfg or {}, u)
            if m := re.fullmatch(r"/api/tasks/(\d+)", self.path):
                with contextlib.closing(store.connect(db_path)) as db:
                    task = actions.details(db, int(m[1]))
                    return 200, task | {"ext_url": platforms.ticket_url(cfg or {}, task["instance"], task["ext_ref"])}
            return 404, {"error": "not found"}

        def do_POST(self):
            if self.forbidden():
                return
            self.serve(self.post)

        def post(self):
            path = self.path
            m = re.fullmatch(r"/api/tasks/(\d+)/(\w+)", path)
            if path not in ("/api/tasks", "/api/pause", "/api/resume") and not m:
                return 404, {"error": "not found"}
            body = self.body({"/api/tasks": {"input", "priority", "repo"}}.get(path, ACTION_KEYS if m else set()))
            with contextlib.closing(store.connect(db_path)) as db:
                if path == "/api/tasks":
                    tid = actions.add(db, body.get("input", ""), priority=body.get("priority"),
                                      repo=body.get("repo") or None, source="user", cfg=cfg or {})
                    return 201, {"id": tid}
                if m:
                    actions.act(db, cfg or {}, int(m[1]), m[2], **body)
                    return 200, store.get_task(db, int(m[1]))
                (actions.pause if path == "/api/pause" else actions.resume)(db)
                return 200, {"paused": path == "/api/pause"}

    Server = type("Server", (ThreadingHTTPServer,), {"address_family": socket.AF_INET6}) if ":" in host \
        else ThreadingHTTPServer
    srv = Server((host, port), Handler)
    srv.thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv.thread.start()
    return srv
