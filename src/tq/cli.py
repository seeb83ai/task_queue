"""`tq` command line. No logic of its own: it calls store / web."""
import argparse
import json
import sys

from tq import actions, config, platforms, store

EXIT_OK, EXIT_INVALID, EXIT_NOT_FOUND = 0, 1, 2

# Everything else is a user command and exits 1 in agent context (new commands are denied by default).
AGENT_CMDS = {"done", "note", "plan", "pr", "add", "list", "show", "diagnose"}
AGENT_HELP = "tq done, tq note, tq plan submit, tq pr reply, tq add --proposed, tq list, tq show, tq repo list, tq diagnose"


def agent_may_run(args):
    return args.cmd in AGENT_CMDS or (args.cmd == "repo" and args.repo_cmd == "list")


def parser():
    p = argparse.ArgumentParser(prog="tq")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create config (if missing) and DB")
    sub.add_parser("serve", help="run the daemon and dashboard")
    sub.add_parser("dashboard", help="print the dashboard login link")
    sub.add_parser("install-service", help="write a systemd user unit for autostart")
    a = sub.add_parser("add", help="add an idea or ticket")
    a.add_argument("input")
    a.add_argument("--priority", choices=["P0", "P1", "P2", "P3"])
    a.add_argument("--repo", help="target repo name")
    a.add_argument("--plan", choices=["full", "light", "none"], help="planning depth (default: workflow.plan_mode)")
    a.add_argument("--proposed", action="store_true", help="put into the inbox")
    a.add_argument("--source", help="who proposes it, e.g. producer:deps")
    for name in actions.ACTIONS:
        sp = sub.add_parser(name)
        sp.add_argument("id", type=int, nargs="?" if name in ("pause", "resume") else None,
                        help="task id" + (" (omit for all: no new agent sessions)" if name in ("pause", "resume") else ""))
        if name == "replan":
            sp.add_argument("--reason")
        if name == "priority":
            sp.add_argument("priority", choices=["P0", "P1", "P2", "P3"])
    sub.add_parser("note", help="agent: add a note to the current task").add_argument("text")
    sub.add_parser("done", help="agent: the current run finished its job")
    dg = sub.add_parser("diagnose", help="agent (triage): say what a stuck task needs")
    dg.add_argument("verdict", choices=actions.VERDICTS)
    dg.add_argument("text")
    pl = sub.add_parser("plan", help="agent: plan commands").add_subparsers(dest="plan_cmd", required=True)
    pl.add_parser("submit", help="validate and submit the plan file").add_argument("file")
    pr = sub.add_parser("pr", help="agent: PR commands").add_subparsers(dest="pr_cmd", required=True)
    rr = pr.add_parser("reply", help="reply to a review comment")
    rr.add_argument("comment_id")
    rr.add_argument("text")
    rp = sub.add_parser("repo", help="manage repos").add_subparsers(dest="repo_cmd", required=True)
    ra = rp.add_parser("add", help="add a local clone")
    ra.add_argument("path")
    ra.add_argument("--no-agent", action="store_true", help="skip proposing check commands with an agent")
    ra.add_argument("--yes", action="store_true", help="accept the proposed checks without asking (needs --trust-checks)")
    ra.add_argument("--trust-checks", action="store_true",
                    help="with --yes: store the proposed checks that pass the runner allowlist")
    rp.add_parser("list")
    ls = sub.add_parser("list")
    ls.add_argument("--state")
    ls.add_argument("--json", action="store_true")
    sh = sub.add_parser("show")
    sh.add_argument("id", type=int)
    sh.add_argument("--json", action="store_true")
    return p


