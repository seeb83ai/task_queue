"""Jira Cloud (REST v3, ADF, basic auth) and Data Center (REST v2, text, bearer token): Tracker only."""
import os

import httpx

from tq import platforms
from tq.models import Ticket


def adf_to_text(node):
    """Atlassian Document Format -> plain text (paragraph-level structure kept)."""
    if not node:
        return ""
    if isinstance(node, str):
        return node
    kind, kids = node.get("type"), node.get("content", [])
    if kind == "text":
        return node.get("text", "")
    if kind == "hardBreak":
        return "\n"
    if kind in ("doc", "bulletList", "orderedList"):
        return "\n\n".join(adf_to_text(k) for k in kids) if kind == "doc" else "\n".join(adf_to_text(k) for k in kids)
    if kind == "listItem":
        return "- " + "".join(adf_to_text(k) for k in kids)
    return "".join(adf_to_text(k) for k in kids)


def text_to_adf(text):
    paras = [p for p in text.split("\n\n") if p.strip()]
    return {"type": "doc", "version": 1,
            "content": [{"type": "paragraph", "content": [{"type": "text", "text": p}]} for p in paras]}


def issue_url(inst, ref):
    return f"{inst['url'].rstrip('/')}/browse/{ref}"


class Jira:
    def __init__(self, name, inst):
        self.name, self.inst = name, inst
        self.cloud = inst.get("flavor", "cloud") == "cloud"
        token = platforms.token(inst, "JIRA_TOKEN")
        auth = (os.environ.get(inst.get("user_env", "JIRA_USER"), ""), token) if self.cloud else None
        self.http = httpx.Client(base_url=f"{inst['url'].rstrip('/')}/rest/api/{3 if self.cloud else 2}", timeout=30,
                                 auth=auth, headers={} if self.cloud else {"Authorization": f"Bearer {token}"})
        self.tracker = inst.get("tracker", {})
        self._me = None

    def _send(self, method, path, **kw):
        r = self.http.request(method, path, **kw)
        r.raise_for_status()
        return r.json() if r.content else {}

    def _text(self, value):
        return adf_to_text(value) if self.cloud else (value or "")

    def _body(self, text):
        return text_to_adf(text) if self.cloud else text

    def _search(self, jql):
        path = "/search/jql" if self.cloud else "/search"
        # ponytail: first 100 results only; page with nextPageToken / startAt if an import filter returns more
        return [i["key"] for i in self._send("GET", path, params={"jql": jql, "fields": "key", "maxResults": 100})["issues"]]

    def me(self):
        self._me = self._me or self._send("GET", "/myself")
        return self._me["accountId" if self.cloud else "name"]

    def repo_for(self, ref):
        return self.inst.get("project_repos", {}).get(ref.split("-")[0])

    def fetch(self, ref):
        r = self.http.get(f"/issue/{ref}", params={"fields": "summary,description,status,priority,assignee,parent,"
                                                             "subtasks,issuelinks,issuetype,comment,creator",
                                                   "expand": "changelog"})
        if r.status_code == 404:
            raise LookupError(f"issue {ref} not found")
        r.raise_for_status()
        f = r.json()["fields"]
        is_epic = (f.get("issuetype") or {}).get("name") == "Epic"
        children = [s["key"] for s in f.get("subtasks") or []]
        children += [k for k in self._search(f'parent = "{ref}"') if k not in children]
        assignee = f.get("assignee") or {}
        uid = "accountId" if self.cloud else "name"   # ids, never displayName: trust checks compare them with me()
        # ponytail: expand=changelog returns at most 100 histories; older edits are not seen
        last = {}   # field -> (created, editor id) of the newest edit
        for h in (r.json().get("changelog") or {}).get("histories", []):
            for it in h.get("items", []):
                if it.get("field") in ("summary", "description") and h["created"] >= last.get(it["field"], ("",))[0]:
                    last[it["field"]] = (h["created"], (h.get("author") or {}).get(uid))
        editors = list(dict.fromkeys(e for _, e in last.values()))
        return Ticket(
            ref=ref, instance=self.name, title=f["summary"], body=self._text(f.get("description")),
            status=f["status"]["name"], closed=f["status"].get("statusCategory", {}).get("key") == "done",
            priority=self.inst.get("priorities", {}).get((f.get("priority") or {}).get("name")),
            assignee=assignee.get(uid), author=(f.get("creator") or {}).get(uid),
            url=issue_url(self.inst, ref), parent=(f.get("parent") or {}).get("key"),
            children=children, is_epic=is_epic, editors=editors,
            blocked_by=[lk["inwardIssue"]["key"] for lk in f.get("issuelinks") or []
                        if lk["type"].get("inward") == "is blocked by" and "inwardIssue" in lk],
            comments=[{"id": c["id"], "author": c["author"].get(uid), "name": c["author"].get("displayName", ""),
                       "body": self._text(c["body"])}
                      for c in (f.get("comment") or {}).get("comments", [])])

    def search(self):
        return self._search(self.inst["import_jql"]) if self.inst.get("import_jql") else []

    def create(self, title, body, parent=None, project=None):
        """Only subtasks: ideas get their ticket in the VCS tracker of their repo."""
        if not parent:
            raise ValueError("Jira tickets are only created as subtasks of an existing issue")
        fields = {"project": {"key": parent.split("-")[0]}, "parent": {"key": parent}, "summary": title,
                  "issuetype": {"name": self.inst.get("subtask_type", "Sub-task")}, "description": self._body(body)}
        return self._send("POST", "/issue", json={"fields": fields})["key"]

    def comment(self, ref, text):
        self._send("POST", f"/issue/{ref}/comment", json={"body": self._body(text)})

    def emit(self, ref, event):
        action = platforms.events(self.tracker).get(event) or {}
        if event == "in_progress" and self.tracker.get("assignee") == "me":
            self._send("PUT", f"/issue/{ref}/assignee", json={"accountId" if self.cloud else "name": self.me()})
        if name := action.get("transition"):
            options = self._send("GET", f"/issue/{ref}/transitions")["transitions"]
            match = next((t for t in options if name in (t["name"], t.get("to", {}).get("name"))), None)
            if not match:
                raise LookupError(f"{ref}: no transition '{name}' (available: {[t['name'] for t in options]})")
            self._send("POST", f"/issue/{ref}/transitions", json={"transition": {"id": match["id"]}})
