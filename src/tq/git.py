"""Local git: worktrees, push, rebase. Operations on the shared .git are serialized per repo."""
import shutil
import subprocess
import threading
from collections import defaultdict
from pathlib import Path

# ponytail: in-process locks; only the daemon touches the shared .git. Use file locks if a second writer appears.
_locks = defaultdict(threading.Lock)


class GitError(RuntimeError):
    pass


def run(*args, cwd):
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if p.returncode:
        raise GitError(f"git {' '.join(args)}: {p.stderr.strip()}")
    return p.stdout.strip()


def worktree(repo, path, *, ref, branch=None):
    """Create a fresh worktree at path: detached at ref, or on a new branch from ref."""
    repo, path = Path(repo), Path(path)
    with _locks[str(repo)]:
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
