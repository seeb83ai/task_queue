"""Plan file: YAML frontmatter (PRs, subtasks) + markdown sections. See SPEC §5."""
import re
from dataclasses import dataclass, field

import yaml

KEY = re.compile(r"[a-z0-9-]+")
EXT_REF = re.compile(r"[A-Z][A-Z0-9]+-\d+|[\w.-]+(/[\w.-]+)+#\d+|file:.+")


class PlanError(ValueError):
    def __init__(self, problems):
        super().__init__("\n".join(problems))
        self.problems = problems


@dataclass
class Plan:
    prs: list = field(default_factory=list)
    subtasks: list = field(default_factory=list)
    sections: dict = field(default_factory=dict)   # "Spec", "PR api", "Subtask cfg" -> text


def _cycle(edges):
    """True if the graph {node: [deps]} has a cycle."""
    state = {}

    def visit(n):
        if state.get(n) == 1:
            return True
        if state.get(n) == 2:
            return False
        state[n] = 1
        if any(visit(d) for d in edges.get(n, []) if d in edges):
            return True
        state[n] = 2
        return False

    return any(visit(n) for n in edges)


def _check_prs(prs, repos, where, problems):
    keys = [p.get("key") for p in prs]
    for p in prs:
        k = p.get("key")
        if not isinstance(k, str) or not KEY.fullmatch(k):
            problems.append(f"{where}: invalid key '{k}' (use [a-z0-9-]+)")
        if keys.count(k) > 1 and f"{where}: duplicate key '{k}'" not in problems:
            problems.append(f"{where}: duplicate key '{k}'")
        if p.get("repo") not in repos:
            problems.append(f"{where}: unknown repo '{p.get('repo')}'")
        for d in p.get("depends_on", []):
            if d not in keys:
                problems.append(f"{where}: PR '{k}' depends on unknown key '{d}'")
    repo_list = [p.get("repo") for p in prs]
    for r in sorted({r for r in repo_list if repo_list.count(r) > 1}):
        problems.append(f"{where}: more than one PR for repo '{r}' (one PR per repo per task)")
    if _cycle({p.get("key"): p.get("depends_on", []) for p in prs}):
        problems.append(f"{where}: cycle in prs depends_on")


def split(text):
    """Frontmatter and sections without validation."""
    m = re.match(r"---\n(.*?)\n---\n?(.*)", text or "", re.S)
    if not m:
        raise PlanError(["missing YAML frontmatter (--- ... ---) at the top"])
    try:
        meta = yaml.safe_load(m[1]) or {}
    except yaml.YAMLError as e:
        raise PlanError([f"invalid YAML in frontmatter: {e}"]) from e
    sections = {h.strip(): b.strip() for h, b in re.findall(r"^## (.+?)\n(.*?)(?=^## |\Z)", m[2] + "\n", re.S | re.M)}
    return Plan(meta.get("prs") or [], meta.get("subtasks") or [], sections)


def parse(text, repos):
    """Parse and validate. Raises PlanError listing every problem at once."""
    plan = split(text)
    sections = plan.sections

    problems = []
    _check_prs(plan.prs, repos, "prs", problems)
    sub_keys = [s.get("key") for s in plan.subtasks]
    for s in plan.subtasks:
        k = s.get("key")
        where = f"subtask '{k}'"
        if not isinstance(k, str) or not KEY.fullmatch(k):
            problems.append(f"{where}: invalid key (use [a-z0-9-]+)")
        if sub_keys.count(k) > 1 and f"{where}: duplicate key" not in problems:
            problems.append(f"{where}: duplicate key")
        if not s.get("title"):
            problems.append(f"{where}: missing title")
        for b in s.get("blocked_by", []):
            if b not in sub_keys and not EXT_REF.fullmatch(str(b)):
                problems.append(f"{where}: unknown blocker '{b}' (sibling key or ticket ref)")
        _check_prs(s.get("prs") or [], repos, where, problems)
        if f"Subtask {k}" not in sections:
            problems.append(f"missing section '## Subtask {k}'")
    if _cycle({s.get("key"): s.get("blocked_by", []) for s in plan.subtasks}):
        problems.append("cycle in subtasks blocked_by")
    if "Spec" not in sections:
        problems.append("missing section '## Spec'")
    for p in plan.prs:
        if f"PR {p.get('key')}" not in sections:
            problems.append(f"missing section '## PR {p.get('key')}'")
    if problems:
        raise PlanError(problems)
    return plan
