import pytest

from tq import plan

REPOS = {"api", "web"}
VALID = """---
prs:
  - {key: api, repo: api, model: sonnet}
  - {key: web, repo: web, depends_on: [api]}
subtasks:
  - key: cfg
    title: Migrate config
    blocked_by: [PROJ-99]
    prs: [{key: api, repo: api}]
---
## Spec
Rate limiting.
## PR api
Add middleware.
## PR web
Show 429 page.
## Subtask cfg
Move config.
"""


def test_valid_plan():
    p = plan.parse(VALID, REPOS)
    assert [x["key"] for x in p.prs] == ["api", "web"]
    assert p.subtasks[0]["title"] == "Migrate config"
    assert p.sections["Spec"] == "Rate limiting."
    assert p.sections["PR web"] == "Show 429 page."
    assert p.sections["Subtask cfg"] == "Move config."


def errors(text):
    with pytest.raises(plan.PlanError) as e:
        plan.parse(text, REPOS)
    return "\n".join(e.value.problems)


def test_missing_frontmatter():
    assert "frontmatter" in errors("## Spec\nx")


def test_bad_yaml():
    assert "yaml" in errors("---\nprs: [\n---\n## Spec\n").lower()


def test_all_problems_reported_at_once():
    text = """---
prs:
  - {key: api, repo: nope}
  - {key: api, repo: api, depends_on: [ghost]}
  - {key: Bad_Key, repo: api}
subtasks:
  - {key: s1, prs: [], blocked_by: [s2, "not a ref"]}
---
## PR api
"""
    msg = errors(text)
    for expected in ["unknown repo 'nope'", "duplicate key 'api'", "unknown key 'ghost'",
                     "invalid key 'Bad_Key'", "subtask 's1': missing title",
                     "unknown blocker 's2'", "unknown blocker 'not a ref'",
                     "missing section '## Spec'", "missing section '## Subtask s1'"]:
        assert expected in msg, (expected, msg)


def test_cycles():
    text = """---
prs:
  - {key: a, repo: api, depends_on: [b]}
  - {key: b, repo: api, depends_on: [a]}
subtasks:
  - {key: x, title: X, blocked_by: [y]}
  - {key: y, title: Y, blocked_by: [x]}
---
## Spec
## PR a
## PR b
## Subtask x
## Subtask y
"""
    msg = errors(text)
    assert "cycle in prs" in msg and "cycle in subtasks" in msg


def test_external_blockers_accepted():
    text = """---
prs: []
subtasks:
  - {key: x, title: X, blocked_by: [PROJ-12, "group/api#4", "file:idea-1"]}
---
## Spec
## Subtask x
"""
    plan.parse(text, REPOS)


def test_one_pr_per_repo():
    text = "---\nprs:\n  - {key: a, repo: api}\n  - {key: b, repo: api}\n---\n## Spec\n## PR a\n## PR b\n"
    assert "one PR per repo" in errors(text)


def fm(front, body="## Spec\n"):
    return f"---\n{front}\n---\n{body}"


def test_empty_depends_on_and_blocked_by_are_valid():
    text = fm("prs:\n  - {key: api, repo: api, depends_on:}\nsubtasks:\n  - {key: s, title: S, blocked_by:}",
              "## Spec\n## PR api\n## Subtask s\n")
    assert plan.parse(text, REPOS).prs[0]["key"] == "api"


def test_deps_must_be_lists():
    msg = errors(fm("prs:\n  - {key: api, repo: api, depends_on: api}\nsubtasks:\n  - {key: s, title: S, blocked_by: x}",
                    "## Spec\n## PR api\n## Subtask s\n"))
    assert "depends_on must be a list" in msg and "blocked_by must be a list" in msg


def test_prs_and_subtasks_must_be_lists():
    msg = errors(fm("prs: foo\nsubtasks: foo"))
    assert "prs must be a list" in msg and "subtasks must be a list" in msg


def test_pr_entry_must_be_mapping():
    assert "prs: entry 1 must be a mapping" in errors(fm("prs: [api]"))


def test_repo_wrong_type():
    assert "unknown repo" in errors(fm("prs:\n  - {key: api, repo: [a]}", "## Spec\n## PR api\n"))


def test_model_allowlist():
    ok = fm("prs:\n  - {key: api, repo: api, model: opus}", "## Spec\n## PR api\n")
    plan.parse(ok, REPOS)
    for m in ["gpt-4", '"--dangerously-skip-permissions"']:
        msg = errors(ok.replace("opus", m))
        assert f"model '{m.strip(chr(34))}' not allowed (use opus, sonnet, haiku)" in msg


def test_frontmatter_must_be_mapping():
    assert "frontmatter must be a mapping" in errors("---\n- a\n---\n## Spec\n")


def test_subtask_pr_model_checked():
    text = fm("subtasks:\n  - {key: s, title: S, prs: [{key: api, repo: api, model: x}]}",
              "## Spec\n## Subtask s\n")
    assert "model 'x' not allowed" in errors(text)


def test_many_bad_values_at_once():
    msg = errors(fm("prs:\n  - {key: api, repo: {x: 1}, model: gpt, depends_on: [[1]]}\n  - 5\n"
                    "subtasks:\n  - {key: s, title: S, blocked_by: 3}"))
    for expected in ["unknown repo", "model 'gpt' not allowed", "depends_on must be a list",
                     "prs: entry 2 must be a mapping", "blocked_by must be a list"]:
        assert expected in msg, (expected, msg)
