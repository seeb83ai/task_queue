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
- Write learnings with `tq note "<text>"`.
- Ideas outside the scope: `tq add --proposed` with this text: line 1 a short title (max 80 characters), a blank line, then 1-3 sentences for a human reader: first WHY, then WHAT. Technical detail can follow. Example:
tq add "Retry failed PR replies one by one

One failing reply blocks all later replies on every tick, so review answers never arrive. Catch the error per reply and mark only that reply as failed." --proposed
- When the rebase is complete, run `tq done`.