def dashboard_addr(cfg):
    svc = cfg.get("service", {}).get("dashboard", {})
    return svc.get("host", "127.0.0.1"), svc.get("port", 7878)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        cfg = config.load()
    except config.ConfigError as e:
        print(e, file=sys.stderr)
        return EXIT_INVALID
    db = store.connect(config.db_path(cfg))   # the gate needs it: agent context = this shell's session id names a run
    run = actions.run_here(db)
    if run and not agent_may_run(args):
        name = "tq repo add" if args.cmd == "repo" else f"tq {args.cmd}"
        print(f"{name} is a user command; agents may only use: {AGENT_HELP}\n"
              f"Typed with ! in a Claude session? That shell shares the agent's session id; "
              f"run {name} in a terminal outside the session.", file=sys.stderr)
        return EXIT_INVALID
    if args.cmd == "init":
        p = config.path()
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(config.EXAMPLE.read_text())
        print(f"config: {p}\ndb: {config.db_path(cfg)}")
        print(f"once: run `claude` in {config.worktrees(cfg)} and accept the trust prompt (agents work there)")
        config.worktrees(cfg).mkdir(parents=True, exist_ok=True)
        return EXIT_OK
    if args.cmd == "install-service":
        return install_service()
    if args.cmd == "dashboard":
        from tq import web
        host, port = dashboard_addr(cfg)
        print(f"http://{f'[{host}]' if ':' in host else host}:{port}/?key={web.token(db)}")
        return EXIT_OK
    if args.cmd == "serve":
        from tq import agents, daemon, recovery, web
        from tq.steps import implement
        if reason := implement.probe_sandbox(cfg):
            print(f"repo checks need bubblewrap: {reason}. Install bubblewrap or set workflow.check_sandbox: false "
                  "(only when tq already runs isolated)", file=sys.stderr)
            return EXIT_INVALID
        if reason := agents.isolation_error(cfg):
            print(reason, file=sys.stderr)
            return EXIT_INVALID
        db_path = config.db_path(cfg)
        held = daemon.lock(db_path)  # keep open: daemon.run never returns, the OS frees the lock on exit
        if held is None:
            print(f"tq serve already runs for {db_path} (lock {db_path}.lock)", file=sys.stderr)
            return EXIT_INVALID
        recovery.clear_hold(db)   # a restart is the fix for a missing token; a still broken environment sets it again
        if reason := agents.probe_sandbox(cfg, db_path, config.path()):   # runtime problem: hold starts, do not exit
            recovery.hold(db, recovery.classify(reason) or "env_sandbox", reason)
            print(f"agents cannot run Bash in Claude's sandbox: {reason}\n"
                  "New agent starts wait; tq checks again every minute (see `tq dashboard`).", file=sys.stderr)
        host, port = dashboard_addr(cfg)
        try:
            web.start(db_path, host, port, cfg)
        except ValueError as e:
            print(e, file=sys.stderr)
            return EXIT_INVALID
        print(f"dashboard: http://{host}:{port} (login link: tq dashboard)")
        daemon.run(db_path, cfg)
        return EXIT_OK

    try:
        return command(db, cfg, args, agent=bool(run))
    except (actions.Invalid, platforms.PlatformError) as e:
        print(e, file=sys.stderr)
        return EXIT_INVALID
    except actions.NotFound as e:
        print(e, file=sys.stderr)
        return EXIT_NOT_FOUND


def confirm_checks(cfg, path, yes):
    print("asking an agent for the check commands ...")
    try:
        checks = actions.propose_checks(cfg, path)
    except Exception as e:  # noqa: BLE001 – the repo is still added, just without checks
        print(f"could not propose checks: {e}", file=sys.stderr)
        return None
    esc = {c: c.encode("unicode_escape").decode() for c in checks or []}
    flags = {c: actions.flag_check(c) for c in esc}
    print("proposed checks:")
    for c, e in esc.items():
        print(f"  ! {e}   (flagged: {flags[c]})" if flags[c] else f"    {e}")
    if not esc:
        print("    (none)")
    if yes:  # --trust-checks is enforced in command()
        for c in esc:
            if flags[c]:
                print(f"dropped flagged check: {esc[c]}", file=sys.stderr)
        return [c for c in esc if not flags[c]]
    try:
        answer = input("use these checks? [y]es / [N]o / [e]dit: ").strip().lower()
    except EOFError:
        return None
    if answer.startswith("e"):
        print("one command per line, empty line to finish:")
        lines = []
        try:
            while line := input("> ").strip():
                lines.append(line)
        except EOFError:
            pass
        return lines
    return checks if answer.startswith("y") else None


