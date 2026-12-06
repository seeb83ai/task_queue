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


def test_rebase_ok_and_conflict(repo, tmp_path):
    wt = git.worktree(repo, tmp_path / "wt" / "b", ref="origin/main", branch="b")
    (wt / "a.txt").write_text("b\n"); sh("add", ".", cwd=wt); sh("commit", "-qm", "b", cwd=wt)
    (repo / "c.txt").write_text("c\n"); sh("add", ".", cwd=repo); sh("commit", "-qm", "c", cwd=repo)
    sh("push", "-q", "origin", "main", cwd=repo)
    assert git.rebase(repo, wt, "origin/main") == []
    (repo / "a.txt").write_text("main\n"); sh("add", ".", cwd=repo); sh("commit", "-qm", "a", cwd=repo)
    sh("push", "-q", "origin", "main", cwd=repo)
    assert git.rebase(repo, wt, "origin/main") == ["a.txt"]
    assert git.rebase_in_progress(wt)
