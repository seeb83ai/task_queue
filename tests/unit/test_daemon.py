from tq import daemon


def test_due_steps_respect_intervals():
    calls = []
    steps = [("fast", lambda db, cfg: calls.append("fast"), 5), ("slow", lambda db, cfg: calls.append("slow"), 60)]
    last = {}
    daemon.run_due(None, {}, steps, last, now=100)
    daemon.run_due(None, {}, steps, last, now=106)
    daemon.run_due(None, {}, steps, last, now=161)
    assert calls == ["fast", "slow", "fast", "fast", "slow"]


def test_failing_step_does_not_stop_others():
    calls = []
    steps = [("bad", lambda db, cfg: 1 / 0, 5), ("good", lambda db, cfg: calls.append(1), 5)]
    daemon.run_due(None, {}, steps, {}, now=0)
    assert calls == [1]
