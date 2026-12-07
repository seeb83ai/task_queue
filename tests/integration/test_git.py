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
        git.push(repo, wt, "tq/x", secrets=[])                       # plain push: non-fast-forward
    old = sh("ls-remote", "origin", "tq/x", cwd=repo).split()[0]
    assert git.push(repo, wt, "tq/x", secrets=[], lease=old) == sh("rev-parse", "HEAD", cwd=wt)
    assert sh("ls-remote", "origin", "tq/x", cwd=repo).split()[0] == sh("rev-parse", "HEAD", cwd=wt)


def test_push_lease_rejects_remote_moved_after_fetch(repo, tmp_path):
    wt = _stale_branch(repo, tmp_path)
    old = sh("ls-remote", "origin", "tq/x", cwd=repo).split()[0]
    other = tmp_path / "other"
    sh("clone", "-q", "-b", "tq/x", str(tmp_path / "origin.git"), str(other))
    for k, v in (("user.email", "t@t"), ("user.name", "t")):
        sh("config", k, v, cwd=other)
    sh("commit", "--allow-empty", "-qm", "theirs", cwd=other)
    sh("push", "-q", "origin", "tq/x", cwd=other)
    theirs = sh("rev-parse", "HEAD", cwd=other)
    with pytest.raises(git.GitError):
        git.push(repo, wt, "tq/x", secrets=[], lease=old)
    assert sh("ls-remote", "origin", "tq/x", cwd=repo).split()[0] == theirs


def test_push_new_branch(repo, tmp_path):
    wt = git.worktree(repo, tmp_path / "wt" / "n", ref="origin/main", branch="tq/n")
    sh("commit", "--allow-empty", "-qm", "n", cwd=wt)
    git.push(repo, wt, "tq/n", secrets=[])
    assert sh("ls-remote", "origin", "tq/n", cwd=repo).split()[0] == sh("rev-parse", "HEAD", cwd=wt)


def test_push_lease_rejects_branch_that_appeared_without_tracking_ref(repo, tmp_path):
    wt = git.worktree(repo, tmp_path / "wt" / "n", ref="origin/main", branch="tq/n")
    sh("commit", "--allow-empty", "-qm", "mine", cwd=wt)
    other = git.worktree(repo, tmp_path / "wt" / "o", ref="origin/main", branch="tq/o")
    sh("commit", "--allow-empty", "-qm", "theirs", cwd=other)
    sh("push", "-q", "origin", "tq/o:tq/n", cwd=other)                  # branch exists remotely, diverged
    sh("update-ref", "-d", "refs/remotes/origin/tq/n", cwd=repo)  # no-op if absent
    with pytest.raises(git.GitError):
        git.push(repo, wt, "tq/n", secrets=[], lease=sh("rev-parse", "origin/main", cwd=repo))


def _plant_hook(repo, tmp_path, name):
    hook = repo / ".git" / "hooks" / name
    hook.write_text(f"#!/bin/sh\ntouch '{tmp_path / 'marker'}'\nexit 1\n")
    hook.chmod(0o755)


@pytest.mark.parametrize("hook", ["pre-push", "post-checkout", "pre-rebase"])
def test_daemon_git_skips_planted_hooks(repo, tmp_path, hook):
    _plant_hook(repo, tmp_path, hook)
    wt = git.worktree(repo, tmp_path / "wt" / "h", ref="origin/main", branch="h")
    if hook == "pre-push":
        (wt / "h.txt").write_text("h\n"); sh("add", ".", cwd=wt); sh("commit", "-qm", "h", cwd=wt)
        git.push(repo, wt, "h", secrets=[])
        assert sh("ls-remote", "origin", "h", cwd=repo)
    elif hook == "pre-rebase":
        (wt / "h.txt").write_text("h\n"); sh("add", ".", cwd=wt); sh("commit", "-qm", "h", cwd=wt)
        (repo / "m.txt").write_text("m\n"); sh("add", ".", cwd=repo); sh("commit", "-qm", "m", cwd=repo)
        sh("push", "-q", "origin", "main", cwd=repo)
        assert git.rebase(repo, wt, "origin/main") == []
    assert not (tmp_path / "marker").exists()


def _worktree_scope_ssh(repo, wt):
    sh("config", "extensions.worktreeConfig", "true", cwd=repo)
    sh("config", "--worktree", "core.sshCommand", "ssh -v", cwd=wt)


def _include_ssh(repo, wt):
    (repo / ".git" / "extra.cfg").write_text("[core]\n\tsshCommand = ssh -v\n")
    sh("config", "include.path", "extra.cfg", cwd=repo)


@pytest.mark.parametrize("setup, key", [
    (lambda r, wt: sh("config", "core.sshCommand", "ssh -v", cwd=r), "core.sshcommand"),
    (lambda r, wt: sh("config", "credential.helper", "store", cwd=r), "credential.helper"),
    (_worktree_scope_ssh, "core.sshcommand"),
    (_include_ssh, "core.sshcommand"),
])
def test_fetch_and_push_refuse_repo_level_credential_config(repo, tmp_path, setup, key):
    wt = git.worktree(repo, tmp_path / "wt" / "c", ref="origin/main", branch="c")
    setup(repo, wt)
    with pytest.raises(git.GitError, match=key):
        git.push(repo, wt, "c", secrets=[])


def test_global_credential_config_is_allowed(repo, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[core]\n\tsshCommand = ssh -v\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    wt = git.worktree(repo, tmp_path / "wt" / "g", ref="origin/main", branch="g")
    git.push(repo, wt, "g", secrets=[])
    assert sh("ls-remote", "origin", "g", cwd=repo)


def _commit(wt, text, msg="c"):
    (wt / "f.txt").write_text(text); sh("add", ".", cwd=wt); sh("commit", "-qm", msg, cwd=wt)


def test_push_blocks_secret_value(repo, tmp_path):
    wt = git.worktree(repo, tmp_path / "wt" / "s", ref="origin/main", branch="tq/s")
    _commit(wt, "token=hunter2hunter2\n")
    with pytest.raises(git.SecretFound) as e:
        git.push(repo, wt, "tq/s", secrets=[("GITHUB_TOKEN", "hunter2hunter2")])
    assert "GITHUB_TOKEN" in str(e.value) and sh("rev-parse", "HEAD", cwd=wt)[:12] in str(e.value)
    assert "hunter2" not in str(e.value)
    assert sh("ls-remote", "origin", "tq/s", cwd=repo) == ""


def test_push_blocks_pattern_in_commit_message(repo, tmp_path):
    wt = git.worktree(repo, tmp_path / "wt" / "p", ref="origin/main", branch="tq/p")
    _commit(wt, "x\n", msg="ghp_" + "a" * 36)
    with pytest.raises(git.SecretFound, match="GitHub token"):
        git.push(repo, wt, "tq/p", secrets=[])


def test_push_allows_removing_a_pushed_secret(repo, tmp_path):
    (repo / "f.txt").write_text("token=hunter2hunter2\n"); sh("add", ".", cwd=repo); sh("commit", "-qm", "leak", cwd=repo)
    sh("push", "-q", "origin", "main", cwd=repo)
    wt = git.worktree(repo, tmp_path / "wt" / "r", ref="origin/main", branch="tq/r")
    _commit(wt, "clean\n")
    git.push(repo, wt, "tq/r", secrets=[("T", "hunter2hunter2")])
    assert sh("ls-remote", "origin", "tq/r", cwd=repo)

