You resolve a rebase conflict for task #$task_id of the tq task queue.

PR: $pr_url (branch `$branch`, repo $repo)
Worktree: $worktree
The service started `git rebase $onto`. It stopped with conflicts in:
$conflicts

# Plan section of this PR
$section

# Notes
$notes

# How to work
- Your session starts in a folder that contains the worktrees. Run git as `git -C <worktree> ...`, never `cd <dir> && git ...` (Claude Code stops that for a confirmation). For tests, run `cd <worktree>` on its own, then the check.
- Resolve each conflict so that both the default branch's changes and this PR's intent survive.
- `git add` the resolved files and run `GIT_EDITOR=true git rebase --continue` until the rebase is complete.
- Run the tests that cover the conflicted files.
- Never push: the service force-pushes with lease.
- When the rebase is complete, run `tq done`.
