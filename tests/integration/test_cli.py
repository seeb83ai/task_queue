import json

from tq import cli


def run(capsys, *args):
    code = cli.main(list(args))
    return code, capsys.readouterr().out


def test_init_add_list_show(env, capsys):
    assert run(capsys, "init")[0] == 0
    assert (env / "config.yaml").exists() and (env / "tq.db").exists()

    code, out = run(capsys, "add", "Rate limiting for the API\n\nDetails here")
    assert code == 0 and out.strip() == "1"

    code, out = run(capsys, "list", "--json")
    [t] = json.loads(out)
    assert (t["id"], t["state"], t["source"], t["title"]) == (1, "new", "user", "Rate limiting for the API")

    code, out = run(capsys, "list")
    assert "Rate limiting for the API" in out and "new" in out

    code, out = run(capsys, "show", "1", "--json")
    assert json.loads(out)["body"] == "Rate limiting for the API\n\nDetails here"

    assert run(capsys, "show", "42")[0] == 2


def test_init_keeps_existing_config(env, capsys):
    (env / "config.yaml").write_text("service: {}\n")
    run(capsys, "init")
    assert (env / "config.yaml").read_text() == "service: {}\n"


def test_inbox(env, capsys):
    run(capsys, "add", "Bump httpx", "--proposed", "--source", "producer:deps")
    assert run(capsys, "add", "Bump httpx", "--proposed", "--source", "producer:deps")[0] == 1
    assert run(capsys, "accept", "1")[0] == 0
    assert json.loads(run(capsys, "show", "1", "--json")[1])["state"] == "new"
    assert run(capsys, "reject", "1")[0] == 1   # new -> rejected not allowed
    assert run(capsys, "accept", "9")[0] == 2


def test_plan_submit_validation(env, cfg, capsys, monkeypatch):
    from tq import store
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="t", source="user", state="planning")
    run_id = db.execute("INSERT INTO runs (task_id, role, started_at) VALUES (?, 'plan', 'x')", (tid,)).lastrowid
    monkeypatch.setenv("TQ_RUN_ID", str(run_id))
    bad = env / "bad.md"; bad.write_text("---\nprs: [{key: a, repo: nope}]\n---\n")
    code = cli.main(["plan", "submit", str(bad)])
    err = capsys.readouterr().err
    assert code == 1 and "unknown repo 'nope'" in err and "missing section '## Spec'" in err
    good = env / "good.md"; good.write_text("---\nprs: [{key: a, repo: api}]\n---\n## Spec\n## PR a\n")
    assert cli.main(["plan", "submit", str(good)]) == 0
    assert store.get_task(db, tid)["state"] == "planned"
