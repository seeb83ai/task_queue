"""Dashboard HTTP server (stdlib). No logic of its own: it reads the store."""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files

from tq import store

STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8")}


def state(db):
    return {"tasks": store.list_tasks(db), "prs": store.list_table(db, "prs"),
            "runs": [r for r in store.list_table(db, "runs") if r["result"] == "running"]}


def start(db_path, host, port):
    """Start the server in a daemon thread; returns the server (has .thread, .shutdown())."""
    db = store.connect(db_path)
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

        def do_GET(self):
            if self.path in STATIC:
                name, ctype = STATIC[self.path]
                return self.send(200, (files("tq") / "static" / name).read_bytes(), ctype)
            with lock:
                if self.path == "/api/state":
                    return self.send(200, state(db))
                if m := re.fullmatch(r"/api/tasks/(\d+)", self.path):
                    task = store.get_task(db, int(m[1]))
                    return self.send(200, task) if task else self.send(404, {"error": "not found"})
            self.send(404, {"error": "not found"})

    srv = ThreadingHTTPServer((host, port), Handler)
    srv.thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv.thread.start()
    return srv
