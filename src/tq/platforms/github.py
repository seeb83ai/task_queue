"""GitHub (cloud or Enterprise): Tracker + Vcs over REST, GraphQL where REST has no endpoint."""
import re

import httpx

from tq import platforms
from tq.models import Comment, PRStatus, Ticket

TRUSTED = {"OWNER", "MEMBER", "COLLABORATOR"}  # author_associations whose approval or change request counts
RED = {"failure", "timed_out", "cancelled", "action_required"}
INFRA = "startup_failure"   # the workflow never started (Actions outage): not a code failure


def split_ref(ref):
    project, number = ref.rsplit("#", 1)
    return project, int(number)


class GitHub:
    def __init__(self, name, inst):
        self.name, self.inst = name, inst
        self.url = inst.get("url", "https://api.github.com").rstrip("/")
        self.graphql_url = (self.url.removesuffix("/v3") if self.url.endswith("/api/v3") else self.url) + "/graphql"
        token = platforms.token(inst, "GITHUB_TOKEN")
        # ponytail: no pagination (per_page=100); add Link-header paging if a PR gets > 100 comments
        self.http = httpx.Client(base_url=self.url, timeout=30, follow_redirects=True, headers={
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"})
        self.tracker = inst.get("tracker", {})
        self._me = None

    def _get(self, path, **params):
        r = self.http.get(path, params={"per_page": 100, **params})
        r.raise_for_status()
        return r.json()

    def _send(self, method, path, body=None):
        r = self.http.request(method, path, json=body)
        r.raise_for_status()
        return r.json() if r.content else {}

    def _gql(self, query, **variables):
        r = self.http.post(self.graphql_url, json={"query": query, "variables": variables})
        r.raise_for_status()
        data = r.json()
        if data.get("errors"):
            raise RuntimeError("GitHub GraphQL: " + "; ".join(e.get("message", "") for e in data["errors"]))
        return data["data"]

    def _optional(self, path):
        r = self.http.get(path, params={"per_page": 100})
        return r.json() if r.status_code == 200 else None

    # --- Tracker ---
    def _ref(self, issue, project):
        repo_url = issue.get("repository_url", "")
        return f"{repo_url.split('/repos/', 1)[1] if '/repos/' in repo_url else project}#{issue['number']}"

    def fetch(self, ref):
        project, n = split_ref(ref)
        r = self.http.get(f"/repos/{project}/issues/{n}")
        if r.status_code == 404:
            raise LookupError(f"issue {ref} not found")
        r.raise_for_status()
        i = r.json()
        labels = [lbl["name"] for lbl in i.get("labels", [])]
        prio = next((p for lbl, p in self.tracker.get("priority_labels", {}).items() if lbl in labels), None)
        logins = [a["login"] for a in i.get("assignees") or []]
        # owner() only for 2+ assignees: no extra /user call in the common case
        o = self.owner() if len(logins) > 1 else None
        assignee = next((x for x in logins if o and x.lower() == o.lower()), logins[0] if logins else None)
        parent = self._optional(f"/repos/{project}/issues/{n}/parent")
        owner, name = project.split("/", 1)
        gi = self._gql("""query($owner:String!,$name:String!,$n:Int!){repository(owner:$owner,name:$name){issue(number:$n){
            editor{login} timelineItems(itemTypes:[RENAMED_TITLE_EVENT],last:1){nodes{... on RenamedTitleEvent{actor{login}}}}}}}""",
                       owner=owner, name=name, n=int(n))["repository"]["issue"]
        editors = [(gi["editor"] or {}).get("login")] if gi.get("editor") else []
        editors += [(x.get("actor") or {}).get("login") for x in gi["timelineItems"]["nodes"]]
        return Ticket(
            ref=ref, instance=self.name, title=i["title"], body=i.get("body") or "", status=i["state"],
            priority=prio, assignee=assignee, url=i["html_url"],
            parent=self._ref(parent, project) if parent else None,
            children=[self._ref(c, project) for c in self._optional(f"/repos/{project}/issues/{n}/sub_issues") or []],
            blocked_by=[self._ref(b, project) for b in
                        self._optional(f"/repos/{project}/issues/{n}/dependencies/blocked_by") or []],
            closed=i["state"] == "closed", author=(i.get("user") or {}).get("login"),
            editors=list(dict.fromkeys(editors)),
            comments=[{"id": str(c["id"]), "author": c["user"]["login"], "body": c["body"] or ""}
                      for c in self._get(f"/repos/{project}/issues/{n}/comments")])

    def search(self):
        label = self.inst.get("import_label")
        if not label:
            return []
        return [f"{p}#{i['number']}" for p in self.inst.get("projects", [])
                for i in self._get(f"/repos/{p}/issues", labels=label, state="open") if "pull_request" not in i]

    def create(self, title, body, parent=None, project=None):
        project = project or split_ref(parent)[0]
        i = self._send("POST", f"/repos/{project}/issues", {"title": title, "body": body})
        if parent:
            p_project, p_n = split_ref(parent)
            self._send("POST", f"/repos/{p_project}/issues/{p_n}/sub_issues", {"sub_issue_id": i["id"]})
        return f"{project}#{i['number']}"

    def comment(self, ref, text):
        project, n = split_ref(ref)
        self._send("POST", f"/repos/{project}/issues/{n}/comments", {"body": text})

    def me(self):
        self._me = self._me or self._get("/user")["login"]
        return self._me

    def owner(self):
        """Login tq assigns at claim: tracker.assignee, or the token user for "me" / unset."""
        a = self.tracker.get("assignee")
        return a if a and a != "me" else self.me()

    def emit(self, ref, event):
        project, n = split_ref(ref)
        action = platforms.events(self.tracker).get(event) or {}
        if event == "in_progress" and self.tracker.get("assignee"):
            who = self.owner()
            self._send("POST", f"/repos/{project}/issues/{n}/assignees", {"assignees": [who]})
        if action.get("remove_label"):
            r = self.http.delete(f"/repos/{project}/issues/{n}/labels/{action['remove_label']}")
            if r.status_code != 404:
                r.raise_for_status()
        if action.get("add_label"):
            self._send("POST", f"/repos/{project}/issues/{n}/labels", {"labels": [action["add_label"]]})
        if action.get("close"):
            self._send("PATCH", f"/repos/{project}/issues/{n}", {"state": "closed"})

    # --- Vcs ---
    def open_pr(self, project, branch, base, title, body, draft=True):
        pr = self._send("POST", f"/repos/{project}/pulls",
                        {"title": title, "body": body, "head": branch, "base": base, "draft": draft})
        return pr["number"], pr["html_url"]

    def find_pr(self, project, branch):
        prs = self._get(f"/repos/{project}/pulls", head=f"{project.split('/')[0]}:{branch}", state="open")
        return (prs[0]["number"], prs[0]["html_url"]) if prs else None

    def close_pr(self, project, number):
        self._send("PATCH", f"/repos/{project}/pulls/{number}", {"state": "closed"})

    def _checks(self, project, sha):
        return self._get(f"/repos/{project}/commits/{sha}/check-runs")["check_runs"]

    def _workflow_runs(self, project, sha):
        """[] when the token cannot read Actions (403) or Actions is off (404): never fail status() for it."""
        r = self.http.get(f"/repos/{project}/actions/runs", params={"per_page": 100, "head_sha": sha})
        if r.status_code in (403, 404):
            return []
        r.raise_for_status()
        return r.json()["workflow_runs"]

    def rerun_ci(self, project, sha):
        """Re-run the workflow runs of sha that did not start. Returns how many."""
        failed = [r for r in self._workflow_runs(project, sha) if r.get("conclusion") == INFRA]
        for r in failed:
            self._send("POST", f"/repos/{project}/actions/runs/{r['id']}/rerun")
        return len(failed)

    def status(self, project, number, since):
        pr = self._get(f"/repos/{project}/pulls/{number}")
        runs = self._checks(project, pr["head"]["sha"])
        combined = self._get(f"/repos/{project}/commits/{pr['head']['sha']}/status")
        legacy = combined["state"] if combined.get("total_count") else None
        if any(r.get("conclusion") in RED for r in runs) or legacy in ("failure", "error"):
            ci = "red"
        elif any(r["status"] != "completed" for r in runs) or legacy == "pending":
            ci = "pending"
        else:
            ci = "green" if runs or legacy else "none"
            # an outage can leave /check-runs empty or partial: the workflow runs show startup_failure
            if any(r.get("conclusion") == INFRA for r in runs + self._workflow_runs(project, pr["head"]["sha"])):
                ci = "infra"
        latest = {}
        for rv in self._get(f"/repos/{project}/pulls/{number}/reviews"):
            if rv["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                latest[rv["user"]["login"]] = (rv["state"], rv.get("author_association"))
        owner, name = project.split("/", 1)
        threads = self._gql("""query($owner:String!,$name:String!,$n:Int!){repository(owner:$owner,name:$name){
            pullRequest(number:$n){reviewThreads(first:100){nodes{isResolved}}}}}""", owner=owner, name=name, n=number)
        nodes = threads["repository"]["pullRequest"]["reviewThreads"]["nodes"]
        comments = [self._comment("i", c) for c in self._get(f"/repos/{project}/issues/{number}/comments", **({"since": since} if since else {}))]
        comments += [self._comment("r", c) for c in self._get(f"/repos/{project}/pulls/{number}/comments", **({"since": since} if since else {}))]
        return PRStatus(
            state="merged" if pr["merged"] else pr["state"], draft=pr["draft"], ci=ci,
            approvals=sum(s == "APPROVED" and a in TRUSTED for s, a in latest.values()),
            changes_requested=any(s == "CHANGES_REQUESTED" and a in TRUSTED for s, a in latest.values()),
            open_threads=sum(not t["isResolved"] for t in nodes),
            behind=pr.get("mergeable_state") == "behind", conflict=pr.get("mergeable_state") == "dirty",
            new_comments=sorted((c for c in comments if not since or c.created_at >= since), key=lambda c: c.created_at),
            sha=pr["head"]["sha"])

    @staticmethod
    def _comment(kind, c):
        return Comment(id=f"{kind}:{c['id']}", author=c["user"]["login"], is_bot=c["user"].get("type") == "Bot",
                       body=c["body"], created_at=c["created_at"], path=c.get("path"), line=c.get("line"))

    def ci_log(self, project, number, max_lines=200):
        sha = self._get(f"/repos/{project}/pulls/{number}")["head"]["sha"]
        parts = []
        for r in self._checks(project, sha):
            if r.get("conclusion") in RED:
                log = self.http.get(f"/repos/{project}/actions/jobs/{r['id']}/logs")
                text = log.text if log.status_code == 200 else (r.get("output") or {}).get("summary") or "(no log)"
                parts.append(f"## {r['name']}\n" + "\n".join(text.splitlines()[-max_lines:]))
        return "\n\n".join(parts)

    def reply(self, project, number, comment_id, text):
        if not re.fullmatch(r"[ir]:\d+", comment_id):
            raise platforms.PlatformError(f"invalid GitHub comment id {comment_id!r}")
        kind, cid = comment_id.split(":", 1)
        if kind == "r":
            return "r:" + str(self._send("POST", f"/repos/{project}/pulls/{number}/comments/{cid}/replies",
                                         {"body": text})["id"])
        quoted = f"> (reply to comment {cid})\n\n{text}"
        return "i:" + str(self._send("POST", f"/repos/{project}/issues/{number}/comments", {"body": quoted})["id"])

    def _node(self, project, number):
        return self._get(f"/repos/{project}/pulls/{number}")["node_id"]

    def mark_ready(self, project, number):
        self._gql("mutation($id:ID!){markPullRequestReadyForReview(input:{pullRequestId:$id}){clientMutationId}}",
                  id=self._node(project, number))

    def merge(self, project, number, method, native, sha):
        """True when merged now; False when GitHub merges later (native auto-merge).
        GitHub refuses the merge if the head is no longer sha."""
        if native:
            try:
                self._gql("""mutation($id:ID!,$method:PullRequestMergeMethod!,$sha:GitObjectID!){enablePullRequestAutoMerge(
                    input:{pullRequestId:$id,mergeMethod:$method,expectedHeadOid:$sha}){clientMutationId}}""",
                          id=self._node(project, number), method=method.upper(), sha=sha)
                return False
            except RuntimeError as e:
                # no branch protection / auto-merge disabled, or nothing left to wait for:
                # tq has checked CI and approvals itself, so merge directly
                if "not allowed" not in str(e) and "clean status" not in str(e):
                    raise
        self._send("PUT", f"/repos/{project}/pulls/{number}/merge", {"merge_method": method, "sha": sha})
        return True


def issue_url(inst, ref):
    """Web URL of an issue ref `owner/repo#n`; ValueError for a ref that does not parse."""
    project, n = ref.rsplit("#", 1)
    scheme = inst.get("url", "https://api.github.com").split("://")[0]
    return f"{scheme}://{web_host(inst)}/{project}/issues/{int(n)}"


def web_host(inst):
    host = re.sub(r"^https?://", "", inst.get("url", "https://api.github.com")).split("/")[0]
    return host.removeprefix("api.")
