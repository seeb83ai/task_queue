"""User and agent actions. CLI and web call these; they hold no logic of their own."""
import json
import os
import re
import shlex

import yaml

from tq import agents, config, plan, platforms, recovery, store


MARK = "<!-- tq -->"   # on every tracker comment tq writes, so sync never reads it back as input


class Invalid(ValueError):
    pass


class NotFound(LookupError):
    pass


PRIORITIES = config.PRIORITIES


def add(db, text, *, priority=None, proposed=False, source=None, repo=None, cfg=None, plan_mode=None):
    if priority is not None and priority not in PRIORITIES:
        raise Invalid("priority must be P0..P3")
    if repo and repo not in config.repos(cfg or {}):
        raise Invalid(f"unknown repo {repo}")
    text = text.strip()
    if not text:
        raise Invalid("input is empty")
    if source is None:
        run = run_here(db)
        source = f"agent:{run['id']}" if run else "user"
    state = "proposed" if proposed else "new"
    plan_mode = plan_mode or (cfg or {}).get("workflow", {}).get("plan_mode", "light")
    if "\n" not in text and (found := platforms.resolve(cfg or {}, text)):
        tid = import_ticket(db, cfg or {}, found[0], found[1], source=source, state=state, repo=repo)
        store.update_task(db, tid, plan_mode=plan_mode, **({"priority": priority} if priority else {}))
        return tid
    title = text.splitlines()[0][:120]
    if proposed:
        open_states = tuple(set(store.STATES) - store.TERMINAL)
        dup = db.execute(f"SELECT id FROM tasks WHERE source=? AND title=? AND state IN ({','.join('?' * len(open_states))})",
                         (source, title, *open_states)).fetchone()
        if dup:
            raise Invalid(f"duplicate of open task {dup[0]}")
    return store.add_task(db, title=title, body=text, source=source, priority=priority or config.default_priority(cfg), repo=repo, state=state,
                          plan_mode=plan_mode)


def import_ticket(db, cfg, instance, ref, *, source, state, repo=None, priority=None):
    found = db.execute("SELECT id FROM tasks WHERE instance=? AND ext_ref=?", (instance, ref)).fetchone()
    if found:
        raise Invalid(f"{ref} already imported as task {found[0]}")
    tracker = platforms.get(cfg, instance)
    try:
        t = tracker.fetch(ref)
    except LookupError as e:
        raise NotFound(str(e)) from e
    gated = strangers = False
    if state == "new" and source != "user":   # trusted_authors may call the platform: only when needed
        trusted = platforms.trusted_authors(cfg["instances"][instance], tracker)
        strangers = [e for e in t.editors if e not in trusted]
        gated = t.author not in trusted or bool(strangers)
    if gated:   # only the user's own `tq add <ref>` may start the plan agent on a stranger's ticket
        state = "proposed"
    attention = None
    if repo is None and hasattr(tracker, "repo_for"):
        repo = tracker.repo_for(ref)
        if repo is None:
            attention = f"no repo for {ref.split('-')[0]}: add it to project_repos of instance {instance}"
    tid = store.add_task(db, title=t.title, body=t.body, source=source, state=state, repo=repo, attention=attention,
                         priority=t.priority or priority or config.default_priority(cfg), tracker_priority=t.priority, instance=instance, ext_ref=ref, content_hash=t.content_hash,
                         refreshed_state=state,
                         kind="epic" if t.is_epic else "task")
    if gated:
        note(db, f"imported as proposed: author {t.author} is not a trusted author" if t.author not in trusted
             else f"imported as proposed: ticket edited by untrusted {', '.join(e or 'unknown' for e in strangers)}",
             task_id=tid)
    link(db, cfg, store.get_task(db, tid), t)
    return tid


def find(db, instance, ref):
    row = db.execute("SELECT id FROM tasks WHERE instance=? AND ext_ref=?", (instance, ref)).fetchone()
    return row[0] if row else None


