"""Local git: worktrees, push, rebase. Operations on the shared .git are serialized per repo."""
import os
import re
import shutil
import subprocess
import threading
from collections import defaultdict
from pathlib import Path

# ponytail: in-process locks; only the daemon touches the shared .git. Use file locks if a second writer appears.
_locks = defaultdict(threading.Lock)


class GitError(RuntimeError):
    pass


class SecretFound(GitError):
    pass


PATTERNS = {name: re.compile(rx) for name, rx in {
    "GitHub token": r"gh[pousr]_[A-Za-z0-9]{36}",
    "GitHub PAT": r"github_pat_[A-Za-z0-9_]{82}",
    "GitLab token": r"glpat-[A-Za-z0-9_-]{20}",
    "Atlassian token": r"ATATT[A-Za-z0-9_=-]{50,}",
    "AWS key": r"AKIA[0-9A-Z]{16}",
    "Anthropic key": r"sk-ant-[A-Za-z0-9_-]{20,}",
    "Slack token": r"xox[abprs]-[A-Za-z0-9-]{10,}",
    "private key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
}.items()}


# Repo-level config is shared with agents. Keys that run code with the user's credentials are refused.
_DANGEROUS = (r"^(core\.(sshcommand|askpass|gitproxy)|credential\..*|remote\..*\.(uploadpack|receivepack))$")


def _git(*args, cwd):
    """The only place tq starts git: repo hooks, fsmonitor and ext:: remotes off, no system gitconfig."""
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "protocol.ext.allow=never", *args],
        cwd=cwd, capture_output=True, text=True, env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1"})


def _check_config(cwd):
    p = _git("config", "--show-scope", "--get-regexp", _DANGEROUS, cwd=cwd)
    if p.returncode == 1:
        return
    if p.returncode:
        raise GitError(f"git config: {p.stderr.strip()}")
    keys = sorted({line.split("\t", 1)[1].split(" ", 1)[0] for line in p.stdout.splitlines()
                   if line.split("\t", 1)[0] in ("local", "worktree")})
    if keys:
        raise GitError(f"repo-level git config sets {', '.join(keys)}; tq refuses to fetch or push with it. "
                       "Move it to ~/.gitconfig or unset it.")


def run(*args, cwd):
    if args[0] in ("fetch", "push"):
        _check_config(cwd)
    p = _git(*args, cwd=cwd)
    if p.returncode:
        raise GitError(f"git {' '.join(args)}: {p.stderr.strip()}")
    return p.stdout.strip()


def worktree(repo, path, *, ref, branch=None, fresh=True):
    """Worktree at path: detached at ref, or on a new branch from ref.
    fresh=False keeps an existing worktree (and the work in it), e.g. after a daemon restart."""
    repo, path = Path(repo), Path(path)
    with _locks[str(repo)]:
        if path.exists() and not fresh:
            return path
        run("fetch", "-q", "origin", cwd=repo)
        if path.exists():
            _remove(repo, path)
        path.parent.mkdir(parents=True, exist_ok=True)
        run("worktree", "add", "-q", *(["-B", branch] if branch else ["--detach"]), str(path), ref, cwd=repo)
    return path


def _remove(repo, path):
    try:
        run("worktree", "remove", "--force", str(path), cwd=repo)
    except GitError:
        shutil.rmtree(path, ignore_errors=True)
        run("worktree", "prune", cwd=repo)


def remove(repo, path):
    with _locks[str(repo)]:
        if Path(path).exists():
            _remove(Path(repo), Path(path))


def scan(path, branch, secrets):
    """Raise SecretFound if a commit not yet on origin adds a secret value or token pattern. Never puts the value in the message."""
    # ponytail: binary diffs are not scanned.
    out = run("log", "-p", "--no-color", "HEAD", "--not", "--remotes=origin", cwd=path)
    sha = ""
    for line in out.splitlines():
        if line.startswith("commit "):
            sha = line[7:19]
        if line.startswith("-"):
            continue
        what = next((f"{n} value" for n, v in secrets if v in line), None) \
            or next((n for n, rx in PATTERNS.items() if rx.search(line)), None)
        if what:
            raise SecretFound(f"possible secret in unpushed commits ({what} in commit {sha}); not pushed. "
                              f"Remove it from the history in {path}; if it is a false positive, push yourself: "
                              f"git -C {path} push -u origin {branch}. Then tq retry")


def push(repo, path, branch, *, secrets, lease=None):
    """Push a tq branch and return the pushed head SHA. With lease (the SHA tq last pushed),
    force-push with --force-with-lease=<branch>:<lease>, so commits someone else pushed are never dropped."""
    with _locks[str(Path(repo))]:
        scan(path, branch, secrets)
        run("push", "-q", *([f"--force-with-lease={branch}:{lease}"] if lease else []), "-u", "origin", branch, cwd=path)
    return head(path)


def head(path):
    return run("rev-parse", "HEAD", cwd=path)


def remote_head(repo, branch):
    """Head SHA of origin/<branch>, fetched now."""
    with _locks[str(Path(repo))]:
        run("fetch", "-q", "origin", cwd=repo)
    return run("rev-parse", f"origin/{branch}", cwd=repo)


def commits_ahead(path, base):
    return int(run("rev-list", "--count", f"{base}..HEAD", cwd=path))


def rebase(repo, path, onto):
    """Fetch and rebase the worktree onto `onto`. Returns [] on success, else the conflicted files
    (the rebase is left in progress for an agent)."""
    with _locks[str(Path(repo))]:
        run("fetch", "-q", "origin", cwd=repo)
    if rebase_in_progress(path):                 # a dead agent's leftover
        run("rebase", "--abort", cwd=path)
    p = _git("rebase", onto, cwd=path)
    if p.returncode == 0:
        return []
    files = run("diff", "--name-only", "--diff-filter=U", cwd=path).splitlines()
    if not files:
        raise GitError(f"git rebase {onto}: {p.stderr.strip()}")
    return files


def rebase_in_progress(path):
    return any((Path(path) / run("rev-parse", "--git-path", d, cwd=path)).exists()
               for d in ("rebase-merge", "rebase-apply"))


def delete_branch(repo, branch):
    """Delete a merged tq branch locally and on origin; missing branches are fine."""
    with _locks[str(Path(repo))]:
        _check_config(repo)
        for args in (("branch", "-D", branch), ("push", "-q", "origin", "--delete", branch)):
            try:
                run(*args, cwd=repo)
            except GitError:
                pass
