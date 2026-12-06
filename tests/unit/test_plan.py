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