def link(db, cfg, task, t):
    """Import children (same state as the parent) and blockers (inbox); add deps; emit `blocked`."""
    for child in t.children:
        if not find(db, task["instance"], child):
            cid = import_ticket(db, cfg, task["instance"], child, source=f"child:{task['id']}",
                                state=task["state"] if task["state"] in ("new", "proposed") else "new", repo=task["repo"])
            store.update_task(db, cid, parent_id=task["id"])
    for ref in t.blocked_by:
        bid = find(db, task["instance"], ref)
        if bid is None:
            try:
                bid = import_ticket(db, cfg, task["instance"], ref, source=f"dependency:{task['id']}", state="proposed")
            except (NotFound, Invalid) as e:
                note(db, f"blocked by {ref}, which could not be imported: {e}", task_id=task["id"])
                continue
        if db.execute("INSERT OR IGNORE INTO deps (task_id, blocked_by_id) VALUES (?, ?)", (task["id"], bid)).rowcount \
                and store.get_task(db, bid)["state"] != "done":
            try:
                platforms.get(cfg, task["instance"]).emit(task["ext_ref"], "blocked")
            except Exception as e:  # noqa: BLE001 – tracker events are cosmetic
                store.update_task(db, task["id"], error=f"tracker event blocked: {e}"[:500])


def run_here(db):
    """The run of this agent shell, else None. Every Claude Code shell has CLAUDE_CODE_SESSION_ID; its first
    8 characters are the short id tq stores in runs.session_id. The newest run wins, in case a fix run that
    resumes an earlier session shares its id."""
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")[:8]
    if not sid:
        return None
    return db.execute("SELECT * FROM runs WHERE session_id=? ORDER BY id DESC LIMIT 1", (sid,)).fetchone()


def current_run(db):
    run = run_here(db)
    if not run:
        raise Invalid("not in a tq session: CLAUDE_CODE_SESSION_ID matches no run; "
                      "agent commands only work inside a tq session")
    return run


def submit_plan(db, cfg, text):
    """Agent: validate and store the plan of the current run's task."""
    run = current_run(db)
    task = store.get_task(db, run["task_id"])
    if task["state"] != "planning":
        raise Invalid(f"task {task['id']} is {task['state']}, not planning")
    try:
        plan.parse(text, set(config.repos(cfg)))
    except plan.PlanError as e:
        raise Invalid("plan is invalid:\n" + "\n".join(f"- {p}" for p in e.problems)) from e
    try:
        with store.tx(db):
            store.transition(db, task["id"], "planned")
            store.update_task(db, task["id"], plan_md=text, attention=None)
            store.update_run(db, run["id"], result="done")
    except store.InvalidTransition as e:
        raise Invalid(str(e)) from e


def done(db):
    """Agent: the current run finished its job."""
    run = current_run(db)
    if run["result"] != "running":
        raise Invalid(f"run {run['id']} is {run['result']}")
    store.update_run(db, run["id"], result="done")


VERDICTS = ("retry", "decision", "env_sandbox", "env_auth", "env_token", "env_network")


def diagnose(db, verdict, text):
    """Agent (triage run): say what a task with used-up retries needs. retry: one more round of tries (no second
    triage until `tq retry`); env_*: hold new starts; decision: the user acts."""
    run = current_run(db)
    if run["role"] != "triage" or run["result"] != "running":
        raise Invalid("tq diagnose only works in a running triage session")
    if verdict not in VERDICTS:
        raise Invalid(f"verdict must be one of: {', '.join(VERDICTS)}")
    if not text.strip():
        raise Invalid("say what the task needs: the text is empty")
    with store.tx(db):
        note(db, f"triage {verdict}: {text}")
        if verdict == "decision":
            store.update_task(db, run["task_id"], attention=f"needs you: {text}"[:500])
        else:
            if verdict.startswith("env_"):
                recovery.hold(db, verdict, text)
            store.update_task(db, run["task_id"], attention=None, cause=None, attempts=0, error=None,
                              retry_at=store.now() if verdict == "retry" else None)
        store.update_run(db, run["id"], result="done")


def reply(db, comment_id, text):
    """Agent: queue a reply to a PR comment; the service posts it (agents hold no tokens)."""
    run = current_run(db)
    if not run["pr_id"]:
        raise Invalid("tq pr reply only works in a PR fix session")
    if comment_id not in json.loads(run["comment_ids"] or "[]"):
        raise Invalid(f"comment {comment_id!r} is not one of the comments given to this run")
    db.execute("INSERT INTO replies (pr_id, run_id, comment_id, text) VALUES (?,?,?,?)",
               (run["pr_id"], run["id"], comment_id, text))


def note(db, text, task_id=None, untrusted=False):
    """untrusted: shown to the user, never given to agents (common.notes skips it)."""
    run = None if task_id else current_run(db)
    db.execute("INSERT INTO notes (task_id, run_id, text, created_at, untrusted) VALUES (?,?,?,?,?)",
               (task_id or run["task_id"], run and run["id"], text, store.now(), int(untrusted)))


