"""Plan file: YAML frontmatter (PRs, subtasks) + markdown sections. See SPEC §5."""
import re
from dataclasses import dataclass, field

import yaml

from tq.agents import MODELS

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


def _list(v, what, problems):
    """A list of keys; None (empty YAML value) means no entries."""
    if v is None:
        return []
    if isinstance(v, list) and all(isinstance(x, str) for x in v):
        return v
    problems.append(f"{what} must be a list of keys")
    return []


def _dicts(v, what, problems):
    """The mapping entries of the list `what`; every other entry is a problem."""
    if v is not None and not isinstance(v, list):
        problems.append(f"{what} must be a list")
        return []
    out = []
    for i, x in enumerate(v or [], 1):
        if isinstance(x, dict):
            out.append(x)
        else:
            problems.append(f"{what}: entry {i} must be a mapping")
    return out


def _check_prs(prs, repos, where, problems):
    keys = [p.get("key") for p in prs]
    deps = [_list(p.get("depends_on"), f"{where}: PR '{p.get('key')}' depends_on", problems) for p in prs]
    for p, dep in zip(prs, deps):
        k = p.get("key")
        if not isinstance(k, str) or not KEY.fullmatch(k):
            problems.append(f"{where}: invalid key '{k}' (use [a-z0-9-]+)")
        if keys.count(k) > 1 and f"{where}: duplicate key '{k}'" not in problems:
            problems.append(f"{where}: duplicate key '{k}'")
        if not isinstance(p.get("repo"), str) or p["repo"] not in repos:
            problems.append(f"{where}: unknown repo '{p.get('repo')}'")
        if "model" in p and p["model"] not in MODELS:
            problems.append(f"{where}: PR '{k}' model '{p['model']}' not allowed (use {', '.join(MODELS)})")
        for d in dep:
            if d not in keys:
                problems.append(f"{where}: PR '{k}' depends on unknown key '{d}'")
    repo_list = [p["repo"] for p in prs if isinstance(p.get("repo"), str)]
    for r in sorted({r for r in repo_list if repo_list.count(r) > 1}):
        problems.append(f"{where}: more than one PR for repo '{r}' (one PR per repo per task)")
    if _cycle({p["key"]: dep for p, dep in zip(prs, deps) if isinstance(p.get("key"), str)}):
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
    if not isinstance(meta, dict):
        raise PlanError(["frontmatter must be a mapping"])
    sections = {h.strip(): b.strip() for h, b in re.findall(r"^## (.+?)\n(.*?)(?=^## |\Z)", m[2] + "\n", re.S | re.M)}
    return Plan(meta.get("prs") or [], meta.get("subtasks") or [], sections)


def parse(text, repos):
    """Parse and validate. Raises PlanError listing every problem at once."""
    plan = split(text)
    sections = plan.sections

    problems = []
    prs = _dicts(plan.prs, "prs", problems)
    subtasks = _dicts(plan.subtasks, "subtasks", problems)
    _check_prs(prs, repos, "prs", problems)
    sub_keys = [s.get("key") for s in subtasks]
    edges = {}
    for s in subtasks:
        k = s.get("key")
        where = f"subtask '{k}'"
        if not isinstance(k, str) or not KEY.fullmatch(k):
            problems.append(f"{where}: invalid key (use [a-z0-9-]+)")
        if sub_keys.count(k) > 1 and f"{where}: duplicate key" not in problems:
            problems.append(f"{where}: duplicate key")
        title = s.get("title")
        if not isinstance(title, str) or not title.strip():
            problems.append(f"{where}: missing title")
        blocked = list(dict.fromkeys(_list(s.get("blocked_by"), f"{where}: blocked_by", problems)))
        s["blocked_by"] = blocked  # ponytail: dedupe here so approve never inserts a dep twice
        if isinstance(k, str):
            edges[k] = blocked
        for b in blocked:
            if b not in sub_keys and not EXT_REF.fullmatch(str(b)):
                problems.append(f"{where}: unknown blocker '{b}' (sibling key or ticket ref)")
        _check_prs(_dicts(s.get("prs"), f"{where}: prs", problems), repos, where, problems)
        if f"Subtask {k}" not in sections:
            problems.append(f"missing section '## Subtask {k}'")
    if _cycle(edges):
        problems.append("cycle in subtasks blocked_by")
    if "Spec" not in sections:
        problems.append("missing section '## Spec'")
    for p in prs:
        if f"PR {p.get('key')}" not in sections:
            problems.append(f"missing section '## PR {p.get('key')}'")
    if problems:
        raise PlanError(problems)
    return plan
