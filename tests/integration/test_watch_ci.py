import json
import pytest

from tq import git, store
from tq.platforms.fake import Fake
from tq.steps import common, watch

from conftest import git as sh

BRANCH = "tq/t1-fix"
COMMIT_FIX = 'cd api && echo fixed > fix.txt && git add fix.txt && git commit -qm fix && tq done'


@pytest.fixture
def setup(env, cfg, repo):
    cfg["instances"]["fake"] = {"type": "fake", "path": str(env / "fake"), "required_approvals": 1}
    cfg["repos"][0] |= {"instance": "fake", "project": "acme/api"}
    cfg["workflow"] = {"fix_rounds_per_pr": 2}
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="Fix", source="user", state="in_review", plan_md="---\nprs: []\n---\n## Spec\nS\n## PR api\nP\n")
    wt = git.worktree(repo, env / "wt" / BRANCH / "api", ref="origin/main", branch=BRANCH)
    sh("commit", "--allow-empty", "-qm", "work", cwd=wt)
    git.push(repo, wt, BRANCH)
    fake = Fake("fake", cfg["instances"]["fake"])
    number, url = fake.open_pr("acme/api", BRANCH, "main", "Fix", "Closes x", draft=True)
    pr = db.execute("INSERT INTO prs (task_id, key, repo, branch, number, url, state) VALUES (?, 'api', 'api', ?, ?, ?, 'draft')",
                    (tid, BRANCH, number, url)).lastrowid
    return db, cfg, tid, pr, fake, wt


