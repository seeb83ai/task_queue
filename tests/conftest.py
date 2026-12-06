import pytest


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolated config + DB for one test."""
    monkeypatch.setenv("TQ_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.setenv("TQ_DB", str(tmp_path / "tq.db"))
    return tmp_path
