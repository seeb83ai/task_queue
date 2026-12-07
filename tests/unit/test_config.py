import pytest
import yaml

from tq import config

UNSAFE = ["Bash(uv *)", "Bash(npm *)", "Bash(make *)", "Bash(git rebase*)", "Bash(git -C *)"]


def load_with(env, agents):
    (env / "config.yaml").write_text(yaml.safe_dump({"agents": agents}))
    return config.load()


def test_unsafe_entries_rejected_without_sandbox(env):
    with pytest.raises(config.ConfigError) as e:
        load_with(env, {"allowed_tools": UNSAFE + ["Bash(tq *)"]})
    msg = str(e.value)
    for entry in UNSAFE:
        assert f'"{entry}"' in msg
    assert "Bash(tq *)" not in msg
    assert "agents.sandbox" in msg


def test_unsafe_entries_allowed_with_sandbox(env):
    assert load_with(env, {"sandbox": True, "allowed_tools": UNSAFE})["agents"]["sandbox"] is True


@pytest.mark.parametrize("entry", ["Bash(pnpm *)", "Bash(npx *)", "Bash(pytest*)", "Bash(uv run pytest*)",
                                   "Bash(git -C * rebase*)", "Bash(git config*)", "Bash(git -c *)",
                                   "Bash(*)", "Bash", "Bash(python3 *)", "Bash(sh*)",
                                   "Bash(git -C /repo rebase*)"])
def test_unsafe_cases(env, entry):
    with pytest.raises(config.ConfigError, match=entry.replace("(", r"\(").replace(")", r"\)").replace("*", r"\*")):
        load_with(env, {"allowed_tools": [entry]})


@pytest.mark.parametrize("entry", ["Bash(tq *)", "Bash(git -C * status*)", "Bash(git -C * rebase --continue*)",
                                   "Read", "Edit", "Bash(uvicorn *)"])
def test_safe_cases(env, entry):
    load_with(env, {"allowed_tools": [entry]})


def test_shipped_example_loads(env):
    assert not (env / "config.yaml").exists()
    assert config.load()["agents"]["sandbox"] is False


def test_shipped_example_has_new_denies():
    deny = yaml.safe_load(config.EXAMPLE.read_text())["agents"]["disallowed_tools"]
    for rest in ["-c *", "--git-dir*", "config*", "rebase --exec*"]:
        assert f"Bash(git {rest})" in deny and f"Bash(git -C * {rest})" in deny


def test_config_without_agents_section_loads(env):
    (env / "config.yaml").write_text("service: {}\n")
    assert "agents" not in config.load()


def test_non_string_entry_loads(env):
    load_with(env, {"allowed_tools": [123]})


def test_claude_sandbox_allows_unsafe_entries_only_when_enabled(env):
    on = {"claude_settings": {"sandbox": {"enabled": True}}, "allowed_tools": ["Bash(uv *)"]}
    assert load_with(env, on)
    with pytest.raises(config.ConfigError):
        load_with(env, {"claude_settings": {"sandbox": {"enabled": False}}, "allowed_tools": ["Bash(uv *)"]})