def details(db, task_id):
    task = store.get_task(db, task_id)
    if not task:
        raise NotFound(f"task {task_id} not found")
    rows = lambda sql: [dict(r) for r in db.execute(sql, (task_id,))]  # noqa: E731
    return task | {"notes": rows("SELECT * FROM notes WHERE task_id=? ORDER BY id"),
                   "prs": rows("SELECT * FROM prs WHERE task_id=? ORDER BY id"),
                   "runs": rows("SELECT * FROM runs WHERE task_id=? ORDER BY id"),
                   "deps": rows("SELECT * FROM deps WHERE task_id=? AND dropped=0")}


def approve(db, cfg, task_id):
    """Claim (rows in `approving`), create tickets outside any transaction, then finish. SPEC §5.
    A failure keeps the task in `approving` with `error`; approving it again resumes."""
    # ponytail: a crash (kill) here leaves the task in `approving` with error NULL: stuck, and it blocks
    # imports on its instance; `tq cancel` is the escape. Add a heartbeat if crashes get common.
    db.execute("BEGIN IMMEDIATE")
    try:
        task = store.get_task(db, task_id)    # re-read under the lock: this is the claim
        if task["state"] != "planned" and not (task["state"] == "approving" and task["error"]):
            raise Invalid(f"task {task_id} is {task['state']}, not planned")
        p = plan.parse(task["plan_md"], set(config.repos(cfg)))
        first_repo = next((x["repo"] for x in p.prs + [pr for s in p.subtasks for pr in s.get("prs") or []]),
                          task["repo"])
        if task["state"] == "planned":
            claim_approval(db, task, p, task["instance"] or platforms.instance_for_repo(cfg, first_repo))
        else:
            store.update_task(db, task_id, error=None)     # resume
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    try:
        deps = create_tickets(db, cfg, store.get_task(db, task_id), p, platforms.project_of(cfg, first_repo))
        db.execute("BEGIN IMMEDIATE")
        try:
            db.executemany("INSERT OR IGNORE INTO deps (task_id, blocked_by_id) VALUES (?, ?)", deps)
            store.transition(db, task_id, "approved")
            for (sid,) in db.execute("SELECT id FROM tasks WHERE parent_id=? AND source=? AND state='approving'",
                                     (task_id, f"plan:{task_id}")).fetchall():
                store.transition(db, sid, "approved")
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
    except Exception as e:
        store.update_task(db, task_id, error=f"approve failed: {e}"[:500])
        raise


def claim_approval(db, task, p, instance):
    """Inside the claim transaction: `approving` task, PR rows, subtask rows without tickets, sibling deps."""
    store.transition(db, task["id"], "approving")
    store.update_task(db, task["id"], instance=instance, error=None)   # error marks a failed approval (resume)
    add_prs(db, task["id"], p.prs)
    ids = {}
    for s in p.subtasks:
        body = p.sections[f"Subtask {s['key']}"]
        sub_plan = f"---\n{yaml.safe_dump({'prs': s.get('prs') or []}, sort_keys=False)}---\n" \
                   f"## Spec\n{p.sections.get('Spec', '')}\n\n## Subtask {s['key']}\n{body}\n"
        ids[s["key"]] = store.add_task(db, title=s["title"], body=body, source=f"plan:{task['id']}", state="approving",
                                       parent_id=task["id"], instance=instance, priority=task["priority"],
                                       plan_md=sub_plan)
        add_prs(db, ids[s["key"]], s.get("prs") or [])
    for s in p.subtasks:
        for b in s.get("blocked_by") or []:
            if b in ids:
                db.execute("INSERT INTO deps (task_id, blocked_by_id) VALUES (?, ?)", (ids[s["key"]], ids[b]))


def create_tickets(db, cfg, task, p, project):
    """No transaction: each ref is written (autocommit) right after its ticket exists.
    Returns the deps on external blockers, which may be imported here."""
    # ponytail: a crash between create() and the ref write leaves one orphan ticket.
    tracker = platforms.get(cfg, task["instance"])
    ref = task["ext_ref"]
    if not ref:
        ref = tracker.create(task["title"], task["body"], parent=None, project=project)
        store.update_task(db, task["id"], ext_ref=ref)
    # subtask rows are inserted in plan order, so they zip with p.subtasks
    rows = db.execute("SELECT * FROM tasks WHERE parent_id=? AND source=? ORDER BY id",
                      (task["id"], f"plan:{task['id']}")).fetchall()
    deps = []
    for s, row in zip(p.subtasks, rows):
        if row["state"] == "approving" and not row["ext_ref"]:
            store.update_task(db, row["id"], ext_ref=tracker.create(row["title"], row["body"], parent=ref,
                                                                    project=project))
        for b in s.get("blocked_by") or []:
            if any(b == x["key"] for x in p.subtasks):
                continue
            blocker = (db.execute("SELECT id FROM tasks WHERE ext_ref=?", (b,)).fetchone() or [None])[0]
            if not blocker and (found := platforms.resolve(cfg, b)):
                try:
                    blocker = import_ticket(db, cfg, *found, source=f"dependency:{row['id']}", state="proposed")
                except (NotFound, Invalid):
                    pass
            if blocker:
                deps.append((row["id"], blocker))
            else:
                note(db, f"blocked by {b}, which could not be imported", task_id=row["id"])
    # ponytail: on a resume the plan comment can be posted twice
    tracker.comment(ref, f"{MARK}\nPlan approved:\n\n" + task["plan_md"])
    return deps


