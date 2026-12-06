from tq import git

from conftest import git as sh


def test_detached_worktree_on_origin_default(repo, tmp_path):
    sh("commit", "--allow-empty", "-qm", "local only", cwd=repo)   # must not leak into the worktree
    wt = git.worktree(repo, tmp_path / "wt" / "plan-1", ref="origin/main")
    assert (wt / "README.md").exists()
    assert sh("log", "-1", "--format=%s", cwd=wt) == "init"
    assert sh("rev-parse", "--abbrev-ref", "HEAD", cwd=wt) == "HEAD"   # detached
    again = git.worktree(repo, tmp_path / "wt" / "plan-1", ref="origin/main")  # retry: recreated
    assert again == wt
    git.remove(repo, wt)
    assert not wt.exists()
