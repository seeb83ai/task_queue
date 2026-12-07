import pytest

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


def _stale_branch(repo, tmp_path):
    """tq/x exists on origin; the worktree is a fresh -B branch from origin/main with the tracking ref fetched."""
    sh("checkout", "-qb", "tq/x", cwd=repo)
    (repo / "old.txt").write_text("old\n"); sh("add", ".", cwd=repo); sh("commit", "-qm", "old", cwd=repo)
    sh("push", "-q", "origin", "tq/x", cwd=repo)
    sh("checkout", "-q", "main", cwd=repo)
    wt = git.worktree(repo, tmp_path / "wt" / "x", ref="origin/main", branch="tq/x", fresh=True)
    (wt / "new.txt").write_text("new\n"); sh("add", ".", cwd=wt); sh("commit", "-qm", "new", cwd=wt)
    return wt


def test_push_replaces_stale_remote_branch(repo, tmp_path):
    wt = _stale_branch(repo, tmp_path)
    with pytest.raises(git.GitError):
        git.push(repo, wt, "tq/x")                       # plain push: non-fast-forward
    git.push(repo, wt, "tq/x", force=True)
    assert sh("ls-remote", "origin", "tq/x", cwd=repo).split()[0] == sh("rev-parse", "HEAD", cwd=wt)


def test_push_lease_rejects_remote_moved_after_fetch(repo, tmp_path):
    wt = _stale_branch(repo, tmp_path)
    other = tmp_path / "other"
    sh("clone", "-q", "-b", "tq/x", str(tmp_path / "origin.git"), str(other))
    for k, v in (("user.email", "t@t"), ("user.name", "t")):
        sh("config", k, v, cwd=other)
    sh("commit", "--allow-empty", "-qm", "theirs", cwd=other)
    sh("push", "-q", "origin", "tq/x", cwd=other)
    theirs = sh("rev-parse", "HEAD", cwd=other)
    with pytest.raises(git.GitError):
        git.push(repo, wt, "tq/x", force=True)
    assert sh("ls-remote", "origin", "tq/x", cwd=repo).split()[0] == theirs


def test_push_new_branch_with_lease(repo, tmp_path):
    wt = git.worktree(repo, tmp_path / "wt" / "n", ref="origin/main", branch="tq/n")
    sh("commit", "--allow-empty", "-qm", "n", cwd=wt)
    git.push(repo, wt, "tq/n", force=True)
    assert sh("ls-remote", "origin", "tq/n", cwd=repo).split()[0] == sh("rev-parse", "HEAD", cwd=wt)


def test_push_lease_rejects_branch_that_appeared_without_tracking_ref(repo, tmp_path):
    wt = git.worktree(repo, tmp_path / "wt" / "n", ref="origin/main", branch="tq/n")
    sh("commit", "--allow-empty", "-qm", "mine", cwd=wt)
    other = git.worktree(repo, tmp_path / "wt" / "o", ref="origin/main", branch="tq/o")
    sh("commit", "--allow-empty", "-qm", "theirs", cwd=other)
    sh("push", "-q", "origin", "tq/o:tq/n", cwd=other)                  # branch exists remotely, diverged
    sh("update-ref", "-d", "refs/remotes/origin/tq/n", cwd=repo)  # no-op if absent
    with pytest.raises(git.GitError):
        git.push(repo, wt, "tq/n", force=True)