def add_prs(db, task_id, prs):
    for pr in prs:
        db.execute("INSERT INTO prs (task_id, key, repo, depends_on) VALUES (?,?,?,?)",
                   (task_id, pr["key"], pr["repo"], json.dumps(pr.get("depends_on") or [])))


def replan(db, task_id, reason=None):
    if store.get_task(db, task_id)["state"] != "planned":
        raise Invalid(f"task {task_id} is not planned")
    store.transition(db, task_id, "new")
    note(db, f"replan requested: {reason or 'no reason given'}", task_id=task_id)


def pause(db):
    store.set_meta(db, "paused", "1")


def resume(db):
    store.set_meta(db, "paused", None)


def cancel(db, task_id, reason="cancelled by the user"):
    """Stop running agents and cancel. PRs are marked closed in tq; the merge step closes them on the platform and removes worktrees and branches."""
    with store.tx(db):
        store.transition(db, task_id, "cancelled")   # guard first: a lost race changes nothing
        runs = db.execute("SELECT * FROM runs WHERE task_id=? AND result IN ('running','rate_limited')",
                          (task_id,)).fetchall()
        for run in runs:
            store.update_run(db, run["id"], result="stopped")
        open_prs = [r[0] for r in db.execute("SELECT url FROM prs WHERE task_id=? AND state IN ('draft','ready','mergeable')",
                                             (task_id,))]
        db.execute("UPDATE prs SET state='closed' WHERE task_id=? AND state IN ('draft','ready','mergeable')", (task_id,))
        store.update_task(db, task_id, attention=None,
                          error=reason + (f"; PRs still open: {', '.join(open_prs)}" if open_prs else ""))
        for (sid,) in db.execute("SELECT id FROM tasks WHERE parent_id=? AND source=? AND state='approving'",
                                 (task_id, f"plan:{task_id}")).fetchall():   # subtasks of an unfinished approval
            store.transition(db, sid, "cancelled")
    for run in runs:   # only after we won
        if run["session_id"]:
            agents.stop(run["session_id"])


def unblock(db, task_id):
    """Drop every dependency on a dead blocker. The rows stay (dropped=1): sync re-inserts missing ones."""
    dead = [r[0] for r in db.execute(f"""SELECT d.blocked_by_id FROM deps d JOIN tasks b ON b.id=d.blocked_by_id
        WHERE d.task_id=? AND d.dropped=0 AND b.state IN ({",".join("?" * len(store.DEAD))})""",
                                     (task_id, *store.DEAD))]
    if not dead:
        raise Invalid(f"task {task_id} has no cancelled, rejected or failed blocker")
    db.execute(f"UPDATE deps SET dropped=1 WHERE task_id=? AND blocked_by_id IN ({",".join("?" * len(dead))})",
               (task_id, *dead))
    if (store.get_task(db, task_id)["attention"] or "").startswith(store.BLOCKER):
        store.update_task(db, task_id, attention=None)
    note(db, f"dependency on task(s) {", ".join(map(str, dead))} dropped by the user", task_id=task_id)


def retry(db, task_id):
    """Clear what stops the steps from picking the task up again."""
    keep = store.get_task(db, task_id)["state"] == "approving"   # error marks a failed approval: approve resumes it
    store.update_task(db, task_id, attention=None, cause=None, attempts=0, retry_at=None, **({} if keep else {"error": None}))
    db.execute("UPDATE prs SET fix_rounds=0 WHERE task_id=?", (task_id,))
    db.execute("DELETE FROM failures WHERE task_id=?", (task_id,))
    db.execute("UPDATE tasks SET run_floor=(SELECT COALESCE(MAX(id), 0) FROM runs WHERE task_id=?) WHERE id=?",
               (task_id, task_id))


