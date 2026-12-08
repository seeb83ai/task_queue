"""GitLab (gitlab.com or self-hosted): Tracker + Vcs over REST v4. Refs: group/project#iid."""
import re
from urllib.parse import quote

import httpx

from tq import platforms
from tq.models import Comment, PRStatus, Ticket

CI = {"success": "green", "failed": "red", "canceled": "red"}
PENDING = {"running", "pending", "created", "waiting_for_resource", "preparing", "scheduled"}


def split_ref(ref):
    project, iid = ref.rsplit("#", 1)
    return quote(project, safe=""), int(iid)


def is_bot(user):
    name = user.get("username", "")
    return bool(user.get("bot")) or bool(re.match(r"project_\d+_bot|group_\d+_bot", name)) or name.endswith("-bot")


class GitLab:
    def __init__(self, name, inst):
        self.name, self.inst = name, inst
        self.url = inst.get("url", "https://gitlab.com").rstrip("/")
        # ponytail: no pagination (per_page=100); add X-Next-Page paging if lists grow past that
        self.http = httpx.Client(base_url=self.url + "/api/v4", timeout=30, follow_redirects=True,
                                 headers={"PRIVATE-TOKEN": platforms.token(inst, "GITLAB_TOKEN")})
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

    def _user(self):
        self._me = self._me or self._get("/user")
        return self._me

    def me(self):
        return self._user()["username"]

    # --- Tracker ---
    def fetch(self, ref):
        p, iid = split_ref(ref)
        r = self.http.get(f"/projects/{p}/issues/{iid}")
        if r.status_code == 404:
            raise LookupError(f"issue {ref} not found")
        r.raise_for_status()
        i = r.json()
        prio = next((v for lbl, v in self.tracker.get("priority_labels", {}).items() if lbl in i["labels"]), None)
        links = self._get(f"/projects/{p}/issues/{iid}/links")
        notes = self._get(f"/projects/{p}/issues/{iid}/notes")
        last = {}   # kind -> (created_at, username) of the newest system note
        for n in notes:
            kind = n.get("system") and next((k for k in ("changed title from", "changed the description")
                                             if n["body"].startswith(k)), None)
            if kind and n["created_at"] >= last.get(kind, ("",))[0]:
                last[kind] = (n["created_at"], (n.get("author") or {}).get("username"))
        return Ticket(
            ref=ref, instance=self.name, title=i["title"], body=i.get("description") or "", status=i["state"],
            priority=prio, assignee=(i.get("assignee") or {}).get("username"), url=i["web_url"],
            blocked_by=[lk["references"]["full"] for lk in links if lk.get("link_type") == "is_blocked_by"],
            closed=i["state"] == "closed", author=(i.get("author") or {}).get("username"),
            editors=list(dict.fromkeys(u for _, u in last.values())),
            comments=[{"id": str(n["id"]), "author": n["author"]["username"], "body": n["body"]}
                      for n in notes if not n.get("system")])

    def search(self):
        label = self.inst.get("import_label")
        if not label:
            return []
        return [f"{proj}#{i['iid']}" for proj in self.inst.get("projects", [])
                for i in self._get(f"/projects/{quote(proj, safe='')}/issues", labels=label, state="opened")]

    def create(self, title, body, parent=None, project=None):
        project = project or parent.rsplit("#", 1)[0]
        i = self._send("POST", f"/projects/{quote(project, safe='')}/issues", {"title": title, "description": body})
        if parent:
            p_project, p_iid = parent.rsplit("#", 1)
            self._send("POST", f"/projects/{quote(project, safe='')}/issues/{i['iid']}/links",
                       {"target_project_id": p_project, "target_issue_iid": int(p_iid)})
        return f"{project}#{i['iid']}"

    def comment(self, ref, text):
        p, iid = split_ref(ref)
        self._send("POST", f"/projects/{p}/issues/{iid}/notes", {"body": text})

    def emit(self, ref, event):
        p, iid = split_ref(ref)
        action = platforms.events(self.tracker).get(event) or {}
        body = {}
        if event == "in_progress" and self.tracker.get("assignee") == "me":
            body["assignee_ids"] = [self._user()["id"]]
        if action.get("remove_label"):
            body["remove_labels"] = action["remove_label"]
        if action.get("add_label"):
            body["add_labels"] = action["add_label"]
        if action.get("close"):
            body["state_event"] = "close"
        if body:
            self._send("PUT", f"/projects/{p}/issues/{iid}", body)

    # --- Vcs ---
    def _mr(self, project, iid):
        return f"/projects/{quote(project, safe='')}/merge_requests/{iid}"

    def open_pr(self, project, branch, base, title, body, draft=True):
        mr = self._send("POST", f"/projects/{quote(project, safe='')}/merge_requests", {
            "source_branch": branch, "target_branch": base, "title": ("Draft: " if draft else "") + title,
            "description": body, "remove_source_branch": True})
        return mr["iid"], mr["web_url"]

    def find_pr(self, project, branch):
        mrs = self._get(f"/projects/{quote(project, safe='')}/merge_requests", source_branch=branch, state="opened")
        return (mrs[0]["iid"], mrs[0]["web_url"]) if mrs else None

    def close_pr(self, project, iid):
        self._send("PUT", self._mr(project, iid), {"state_event": "close"})

    def status(self, project, iid, since):
        mr = self._get(self._mr(project, iid))
        head = mr.get("head_pipeline") or {}
        pipeline = head.get("status")
        ci = CI.get(pipeline) or ("pending" if pipeline in PENDING else "none")
        if head and head.get("sha") != mr.get("sha"):
            ci = "none"         # the pipeline belongs to an older commit: watch waits ci_none_grace_s, then a note, tq keeps polling
        discussions = self._get(self._mr(project, iid) + "/discussions")
        open_threads = sum(1 for d in discussions
                           if any(n.get("resolvable") and not n.get("resolved") for n in d["notes"]))
        comments = [Comment(id=f"d:{d['id']}:{n['id']}", author=n["author"]["username"], is_bot=is_bot(n["author"]),
                            body=n["body"], created_at=n["created_at"],
                            path=(n.get("position") or {}).get("new_path"), line=(n.get("position") or {}).get("new_line"))
                    for d in discussions for n in d["notes"]
                    if not n.get("system") and (not since or n["created_at"] >= since)]
        return PRStatus(
            state=mr["state"].replace("opened", "open"), draft=mr["draft"], ci=ci,
            approvals=len(self._get(self._mr(project, iid) + "/approvals").get("approved_by", [])),
            open_threads=open_threads, behind=mr.get("detailed_merge_status") == "need_rebase",
            conflict=bool(mr.get("has_conflicts")), new_comments=sorted(comments, key=lambda c: c.created_at),
            sha=mr.get("sha"))

    def ci_log(self, project, iid, max_lines=200):
        p = quote(project, safe="")
        pipeline = (self._get(self._mr(project, iid)).get("head_pipeline") or {}).get("id")
        parts = []
        for job in self._get(f"/projects/{p}/pipelines/{pipeline}/jobs", **{"scope[]": "failed"}) if pipeline else []:
            trace = self.http.get(f"/projects/{p}/jobs/{job['id']}/trace").text
            parts.append(f"## {job['name']}\n" + "\n".join(trace.splitlines()[-max_lines:]))
        return "\n\n".join(parts)

    def reply(self, project, iid, comment_id, text):
        if not re.fullmatch(r"d:[0-9a-f]+:\d+", comment_id):
            raise platforms.PlatformError(f"invalid GitLab comment id {comment_id!r}")
        _, discussion, _ = comment_id.split(":", 2)
        note = self._send("POST", self._mr(project, iid) + f"/discussions/{discussion}/notes", {"body": text})
        return f"d:{discussion}:{note['id']}"

    def mark_ready(self, project, iid):
        title = self._get(self._mr(project, iid))["title"]
        self._send("PUT", self._mr(project, iid), {"title": re.sub(r"^(Draft:|\[Draft\]|\(Draft\))\s*", "", title)})

    def merge(self, project, iid, method, native, sha):
        body = {"squash": method == "squash", "sha": sha} | ({"auto_merge": True, "merge_when_pipeline_succeeds": True} if native else {})
        self._send("PUT", self._mr(project, iid) + "/merge", body)
        return not native


def issue_url(inst, ref):
    """Web URL of an issue ref `group/project#iid`; ValueError for a ref that does not parse."""
    project, iid = ref.rsplit("#", 1)
    return f"{inst.get('url', 'https://gitlab.com').rstrip('/')}/{project}/-/issues/{int(iid)}"


def web_host(inst):
    return re.sub(r"^https?://", "", inst.get("url", "https://gitlab.com")).split("/")[0]
