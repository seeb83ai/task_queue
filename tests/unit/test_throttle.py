import json
import time

import pytest

from tq import store, usage
from tq.steps import common


@pytest.fixture
def db(tmp_path):
    return store.connect(tmp_path / "t.db")


def test_usage_file(tmp_path):
    f = tmp_path / "usage.json"
    assert usage.usage(f) is None
    f.write_text(json.dumps({"session_pct": 42, "weekly_pct": 91.5, "updated_at": time.time()}))
    assert usage.usage(f) == usage.Usage(42, 91.5)
    f.write_text(json.dumps({"session_pct": 1, "weekly_pct": 1, "updated_at": time.time() - 3600}))
    assert usage.usage(f) is None                      # stale: no throttling on old data


def test_may_start(db, monkeypatch):
    cfg = {"limits": {"stop_new_sessions_at_pct": 90}}
    monkeypatch.setattr(usage, "usage", lambda path=None: usage.Usage(10, 20))
    assert common.may_start(db, cfg) is True
    store.set_meta(db, "paused", "1")
    assert common.may_start(db, cfg) is False
    store.set_meta(db, "paused", None)
    monkeypatch.setattr(usage, "usage", lambda path=None: usage.Usage(90, 20))
    assert common.may_start(db, cfg) is False
    monkeypatch.setattr(usage, "usage", lambda path=None: usage.Usage(10, 95))
    assert common.may_start(db, cfg) is False
