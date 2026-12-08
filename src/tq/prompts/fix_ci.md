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
- Never rebase or merge the default branch: the service rebases when the PR is behind or conflicts.
- Write learnings with `tq note "<text>"`.
- Ideas outside the scope: `tq add --proposed` with this text: line 1 a short title (max 80 characters), a blank line, then 1-3 sentences for a human reader: first WHY, then WHAT. Technical detail can follow. Example:
tq add "Retry failed PR replies one by one

One failing reply blocks all later replies on every tick, so review answers never arrive. Catch the error per reply and mark only that reply as failed." --proposed
- When the fix is committed, run `tq done`.