def test_green_draft_is_marked_ready(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    fake.set_pr(1, ci="green")
    watch.tick(db, cfg)
    assert store.list_table(db, "prs")[0]["state"] == "ready"
    assert fake.prs()[0]["draft"] is False


def test_no_ci_is_pending_within_grace(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    fake.set_pr(1, ci="none")
    watch.tick(db, cfg)
    assert store.list_table(db, "prs")[0]["ci"] == "pending"
    assert fake.prs()[0]["draft"] is True                # not marked ready
    assert store.get_task(db, tid)["attention"] is None


def _backdate(db):
    db.execute("UPDATE prs SET head_sha_at='2000-01-01T00:00:00+00:00'")


def _notes(db, tid, part):
    return [r[0] for r in db.execute("SELECT text FROM notes WHERE task_id=?", (tid,)) if part in r[0]]


def test_no_ci_then_green_never_parks(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    fake.set_pr(1, ci="none", draft=False, approvals=1)
    watch.tick(db, cfg)
    assert store.list_table(db, "prs")[0]["ci"] == "pending"
    assert not _notes(db, tid, "no CI") and store.get_task(db, tid)["attention"] is None
    _backdate(db)
    watch.tick(db, cfg)
    watch.tick(db, cfg)
    assert store.get_task(db, tid)["attention"] is None
    assert store.list_table(db, "prs")[0]["state"] == "ready"
    assert len(_notes(db, tid, "no CI")) == 1
    fake.set_pr(1, ci="green")
    watch.tick(db, cfg)
    assert store.list_table(db, "prs")[0]["state"] == "mergeable"
    assert store.get_task(db, tid)["attention"] is None


def test_infra_reruns_once_then_green(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    fake.set_pr(1, ci="infra")
    watch.tick(db, cfg)
    assert not fake.prs()[0].get("reruns") and store.list_table(db, "prs")[0]["ci"] == "pending"
    _backdate(db)
    watch.tick(db, cfg)
    assert len(fake.prs()[0]["reruns"]) == 1 and len(_notes(db, tid, "re-ran")) == 1
    watch.tick(db, cfg)
    watch.tick(db, cfg)
    assert len(fake.prs()[0]["reruns"]) == 1
    assert len(_notes(db, tid, "after a re-run")) == 1
    assert store.get_task(db, tid)["attention"] is None
    fake.set_pr(1, ci="green")
    watch.tick(db, cfg)
    assert fake.prs()[0]["draft"] is False


def test_infra_rerun_error_is_a_note(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    fake.set_pr(1, ci="infra", rerun_error="403 cannot be rerun")
    _backdate(db)
    watch.tick(db, cfg)
    watch.tick(db, cfg)
    assert store.get_task(db, tid)["attention"] is None
    assert len(_notes(db, tid, "re-run failed: 403 cannot be rerun")) == 1
    assert len(fake.prs()[0]["reruns"]) == 1


def test_infra_never_starts_fix_agent(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    fake.set_pr(1, ci="infra")
    _backdate(db)
    watch.tick(db, cfg)
    assert not db.execute("SELECT 1 FROM runs WHERE role='fix_ci'").fetchone()


def test_new_head_resets_rerun(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    fake.set_pr(1, ci="infra")
    _backdate(db)
    watch.tick(db, cfg)
    assert store.list_table(db, "prs")[0]["ci_rerun_at"] is not None
    store.new_head(db, pr, "x")
    assert store.list_table(db, "prs")[0]["ci_rerun_at"] is None


def test_new_platform_sha_is_adopted_and_decided_next_round(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    db.execute("UPDATE prs SET state='mergeable', head_sha='old'")
    fake.set_pr(1, ci="green", draft=False, approvals=1, sha="new")
    watch.tick(db, cfg)
    row = store.list_table(db, "prs")[0]
    assert (row["head_sha"], row["state"], row["ci"]) == ("new", "ready", "green")
    watch.tick(db, cfg)
    assert store.list_table(db, "prs")[0]["state"] == "mergeable"


def test_red_ci_starts_fix_agent_then_pushes(setup, fake_claude, repo):
    db, cfg, tid, pr, fake, wt = setup
    fake.set_pr(1, ci="red", log="AssertionError: boom")
    fake_claude.behave(COMMIT_FIX)
    watch.tick(db, cfg)
    [run] = store.running_runs(db)
    assert (run["role"], run["pr_id"]) == ("fix_ci", pr)
    call = next(c for c in fake_claude.calls() if "--bg" in c["argv"])
    assert call["cwd"] == str(wt.parent) and "AssertionError: boom" in call["argv"][-1]

    watch.tick(db, cfg)                      # still running: no second agent
    assert len([c for c in fake_claude.calls() if "--bg" in c["argv"]]) == 1

    fake_claude.wait_idle()
    fake.set_pr(1, ci="green")               # the push fixed it: no new round
    watch.tick(db, cfg)
    sh("fetch", "-q", cwd=repo)
    assert sh("log", "-1", "--format=%s", f"origin/{BRANCH}", cwd=repo) == "fix"
    row = store.list_table(db, "prs")[0]
    assert row["fix_rounds"] == 1
    assert row["head_sha"] == sh("rev-parse", f"origin/{BRANCH}", cwd=repo)
    assert any(c["argv"][:1] == ["stop"] for c in fake_claude.calls())


def _run(db, tid, sid, role="implement", pr=None, result="done", uuid=True):
    db.execute("INSERT INTO runs (task_id, pr_id, role, session_id, session_uuid, started_at, result) VALUES (?, ?, ?, ?, ?, 'x', ?)",
               (tid, pr, role, sid, sid + "-0000-4000-8000-000000000000" if uuid else None, result))


def test_fix_resumes_the_implement_session_after_claude_rm(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    _run(db, tid, "impl0001")
    fake_claude.transcript("impl0001")          # removed from `claude agents`, the conversation stays
    fake.set_pr(1, ci="red", log="boom")
    fake_claude.behave("sleep 5")
    watch.tick(db, cfg)
    assert _resumed(fake_claude) == "impl0001-0000-4000-8000-000000000000"
    run = db.execute("SELECT session_id, session_uuid FROM runs WHERE role='fix_ci'").fetchone()
    assert run["session_uuid"] == run["session_id"] + "-0000-4000-8000-000000000000"


def test_fix_resumes_implement_session_when_free(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    _run(db, tid, "impl0001")
    fake_claude.add("impl0001")
    fake.set_pr(1, ci="red", log="boom")
    fake_claude.behave("sleep 5")
    watch.tick(db, cfg)
    call = next(c for c in fake_claude.calls() if "--bg" in c["argv"])
    assert call["argv"][call["argv"].index("--resume") + 1] == "impl0001-0000-4000-8000-000000000000"


def _transcript(tmp_path, monkeypatch, tokens):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    d = tmp_path / "projects" / "x"
    d.mkdir(parents=True)
    line = {"type": "assistant", "message": {"usage": {"input_tokens": tokens}}}
    (d / "impl0001-0000-4000-8000-000000000000.jsonl").write_text(json.dumps(line) + "\n")


def test_fix_starts_fresh_when_the_session_context_is_too_big(setup, fake_claude, tmp_path, monkeypatch):
    db, cfg, tid, pr, fake, _ = setup
    _run(db, tid, "impl0001")
    fake_claude.add("impl0001")
    _transcript(tmp_path, monkeypatch, 100_001)
    fake.set_pr(1, ci="red", log="boom")
    fake_claude.behave("sleep 5")
    watch.tick(db, cfg)
    call = next(c for c in fake_claude.calls() if "--bg" in c["argv"])
    assert "--resume" not in call["argv"]
    assert "boom" in call["argv"][-1]


def test_fix_resumes_a_session_at_the_limit(setup, fake_claude, tmp_path, monkeypatch):
    db, cfg, tid, pr, fake, _ = setup
    _run(db, tid, "impl0001")
    fake_claude.add("impl0001")
    _transcript(tmp_path, monkeypatch, 100_000)
    fake.set_pr(1, ci="red", log="boom")
    fake_claude.behave("sleep 5")
    watch.tick(db, cfg)
    assert _resumed(fake_claude) == "impl0001-0000-4000-8000-000000000000"


def _two_sessions(db, tid, pr, fake_claude, listed):
    _run(db, tid, "impl0001")
    _run(db, tid, "fix00001", "fix_ci", pr, "stopped")
    for s in listed:
        fake_claude.transcript(s)
    fake_claude.behave("sleep 5")


def _resumed(fake_claude):
    call = next(c for c in fake_claude.calls() if "--bg" in c["argv"])
    return call["argv"][call["argv"].index("--resume") + 1]


def test_fix_resumes_the_newest_fix_session(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    _two_sessions(db, tid, pr, fake_claude, ["impl0001", "fix00001"])
    fake.set_pr(1, ci="red", log="boom")
    watch.tick(db, cfg)
    assert _resumed(fake_claude) == "fix00001-0000-4000-8000-000000000000"


def test_fix_falls_back_when_the_newer_candidate_has_no_transcript(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    _two_sessions(db, tid, pr, fake_claude, ["impl0001"])
    fake.set_pr(1, ci="red", log="boom")
    watch.tick(db, cfg)
    assert _resumed(fake_claude) == "impl0001-0000-4000-8000-000000000000"


@pytest.mark.parametrize("uuid", [True, False])
def test_fix_starts_fresh_when_the_transcript_is_gone_or_the_uuid_is_unknown(setup, fake_claude, uuid):
    db, cfg, tid, pr, fake, _ = setup
    _run(db, tid, "gone0001", result="stopped", uuid=uuid)
    if not uuid:
        fake_claude.transcript("gone0001")
    fake.set_pr(1, ci="red", log="boom")
    fake_claude.behave("sleep 5")
    watch.tick(db, cfg)
    call = next(c for c in fake_claude.calls() if "--bg" in c["argv"])
    assert "--resume" not in call["argv"] and "boom" in call["argv"][-1]
    assert store.get_task(db, tid)["attention"] is None


def test_fix_rounds_limit_needs_user(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    db.execute("UPDATE prs SET fix_rounds=2")
    fake.set_pr(1, ci="red", log="boom")
    watch.tick(db, cfg)
    assert store.running_runs(db) == []
    assert "fix rounds" in store.get_task(db, tid)["attention"]


def test_approved_green_becomes_mergeable_and_back(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    fake.set_pr(1, ci="green", draft=False, approvals=1)
    watch.tick(db, cfg)
    assert store.list_table(db, "prs")[0]["state"] == "mergeable"
    assert store.get_task(db, tid)["state"] == "mergeable"
    fake.set_pr(1, approvals=0)
    watch.tick(db, cfg)
    assert store.list_table(db, "prs")[0]["state"] == "ready"
    assert store.get_task(db, tid)["state"] == "in_review"


def test_open_threads_block_mergeable(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    fake.set_pr(1, ci="green", draft=False, approvals=1, open_threads=1)
    watch.tick(db, cfg)
    assert store.list_table(db, "prs")[0]["state"] == "ready"


def test_only_tracked_prs_are_watched(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    fake.open_pr("acme/api", "someone-else", "main", "Other", "", draft=False)
    fake.set_pr(2, ci="red", log="x")
    watch.tick(db, cfg)
    assert store.running_runs(db) == []


def test_external_merge_and_close(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    fake.set_pr(1, state="merged")
    watch.tick(db, cfg)
    assert store.list_table(db, "prs")[0]["state"] == "merged"


def test_start_fix_worktree_failure_fails_run_and_sets_attention(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    number, url = fake.open_pr("acme/api", "tq/never-pushed", "main", "Ghost", "x", draft=True)
    ghost = db.execute("INSERT INTO prs (task_id, key, repo, branch, number, url, state) VALUES (?, 'ghost', 'api', 'tq/never-pushed', ?, ?, 'draft')",
                       (tid, number, url)).lastrowid
    fake.set_pr(number, ci="red", log="boom")
    watch.tick(db, cfg)
    runs = [r for r in store.list_table(db, "runs") if r["pr_id"] == ghost]
    assert [r["result"] for r in runs] == ["failed"]
    assert store.get_task(db, tid)["retry_at"]      # retried after the backoff


def test_zombie_fix_run_is_retried_and_gives_back_its_round(setup, fake_claude):
    from tq import daemon
    db, cfg, tid, pr, fake, _ = setup
    db.execute("UPDATE prs SET fix_rounds=1")                 # fix_rounds_per_pr - 1
    store.start_pr_run(db, tid, pr, "fix_ci")                 # spawned, never got a session
    assert store.list_table(db, "prs")[0]["fix_rounds"] == 2
    daemon.recover(db)
    assert store.list_table(db, "prs")[0]["fix_rounds"] == 1
    assert not store.get_task(db, tid)["attention"] and "never got a session" in store.get_task(db, tid)["error"]
    store.update_task(db, tid, retry_at=None)                 # the backoff passes
    fake.set_pr(1, ci="red", log="boom")
    fake_claude.behave("sleep 5")
    watch.tick(db, cfg)
    assert [r["role"] for r in store.running_runs(db)] == ["fix_ci"]


def bg_calls(fake_claude):
    return [c for c in fake_claude.calls() if "--bg" in c["argv"]]


def test_fix_round_counts_at_start(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    fake.set_pr(1, ci="red")
    fake_claude.behave("sleep 5")
    watch.tick(db, cfg)
    assert store.running_runs(db)
    assert store.list_table(db, "prs")[0]["fix_rounds"] == 1


def test_agent_exits_without_done_five_times_then_needs_user(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    cfg["workflow"]["fix_rounds_per_pr"] = 5
    fake.set_pr(1, ci="red")
    fake_claude.behave("true")
    for _ in range(5):
        watch.tick(db, cfg)
        fake_claude.wait_idle()
        watch.tick(db, cfg)                 # idle -> waiting, WAITING attention
        [run] = store.running_runs(db)
        fake_claude.exit(run["session_id"])
        for _ in range(common.MAX_MISSES - 1):   # the last miss comes with the next round's first tick
            watch.tick(db, cfg)
    watch.tick(db, cfg)
    watch.tick(db, cfg)
    assert len(bg_calls(fake_claude)) == 5
    assert [r["result"] for r in store.list_table(db, "runs")] == ["failed"] * 5
    assert "fix rounds" in store.get_task(db, tid)["attention"]


@pytest.mark.parametrize("field,value", [("attention", "x"), ("paused", 1)])
def test_attention_or_paused_task_is_skipped(setup, fake_claude, field, value):
    db, cfg, tid, pr, fake, _ = setup
    db.execute(f"UPDATE tasks SET {field}=? WHERE id=?", (value, tid))
    fake.set_pr(1, ci="red")
    watch.tick(db, cfg)
    assert not store.list_table(db, "runs") and not bg_calls(fake_claude)


@pytest.mark.parametrize("field,value", [("attention", "x"), ("paused", 1)])
def test_merged_pr_is_tracked_despite_attention_or_paused(setup, fake_claude, field, value):
    db, cfg, tid, pr, fake, _ = setup
    db.execute(f"UPDATE tasks SET {field}=? WHERE id=?", (value, tid))
    fake.set_pr(1, state="merged")
    watch.tick(db, cfg)
    assert store.list_table(db, "prs")[0]["state"] == "merged"


def test_closed_pr_is_tracked_despite_attention(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    db.execute("UPDATE tasks SET attention='x' WHERE id=?", (tid,))
    fake.set_pr(1, state="closed")
    watch.tick(db, cfg)
    assert store.list_table(db, "prs")[0]["state"] == "closed"
    assert "closed by hand" in store.get_task(db, tid)["attention"]


def test_attention_task_does_not_become_mergeable(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    db.execute("UPDATE tasks SET attention='x' WHERE id=?", (tid,))
    fake.set_pr(1, ci="green", draft=False, approvals=1)
    watch.tick(db, cfg)
    assert store.list_table(db, "prs")[0]["state"] != "mergeable"
    assert store.get_task(db, tid)["state"] != "mergeable"


@pytest.mark.parametrize("state", ["cancelled", "approved"])
def test_task_not_in_review_is_skipped(setup, fake_claude, state):
    db, cfg, tid, pr, fake, _ = setup
    db.execute("UPDATE tasks SET state=? WHERE id=?", (state, tid))
    fake.set_pr(1, ci="red")
    watch.tick(db, cfg)
    assert not store.list_table(db, "runs")


def test_cancel_stops_watching(setup, fake_claude):
    from tq import actions
    db, cfg, tid, pr, fake, _ = setup
    actions.act(db, cfg, tid, "cancel")
    fake.set_pr(1, ci="red")
    watch.tick(db, cfg)
    assert not store.list_table(db, "runs")
    assert store.list_table(db, "prs")[0]["state"] == "closed"
    assert fake.prs()[0].get("state") != "closed" and not fake.prs()[0].get("closed")


def test_fix_push_demotes_mergeable(setup, fake_claude, repo):
    db, cfg, tid, pr, fake, _ = setup
    fake.set_pr(1, ci="red", log="boom")
    fake_claude.behave(COMMIT_FIX)
    watch.tick(db, cfg)
    fake_claude.wait_idle()
    db.execute("UPDATE prs SET state='mergeable'")
    watch.runs_tick(db, cfg)
    sh("fetch", "-q", cwd=repo)
    row = store.list_table(db, "prs")[0]
    assert (row["state"], row["head_sha"]) == ("ready", sh("rev-parse", f"origin/{BRANCH}", cwd=repo))


def test_fix_run_honours_task_cap(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    cfg["limits"]["max_runs_per_task"] = 1
    db.execute("INSERT INTO runs (task_id, role, session_id, started_at, result) VALUES (?, 'implement', 's1', ?, 'stopped')", (tid, store.now()))
    fake.set_pr(1, ci="red", log="boom")
    watch.tick(db, cfg)
    assert not [r for r in store.list_table(db, "runs") if r["role"] == "fix_ci"]


def test_stale_platform_sha_after_push_is_ignored(setup, fake_claude, repo):
    db, cfg, tid, pr, fake, _ = setup
    real = sh("rev-parse", f"origin/{BRANCH}", cwd=repo)
    db.execute("UPDATE prs SET head_sha=?", (real,))
    fake.set_pr(1, ci="red", sha="old", log="boom")
    watch.tick(db, cfg)
    assert store.list_table(db, "prs")[0]["head_sha"] == real
    assert store.running_runs(db) == []
    assert not [c for c in fake_claude.calls() if "--bg" in c["argv"]]
    fake.set_pr(1, sha=real, ci="green")
    watch.tick(db, cfg)
    assert store.list_table(db, "prs")[0]["state"] == "ready"
    assert fake.prs()[0]["draft"] is False


def _pr_row(db, pr):
    return dict(db.execute("SELECT * FROM prs WHERE id=?", (pr,)).fetchone())


def test_poll_keeps_existing_attention(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    store.update_task(db, tid, attention="x")
    fake.set_pr(1, ci="red")
    watch.poll(db, cfg, _pr_row(db, pr))
    assert store.running_runs(db) == [] and store.list_table(db, "runs") == []
    assert bg_calls(fake_claude) == []
    assert store.get_task(db, tid)["attention"] == "x"


def test_poll_with_attention_still_sees_merge(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    store.update_task(db, tid, attention="x")
    fake.set_pr(1, state="merged")
    watch.poll(db, cfg, _pr_row(db, pr))
    assert store.list_table(db, "prs")[0]["state"] == "merged"


def test_failed_start_stops_other_prs_of_task_in_same_tick(setup, fake_claude):
    db, cfg, tid, pr, fake, _ = setup
    number, url = fake.open_pr("acme/api", "tq/never-pushed", "main", "Ghost", "x", draft=True)
    ghost = db.execute("INSERT INTO prs (task_id, key, repo, branch, number, url, state) VALUES (?, 'ghost', 'api', 'tq/never-pushed', ?, ?, 'draft')",
                       (tid, number, url)).lastrowid
    db.execute("UPDATE prs SET id=100 WHERE id=?", (pr,))
    fake.set_pr(number, ci="red", log="boom")
    fake.set_pr(1, ci="red")
    watch.tick(db, cfg)
    runs = store.list_table(db, "runs")
    assert [(r["pr_id"], r["result"]) for r in runs] == [(ghost, "failed")]
    assert bg_calls(fake_claude) == []
    task = store.get_task(db, tid)
    assert task["retry_at"] and not task["attention"]      # the failed start backs the whole task off
