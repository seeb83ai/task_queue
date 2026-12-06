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
