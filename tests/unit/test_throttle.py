from datetime import UTC, datetime, timedelta

import pytest

from tq import store, usage
from tq.steps import common


@pytest.fixture
def db(tmp_path):
    return store.connect(tmp_path / "t.db")


USAGE = """You are currently using your subscription to power your Claude Code usage

Current session: 70% used · resets Dec 7, 12:50am (Europe/Berlin)
Current week (all models): 24% used · resets Dec 7, 4pm (Europe/Berlin)
"""


def test_parse_usage():
    assert usage.parse(USAGE) == usage.Usage(70, 24)
    assert usage.parse("You are using an API key") is None          # no subscription: no throttling


def test_usage_is_cached(monkeypatch):
    calls = []
    monkeypatch.setattr(usage, "_cache", None)
    monkeypatch.setattr(usage, "_read", lambda: calls.append(1) or USAGE)
    assert usage.usage() == usage.usage() == usage.Usage(70, 24)
    assert len(calls) == 1


def test_may_start(db, monkeypatch):
    cfg = {"limits": {"stop_new_sessions_at_pct": 90}}
    monkeypatch.setattr(usage, "usage", lambda **_: usage.Usage(10, 20))
    assert common.may_start(db, cfg) is True
    store.set_meta(db, "paused", "1")
    assert common.may_start(db, cfg) is False
    store.set_meta(db, "paused", None)
    monkeypatch.setattr(usage, "usage", lambda **_: usage.Usage(90, 20))
    assert common.may_start(db, cfg) is False
    monkeypatch.setattr(usage, "usage", lambda **_: usage.Usage(10, 95))
    assert common.may_start(db, cfg) is False


def _runs(db, n, started_at=None):
    tid = store.add_task(db, title="t", source="user", state="new")
    for _ in range(n):
        db.execute("INSERT INTO runs (task_id, role, session_id, started_at, result) VALUES (?, 'plan', 's1', ?, 'stopped')",
                   (tid, started_at or store.now()))
    return tid


def test_unknown_usage_stops_new_sessions(db, monkeypatch):
    monkeypatch.setattr(usage, "_read", lambda: "")
    assert common.start_blocker(db, {}) == "usage unknown"
    assert common.may_start(db, {}) is False
    assert common.may_start(db, {"limits": {"on_unknown_usage": "allow"}}) is True


@pytest.mark.parametrize("answer", [RuntimeError("boom"), ["a", "list"]])
def test_unreadable_usage_is_unknown(monkeypatch, answer):
    def read():
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(usage, "_read", read)
    assert usage.usage() is None


def test_may_start_reads_usage_at_most_60s_old(db, monkeypatch):
    import time
    monkeypatch.setattr(usage, "_cache", (time.time() - 61, usage.Usage(10, 10)))
    monkeypatch.setattr(usage, "_read", lambda: USAGE.replace("70%", "95%"))
    assert common.start_blocker(db, {}) == "usage 95 %"


def test_daily_run_cap(db):
    from datetime import UTC, datetime, timedelta
    cfg = {"limits": {"max_runs_per_day": 3}}
    _runs(db, 1, (datetime.now(UTC) - timedelta(hours=25)).isoformat(timespec="seconds"))
    _runs(db, 2)
    assert common.daily_runs(db, cfg) == (2, 3)
    assert common.may_start(db, cfg) is True
    _runs(db, 1)
    assert common.may_start(db, cfg) is False
    assert common.start_blocker(db, cfg) == "3 runs in 24 h"
    assert common.daily_runs(db, cfg) == (3, 3)


def test_task_run_cap(db):
    from tq import actions
    cfg = {"limits": {"max_runs_per_task": 2}}
    tid = _runs(db, 1)
    assert common.over_task_cap(db, cfg, tid) is False
    _runs_for(db, tid)
    assert common.over_task_cap(db, cfg, tid) is True
    assert store.get_task(db, tid)["attention"] == "run cap 2 reached; tq retry allows 2 more runs"
    actions.retry(db, tid)
    assert common.over_task_cap(db, cfg, tid) is False


def test_task_run_cap_ignores_failed_starts(db):
    cfg = {"limits": {"max_runs_per_task": 2}}
    tid = store.add_task(db, title="t", source="user", state="new")
    for _ in range(2):
        db.execute("INSERT INTO runs (task_id, role, started_at, result) VALUES (?, 'plan', ?, 'failed')", (tid, store.now()))
    assert common.over_task_cap(db, cfg, tid) is False
    _runs_for(db, tid)
    _runs_for(db, tid)
    assert common.over_task_cap(db, cfg, tid) is True


def _runs_for(db, tid):
    db.execute("INSERT INTO runs (task_id, role, session_id, started_at, result) VALUES (?, 'plan', 's1', ?, 'stopped')", (tid, store.now()))


def test_rate_limit_pause_blocks_starts(db):
    later = (datetime.now(UTC) + timedelta(minutes=5)).isoformat(timespec="seconds")
    store.set_meta(db, "rate_limited_until", later)
    assert common.start_blocker(db, {}) == f"rate limited until {later}"
    store.set_meta(db, "rate_limited_until", "2000-01-01T00:00:00+00:00")
    assert common.start_blocker(db, {}) is None
