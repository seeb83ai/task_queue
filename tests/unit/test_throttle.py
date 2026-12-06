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
    monkeypatch.setattr(usage, "usage", lambda: usage.Usage(10, 20))
    assert common.may_start(db, cfg) is True
    store.set_meta(db, "paused", "1")
    assert common.may_start(db, cfg) is False
    store.set_meta(db, "paused", None)
    monkeypatch.setattr(usage, "usage", lambda: usage.Usage(90, 20))
    assert common.may_start(db, cfg) is False
    monkeypatch.setattr(usage, "usage", lambda: usage.Usage(10, 95))
    assert common.may_start(db, cfg) is False
