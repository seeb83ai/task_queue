"""Sync: import tickets from tracker filters and apply external ticket changes (CONCEPT §5.0)."""
import contextlib
import logging

from tq import actions, platforms, store
from tq.steps import plan, watch
from tq.steps import common
from tq.steps.common import guarded, untrusted

log = logging.getLogger("tq")
CLAIMED = ("implementing", "in_review", "mergeable")
REASSIGN_CAP = 3  # ponytail: fixed; make it config if a team really reassigns >3 tasks at once
LOOKS_REASSIGNED = "ticket looks reassigned"
APPROVED = ("approved", *CLAIMED)



def cancel(db, task, reason):
    with contextlib.suppress(store.InvalidTransition):   # lost race: already finished
        actions.cancel(db, task["id"], reason)


def merged_now(db, cfg, task):
    """Poll the task's open PRs first: sync can see the closed ticket before watch sees the merge."""
    for pr in db.execute(f"SELECT * FROM prs WHERE task_id=? AND state IN {watch.ACTIVE} AND number IS NOT NULL",
                         (task["id"],)).fetchall():
        try:
            watch.poll(db, cfg, dict(pr))
        except Exception as e:  # noqa: BLE001 – an unreachable PR must not keep a closed ticket alive
            log.warning("poll of PR %s failed: %s", pr["url"], e)
    return db.execute("SELECT 1 FROM prs WHERE task_id=? AND state='merged'", (task["id"],)).fetchone() is not None


def changed(db, cfg, task, t, trusted):
    """Title or description changed in the tracker."""
    strangers = [e for e in t.editors if e not in trusted]
    if strangers:
        who = ", ".join(e or "unknown" for e in strangers)
        actions.note(db, f"ticket edited by untrusted {who} (not given to agents), new text:\n{t.title}\n\n{t.body}",
                     task_id=task["id"], untrusted=True)
        store.update_task(db, task["id"], attention=f"ticket edited by untrusted {who}: new text not used (see notes); "
                          "edit the ticket yourself to take it over, or retry to ignore")
        return
    if task["state"] in APPROVED:
        actions.note(db, f"ticket changed after approval, new text:\n{untrusted(f'{t.title}\n\n{t.body}')}",
                     task_id=task["id"])
        store.update_task(db, task["id"], attention="ticket changed after approval: replan or ignore (see notes)")
        return
    store.update_task(db, task["id"], title=t.title, body=t.body)
    if task["state"] == "planned":
        actions.note(db, "ticket changed after planning; replanning", task_id=task["id"])
        store.transition(db, task["id"], "new")
    elif task["state"] == "planning":
        for run in store.running_runs(db, "plan"):
            if run["task_id"] == task["id"] and run["session_id"]:
                plan.resume(db, cfg, run, f"The ticket changed. New text:\n\n{untrusted(f'{t.title}\n\n{t.body}')}\n\nAdapt the plan.")


def refresh(db, cfg, task):
    tracker = platforms.get(cfg, task["instance"])
    try:
        t = tracker.fetch(task["ext_ref"])
    except LookupError:
        return cancel(db, task, "ticket deleted")
    if t.closed:
        if merged_now(db, cfg, task):   # the merge closed the ticket ("Closes #1"); the merge step completes it
            return
        return cancel(db, task, "ticket closed")
    me = tracker.me()
    trusted = platforms.trusted_authors(cfg["instances"][task["instance"]], tracker, me)
    mine = tracker.owner() if hasattr(tracker, "owner") else me   # ponytail: only GitHub assigns a fixed login
    foreign = t.assignee if mine and t.assignee and t.assignee.lower() != mine.lower() and task["state"] in CLAIMED else None
    if foreign and foreign == task["reassigned_to"]:
        return foreign   # confirmed at two consecutive syncs; tick applies the cap
    if foreign != task["reassigned_to"]:
        fields = {"reassigned_to": foreign}
        if foreign is None and (task["attention"] or "").startswith(LOOKS_REASSIGNED):
            fields["attention"] = None
        store.update_task(db, task["id"], **fields)
    for c in t.comments:
        if actions.MARK in c["body"]:
            continue
        prefix = f"ticket comment {c['id']} "
        if not db.execute("SELECT 1 FROM notes WHERE task_id=? AND text LIKE ?", (task["id"], prefix + "%")).fetchone():
            who = c.get("name") or c["author"] or "someone"
            if c["author"] in trusted:
                actions.note(db, f"{prefix}by {who}: {c['body']}", task_id=task["id"])
            else:
                actions.note(db, f"{prefix}by {who} (untrusted, not given to agents): {c['body']}",
                             task_id=task["id"], untrusted=True)
    actions.link(db, cfg, task, t)
    if t.priority != task["tracker_priority"]:   # only a tracker change overrides a manual priority
        store.update_task(db, task["id"], tracker_priority=t.priority, **({"priority": t.priority} if t.priority else {}))
    if t.content_hash != task["content_hash"]:
        if (t.title, t.body) != (task["title"], task["body"]):
            changed(db, cfg, task, t, trusted)
        store.update_task(db, task["id"], content_hash=t.content_hash)
    store.update_task(db, task["id"], refreshed_state=task["state"])


def tick(db, cfg):
    for name, inst in (cfg.get("instances") or {}).items():
        if inst.get("type") not in platforms.REGISTRY:
            continue
        try:
            refs = platforms.get(cfg, name).search()
        except Exception as e:  # noqa: BLE001 – one broken tracker must not stop the others
            log.warning("search on %s failed: %s", name, e)
            continue
        # an approval creates tickets whose refs are not written yet; search() ran first, so a later one is not in refs
        if db.execute("SELECT 1 FROM tasks WHERE instance=? AND state='approving' AND error IS NULL "
                      "AND source NOT LIKE 'plan:%'",
                      (name,)).fetchone():
            continue
        for ref in refs:
            if not db.execute("SELECT 1 FROM tasks WHERE instance=? AND ext_ref=?", (name, ref)).fetchone():
                try:
                    actions.import_ticket(db, cfg, name, ref, source=f"import:{name}", state="new")
                except Exception as e:  # noqa: BLE001 – one broken ticket must not stop the others; no task yet
                    log.warning("import of %s on %s failed: %s", ref, name, e)
    common.update_epics(db, cfg)
    open_states = tuple(set(store.STATES) - store.TERMINAL - {"approving"})   # link() would import its new subtickets
    confirmed = []
    # fetch a ticket once per state the task enters, not every tick; a suspected reassignment needs a second look
    for task in db.execute(f"SELECT * FROM tasks WHERE ext_ref IS NOT NULL AND state IN {open_states} "
                           "AND (refreshed_state IS NOT state OR reassigned_to IS NOT NULL)").fetchall():
        who = guarded(db, cfg, "refresh", task["id"], task["id"], refresh, db, cfg, dict(task))
        if who:
            confirmed.append((dict(task), who))
    if len(confirmed) <= REASSIGN_CAP:
        for task, who in confirmed:
            guarded(db, cfg, "reassign", task["id"], task["id"], cancel, db, task, f"ticket reassigned to {who}")
        return
    log.warning("%d tasks look reassigned at once: none cancelled", len(confirmed))
    for task, who in confirmed:
        text = f"{LOOKS_REASSIGNED} to {who}, but {len(confirmed)} tasks at once: check the tracker user config, then cancel or clear"
        current = store.get_task(db, task["id"])["attention"]
        if current != text and (not current or current.startswith(LOOKS_REASSIGNED)):   # keep a foreign attention
            store.update_task(db, task["id"], attention=text)
