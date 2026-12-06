"""Live smoke test against a real GitHub test repo. Run: TQ_LIVE_GITHUB_PROJECT=owner/repo GITHUB_TOKEN=... pytest -m live"""
import os

import pytest

from tq.platforms.github import GitHub

pytestmark = pytest.mark.live
PROJECT = os.environ.get("TQ_LIVE_GITHUB_PROJECT")


@pytest.mark.skipif(not PROJECT, reason="TQ_LIVE_GITHUB_PROJECT not set")
def test_issue_roundtrip():
    gh = GitHub("github", {"type": "github", "token_env": "GITHUB_TOKEN",
                           "tracker": {"on": {"done": {"close": True}}}})
    ref = gh.create("tq live smoke test", "created by tests/live", project=PROJECT)
    gh.comment(ref, "comment from tq")
    assert gh.fetch(ref).title == "tq live smoke test"
    gh.emit(ref, "done")
    assert gh.fetch(ref).closed
