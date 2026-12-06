"""Live smoke test against a real GitLab test project.
Run: TQ_LIVE_GITLAB_URL=https://gitlab.com TQ_LIVE_GITLAB_PROJECT=group/repo GITLAB_TOKEN=... pytest -m live"""
import os

import pytest

from tq.platforms.gitlab import GitLab

pytestmark = pytest.mark.live
PROJECT = os.environ.get("TQ_LIVE_GITLAB_PROJECT")


@pytest.mark.skipif(not PROJECT, reason="TQ_LIVE_GITLAB_PROJECT not set")
def test_issue_roundtrip():
    gl = GitLab("gl", {"type": "gitlab", "url": os.environ.get("TQ_LIVE_GITLAB_URL", "https://gitlab.com"),
                       "token_env": "GITLAB_TOKEN", "tracker": {"on": {"done": {"close": True}}}})
    ref = gl.create("tq live smoke test", "created by tests/live", project=PROJECT)
    gl.comment(ref, "comment from tq")
    assert gl.fetch(ref).title == "tq live smoke test"
    gl.emit(ref, "done")
    assert gl.fetch(ref).closed
