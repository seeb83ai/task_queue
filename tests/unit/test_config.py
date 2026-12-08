import pytest
import yaml

from tq import config

def load_with(env, agents):
    (env / "config.yaml").write_text(yaml.safe_dump({"agents": agents}))
    return config.load()


INSTANCES = {"gh": {"type": "github"}, "gl": {"type": "gitlab", "url": "https://gitlab.com"},
             "corp": {"type": "gitlab", "url": "https://git.corp.example:8443/"},
             "jira": {"type": "jira", "url": "https://corp.atlassian.net"}, "files": {"type": "files", "path": "/t"}}


def load_domains(env, domains):
    (env / "config.yaml").write_text(yaml.safe_dump({"instances": INSTANCES, "agents": {
        "claude_settings": {"sandbox": {"enabled": True, "network": {"allowedDomains": domains}}}}}))
    return config.load()


def test_allowed_domains_that_open_a_token_host_are_refused(env):
    bad = ["api.github.com", "github.com", "*.github.com", "*", "gitlab.com", "corp.atlassian.net",
           "*.atlassian.net", "git.corp.example"]
    with pytest.raises(config.ConfigError) as e:
        load_domains(env, bad + ["pypi.org"])
    msg = str(e.value)
    assert all(f'"{d}" opens' in msg for d in bad) and "pypi.org" not in msg
    assert len(msg.splitlines()) == len(bad)


def test_allowed_domains_without_token_hosts_load(env):
    assert load_domains(env, ["pypi.org", "*.npmjs.org", "notgithub.com"])


def test_shipped_example_loads(env):
    assert not (env / "config.yaml").exists()
    agents = config.load()["agents"]
    assert agents["sandbox"] is False and agents["claude_settings"]["sandbox"]["enabled"] is True


def test_shipped_example_has_new_denies():
    deny = yaml.safe_load(config.EXAMPLE.read_text())["agents"]["disallowed_tools"]
    for rest in ["-c *", "--git-dir*", "config*", "rebase --exec*"]:
        assert f"Bash(git {rest})" in deny and f"Bash(git -C * {rest})" in deny


def test_config_without_agents_section_loads(env):
    (env / "config.yaml").write_text("service: {}\n")
    assert "agents" not in config.load()


def load_net(env, sandbox):
    (env / "config.yaml").write_text(yaml.safe_dump({"workflow": {"check_sandbox": sandbox}, "repos": [
        {"name": "offline-repo", "path": "/x", "checks": ["true"], "check_network": False}]}))
    return config.load()


def test_check_network_false_needs_check_sandbox(env):
    with pytest.raises(config.ConfigError, match="offline-repo"):
        load_net(env, False)
    assert load_net(env, True)


def test_invalid_default_priority_is_refused(env):
    (env / "config.yaml").write_text(yaml.safe_dump({"priority": {"default": "P9"}}))
    with pytest.raises(config.ConfigError, match="priority.default"):
        config.load()
    (env / "config.yaml").write_text(yaml.safe_dump({"priority": {"default": "P1"}}))
    assert config.load()["priority"]["default"] == "P1"