INBOX = {"accept": "new", "reject": "rejected"}
ACTIONS = [*INBOX, "approve", "replan", "pause", "resume", "cancel", "retry", "unblock", "priority"]


def act(db, cfg, task_id, action, **params):
    if action not in ACTIONS:
        raise Invalid(f"unknown action {action}")
    task = store.get_task(db, task_id)
    if not task:
        raise NotFound(f"task {task_id} not found")
    try:
        if action in INBOX:
            if task["state"] != "proposed":
                raise Invalid(f"task {task_id} is not in the inbox")
            store.transition(db, task_id, INBOX[action])
        elif action == "approve":
            approve(db, cfg, task_id)
        elif action == "replan":
            replan(db, task_id, params.get("reason"))
        elif action in ("pause", "resume"):
            store.update_task(db, task_id, paused=int(action == "pause"))
        elif action == "cancel":
            cancel(db, task_id)
        elif action == "retry":
            retry(db, task_id)
        elif action == "unblock":
            unblock(db, task_id)
        elif action == "priority":
            if params.get("priority") not in PRIORITIES:
                raise Invalid("priority must be P0..P3")
            store.update_task(db, task_id, priority=params["priority"])
    except (store.InvalidTransition, plan.PlanError) as e:
        raise Invalid(str(e)) from e


CHECKS_SCHEMA = {"type": "object", "properties": {"checks": {"type": "array", "items": {"type": "string"}}},
                 "required": ["checks"]}


# ponytail: allowlisted runners can still fetch and run code (`uv run X`, `npm exec`);
# the flag is advisory, the confirmation is the guard.
RUNNERS = frozenset("""make just task pytest tox nox ruff mypy pyright pyflakes flake8 black isort pylint uv poetry
    pdm hatch npm pnpm yarn bun eslint prettier tsc jest vitest composer phpunit phpstan psalm php-cs-fixer phpcs
    rector go golangci-lint cargo mvn gradle gradlew dotnet bundle rake rspec rubocop""".split())


def flag_check(cmd):
    """Return why a proposed check command looks unsafe, or None."""
    if not cmd.isprintable():
        return "contains control characters"
    if re.search(r"`|\$\(|<\(|>\(", cmd):
        return "contains command substitution"
    for seg in re.split(r"[;&|\n]", cmd):
        try:
            words = shlex.split(seg)
        except ValueError:
            return "cannot parse"
        while words and re.fullmatch(r"[A-Za-z_]\w*=.*", words[0]):
            words.pop(0)
        if words and os.path.basename(words[0]) not in RUNNERS:
            return "not a known check runner"
    return None


def propose_checks(cfg, path):
    """Ask a one-off read-only agent for the repo's check commands."""
    from importlib.resources import files
    model, effort = config.model(cfg, "repo_setup")
    prompt = (files("tq") / "prompts" / "repo_setup.md").read_text()
    return agents.ask(cfg, cwd=path, prompt=prompt, schema=CHECKS_SCHEMA, model=model, effort=effort)["checks"]


def repo_add(cfg, path, confirm_checks=None):
    """Detect instance, project and default branch of a local clone; append it to repos.yaml.
    confirm_checks(path) may return a list of check commands to store."""
    from pathlib import Path

    from tq import git
    path = Path(path).expanduser().resolve()
    try:
        remote = git.run("remote", "get-url", "origin", cwd=path)
        head = git.run("symbolic-ref", "--short", "refs/remotes/origin/HEAD", cwd=path)
    except (git.GitError, FileNotFoundError, NotADirectoryError) as e:
        raise Invalid(f"{path}: not a git clone with origin/HEAD ({e}); try `git remote set-head origin -a`") from e
    if any(r["name"] == path.name or str(Path(r["path"]).expanduser()) == str(path) for r in cfg.get("repos") or []):
        raise Invalid(f"repo {path.name} is already configured")
    instance, project = platforms.match_remote(cfg, remote)
    entry = {"name": path.name, "path": str(path), "instance": instance, "project": project,
             "default_branch": head.removeprefix("origin/")}
    checks = confirm_checks(path) if confirm_checks else None
    if checks:
        entry["checks"] = checks
    entries = (yaml.safe_load(config.repos_file().read_text()) or []) if config.repos_file().exists() else []
    config.repos_file().parent.mkdir(parents=True, exist_ok=True)
    config.repos_file().write_text(yaml.safe_dump(entries + [entry], sort_keys=False))
    return entry
