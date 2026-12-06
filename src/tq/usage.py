"""Subscription usage. The source is open (docs/spikes/claude-observability.md): whatever measures it
writes {"session_pct", "weekly_pct", "updated_at"} to the usage file; stale or missing data means no throttling."""
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

MAX_AGE_S = 600


@dataclass
class Usage:
    session_pct: float
    weekly_pct: float


def default_path():
    return Path(os.environ.get("TQ_USAGE_FILE", "~/.tq/usage.json")).expanduser()


def usage(path=None):
    p = Path(path) if path else default_path()
    try:
        d = json.loads(p.read_text())
        if time.time() - d["updated_at"] > MAX_AGE_S:
            return None
        return Usage(float(d["session_pct"]), float(d["weekly_pct"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None
