"""Subscription usage from `claude -p /usage`: a local command, it costs no tokens.
None means unknown (no subscription, API billing, an unreadable answer). The caller decides; tq fails closed."""
import json
import re
import subprocess
import threading
import time
from dataclasses import dataclass

MAX_AGE_S = 300   # the dashboard polls every 3 s; ask claude at most every 5 minutes
SESSION = re.compile(r"Current session: (\d+(?:\.\d+)?)% used")
WEEK = re.compile(r"Current week \(all models\): (\d+(?:\.\d+)?)% used")
_lock = threading.Lock()   # single flight: parallel polls start one subprocess, the rest wait for its value
_cache = None     # (time, Usage | None)


@dataclass
class Usage:
    session_pct: float
    weekly_pct: float


def parse(text):
    s, w = SESSION.search(text), WEEK.search(text)
    return Usage(float(s[1]), float(w[1])) if s and w else None


def _read():
    p = subprocess.run(["claude", "-p", "--output-format", "json", "/usage"], capture_output=True, text=True, timeout=60)
    return json.loads(p.stdout).get("result") or ""


def usage(max_age=MAX_AGE_S):
    """Usage, or None when unknown. Asks claude again when the cached value is older than max_age seconds."""
    global _cache
    with _lock:
        if _cache is None or time.time() - _cache[0] > max_age:
            try:
                _cache = (time.time(), parse(_read()))
            except Exception:  # noqa: BLE001 – any failure or format change means unknown
                _cache = (time.time(), None)
        return _cache[1]