UNIT = """[Unit]
Description=tq task queue service
After=network-online.target

[Service]
ExecStart={exe} serve
EnvironmentFile=-%h/.config/tq/env
Environment=TQ_CONFIG={config}
Environment=PATH={path}
# keep Claude's background daemon and agents alive when tq stops or restarts
KillMode=process
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
"""


def install_service():
    import os
    import shutil
    from pathlib import Path
    exe = shutil.which("tq") or str(Path(sys.argv[0]).resolve())
    unit = Path.home() / ".config/systemd/user/tq.service"
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(UNIT.format(exe=exe, config=config.path(), path=os.environ.get("PATH", "")))
    print(f"wrote {unit}\n"
          "tokens: put lines like GITHUB_TOKEN=... into ~/.config/tq/env (chmod 600)\n"
          "enable: systemctl --user daemon-reload && systemctl --user enable --now tq\n"
          "start at boot without login: loginctl enable-linger $USER\n"
          "WSL2: needs [boot] systemd=true in /etc/wsl.conf")
    return EXIT_OK


def check_proposal(cfg, text):
    text = text.strip()
    if not any(l.strip() for l in text.split("\n")[1:]) and not platforms.resolve(cfg or {}, text):
        raise actions.Invalid("a proposal needs a description: line 1 title, blank line, then 1-3 sentences (WHY, then WHAT)")


def command(db, cfg, args, agent=False):
    if args.cmd == "add":
        # agents only propose, and cannot pick their label (actions.add then sets agent:<run_id>)
        proposed, source = (True, None) if agent else (args.proposed, args.source)
        if agent:
            check_proposal(cfg, args.input)
        print(actions.add(db, args.input, priority=args.priority, proposed=proposed, source=source,
                          repo=args.repo, cfg=cfg, plan_mode=args.plan))
    elif args.cmd == "repo" and args.repo_cmd == "add":
        if args.yes and not args.trust_checks:
            raise actions.Invalid("--yes needs --trust-checks: proposed check commands run as shell commands later")
        entry = actions.repo_add(cfg, args.path, None if args.no_agent else lambda p: confirm_checks(cfg, p, args.yes))
        print(f"added {entry['name']}: instance={entry['instance']} project={entry['project']} "
              f"default_branch={entry['default_branch']}" + ("" if entry["instance"] else
              "\nwarning: no instance matches the remote host; set `instance` in repos.yaml"))
    elif args.cmd == "repo":
        for r in cfg.get("repos") or []:
            print(f"{r['name']:<20} {r.get('instance') or '-':<12} {r.get('project') or '-':<30} {r['path']}")
    elif args.cmd == "pr":
        actions.reply(db, args.comment_id, args.text)
    elif args.cmd == "done":
        actions.done(db)
    elif args.cmd == "diagnose":
        actions.diagnose(db, args.verdict, args.text)
    elif args.cmd == "note":
        actions.note(db, args.text)
    elif args.cmd == "plan":
        actions.submit_plan(db, cfg, open(args.file).read())
        print("plan accepted")
    elif args.cmd in ("pause", "resume") and args.id is None:
        (actions.pause if args.cmd == "pause" else actions.resume)(db)
    elif args.cmd in actions.ACTIONS:
        actions.act(db, cfg, args.id, args.cmd, reason=getattr(args, "reason", None),
                    priority=getattr(args, "priority", None))
    elif args.cmd == "list":
        tasks = store.list_tasks(db, args.state)
        if args.json:
            print(json.dumps(tasks, indent=2))
        for t in [] if args.json else tasks:
            print(f"{t['id']:>4}  {t['priority']}  {t['state']:<12} {t['title']}")
    elif args.cmd == "show":
        task = actions.details(db, args.id)
        print(json.dumps(task, indent=2) if args.json else "\n".join(f"{k}: {v}" for k, v in task.items()))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
