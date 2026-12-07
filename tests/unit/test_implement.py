from tq.steps import implement


def test_branch_name():
    cfg = {"workflow": {"branch_pattern": "tq/{key}-{slug}"}}
    assert implement.branch(cfg, {"id": 3, "ext_ref": "PROJ-123", "title": "Rate limiting: API!"}) == "tq/PROJ-123-rate-limiting-api"
    assert implement.branch(cfg, {"id": 3, "ext_ref": "file:rate-limit", "title": "X"}) == "tq/rate-limit-x"
    assert implement.branch({}, {"id": 3, "ext_ref": None, "title": "A very long title " * 5})[:12] == "tq/t3-a-very"
    assert len(implement.branch({}, {"id": 3, "ext_ref": None, "title": "A very long title " * 5})) <= 60


def test_probe_sandbox(monkeypatch):
    cfg = {"repos": [{"name": "a", "path": "/x", "checks": ["true"]}]}
    monkeypatch.setattr("shutil.which", lambda _: None)
    assert implement.probe_sandbox(cfg) == "bwrap not found"
    assert implement.probe_sandbox({**cfg, "workflow": {"check_sandbox": False}}) is None
    assert implement.probe_sandbox({"repos": [{"name": "a", "path": "/x"}]}) is None


def test_sandbox_unshare_net_only_when_asked():
    assert "--unshare-net" in implement.sandbox({}, [], net=False)
    assert "--unshare-net" not in implement.sandbox({}, [])


def test_probe_sandbox_unshares_net(monkeypatch):
    calls = []
    monkeypatch.setattr("shutil.which", lambda _: "/bin/bwrap")
    monkeypatch.setattr("subprocess.run", lambda argv, **kw: calls.append(argv) or type("R", (), {"returncode": 0})())
    repo = {"name": "a", "path": "/x", "checks": ["true"]}
    implement.probe_sandbox({"repos": [repo]})
    implement.probe_sandbox({"repos": [{**repo, "check_network": False}]})
    assert "--unshare-net" not in calls[0] and "--unshare-net" in calls[1]
