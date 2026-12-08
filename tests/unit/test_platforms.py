import pytest

from tq import platforms

CFG = {
    "instances": {"github": {"type": "github", "url": "https://api.github.com"},
                  "ghe": {"type": "github", "url": "https://ghe.corp/api/v3"},
                  "files": {"type": "files", "path": "/t"}},
    "repos": [{"name": "api", "instance": "ghe", "project": "acme/api"}],
}


@pytest.mark.parametrize("text,expected", [
    ("acme/api#42", ("ghe", "acme/api#42")),                                  # known project
    ("other/x#3", ("github", "other/x#3")),                                   # unknown project: first github
    ("https://github.com/o/r/issues/5", ("github", "o/r#5")),
    ("https://ghe.corp/acme/api/issues/6", ("ghe", "acme/api#6")),
    ("file:idea", ("files", "file:idea")),
    ("Just an idea", None),
    ("Fix #3 in parser", None),
])
def test_resolve(text, expected):
    assert platforms.resolve(CFG, text) == expected


def test_project_instance_from_remote():
    assert platforms.match_remote(CFG, "git@github.com:acme/web.git") == ("github", "acme/web")
    assert platforms.match_remote(CFG, "https://ghe.corp/acme/api.git") == ("ghe", "acme/api")
    assert platforms.match_remote(CFG, "https://unknown.host/a/b") == (None, "a/b")


def test_repo_tracker_overrides_vcs_instance():
    cfg = {"instances": {"github": {"type": "github"}, "files": {"type": "files", "path": "/t"}},
           "repos": [{"name": "a", "instance": "github", "tracker": "files"}, {"name": "b", "instance": "github"}]}
    assert platforms.instance_for_repo(cfg, "a") == "files"
    assert platforms.instance_for_repo(cfg, "b") == "github"


def test_missing_token_is_a_clear_error(monkeypatch):
    monkeypatch.delenv("NOPE_TOKEN", raising=False)
    with pytest.raises(platforms.PlatformError, match="NOPE_TOKEN is not set"):
        platforms.token({"token_env": "NOPE_TOKEN"}, "GITHUB_TOKEN")


def test_tracker_events_survive_yaml_on_as_boolean():
    import yaml
    tracker = yaml.safe_load("on:\n  in_review: { add_label: review }\n")   # YAML 1.1: `on` is True
    assert platforms.events(tracker) == {"in_review": {"add_label": "review"}}
    assert platforms.events({"on": {"done": {"close": True}}}) == {"done": {"close": True}}
    assert platforms.events({}) == {}


URL_CFG = {"instances": {
    "github": {"type": "github", "url": "https://api.github.com"},
    "ghe": {"type": "github", "url": "https://ghe.corp/api/v3"},
    "gitlab": {"type": "gitlab"},
    "selfgl": {"type": "gitlab", "url": "https://git.corp/gitlab/"},
    "jira": {"type": "jira", "url": "https://x.atlassian.net/"},
    "files": {"type": "files", "path": "/t"}}}


@pytest.mark.parametrize("instance,ref,expected", [
    ("github", "o/r#5", "https://github.com/o/r/issues/5"),
    ("ghe", "acme/api#6", "https://ghe.corp/acme/api/issues/6"),
    ("gitlab", "g/sub/p#7", "https://gitlab.com/g/sub/p/-/issues/7"),
    ("selfgl", "g/p#7", "https://git.corp/gitlab/g/p/-/issues/7"),
    ("jira", "ABC-1", "https://x.atlassian.net/browse/ABC-1"),
    ("files", "file:idea", None),
    ("nope", "o/r#5", None),
    ("github", None, None),
    ("github", "nohash", None),
    ("github", "o/r#x", None),
    ("gitlab", "nohash", None),
])
def test_ticket_url(monkeypatch, instance, ref, expected):
    for env in ("GITHUB_TOKEN", "GITLAB_TOKEN", "JIRA_TOKEN"):
        monkeypatch.delenv(env, raising=False)
    assert platforms.ticket_url(URL_CFG, instance, ref) == expected
