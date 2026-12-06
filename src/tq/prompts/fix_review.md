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
- Write learnings with `tq note "<text>"`.
- When all comments are handled, run `tq done`.
