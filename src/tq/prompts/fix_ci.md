You fix a failing CI pipeline for task #$task_id of the tq task queue.

PR: $pr_url (branch `$branch`, repo $repo)
Worktree: $worktree

# Failed jobs (log tail)
$log

# Plan section of this PR
$section

# Notes
$notes

# How to work
- Your session starts in a folder that contains the worktrees. Run git as `git -C <worktree> ...`, never `cd <dir> && git ...` (Claude Code stops that for a confirmation). For tests, run `cd <worktree>` on its own, then the check.
- Find the cause in the log. Run the failing command locally if you can.
- Fix code or tests, never weaken a test to make it pass.
- Commit in the worktree. Never push: the service pushes.
- Write learnings with `tq note "<text>"`.
- When the fix is committed, run `tq done`.
