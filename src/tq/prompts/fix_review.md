You handle review comments on a PR for task #$task_id of the tq task queue.

PR: $pr_url (branch `$branch`, repo $repo)
Worktree: $worktree

# New review comments
$comments

# Plan section of this PR
$section

# Notes
$notes

# How to work
- Your session starts in a folder that contains the worktrees. Run git as `git -C <worktree> ...`, never `cd <dir> && git ...` (Claude Code stops that for a confirmation). For tests, run `cd <worktree>` on its own, then the check.
- For each comment: change the code, or answer with `tq pr reply <comment id> "<text>"`.
- If a comment is unclear or you disagree, reply with a question or your reasoning instead of changing code blindly.
- After a code change, reply briefly what you changed.
- Never resolve review threads: the reviewer does that.
- Commit in the worktree. Never push: the service pushes and posts your replies.
- Never rebase or merge the default branch: the service rebases when the PR is behind or conflicts.
- Write learnings with `tq note "<text>"`.
- Ideas outside the scope: `tq add --proposed` with this text: line 1 a short title (max 80 characters), a blank line, then 1-3 sentences for a human reader: first WHY, then WHAT. Technical detail can follow. Example:
tq add "Retry failed PR replies one by one

One failing reply blocks all later replies on every tick, so review answers never arrive. Catch the error per reply and mark only that reply as failed." --proposed
- When all comments are handled, run `tq done`.
