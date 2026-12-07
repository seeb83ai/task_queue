"""Fake platform for tests and demos: files tracker + a VCS that records PRs in a JSON file."""
import json

from tq.models import Comment, PRStatus
from tq.platforms.files import Files


class Fake(Files):
    def __init__(self, name, inst):
        super().__init__(name, inst)
        self.pr_file = self.dir / "_prs.json"

    def prs(self):
        return json.loads(self.pr_file.read_text()) if self.pr_file.exists() else []

    def _save(self, prs):
        self.dir.mkdir(parents=True, exist_ok=True)
        self.pr_file.write_text(json.dumps(prs, indent=1))

    def open_pr(self, project, branch, base, title, body, draft=True):
        prs = self.prs()
        number = len(prs) + 1
        url = f"fake://{project}/pull/{number}"
        prs.append({"number": number, "project": project, "branch": branch, "base": base, "title": title,
                    "body": body, "draft": draft, "url": url, "state": "open"})
        self._save(prs)
        return number, url

    def find_pr(self, project, branch):
        return next(((p["number"], p["url"]) for p in self.prs() if p["project"] == project and p["branch"] == branch
                     and p.get("state", "open") == "open"), None)

    def set_pr(self, number, **fields):
        prs = self.prs()
        prs[number - 1].update(fields)
        self._save(prs)

    def close_pr(self, project, number):
        self.set_pr(number, state="closed")

    def _pr(self, number):
        return self.prs()[number - 1]

    def status(self, project, number, since):
        p = self._pr(number)
        comments = [Comment(**c) for c in p.get("comments", []) if not since or c["created_at"] >= since]
        return PRStatus(state=p.get("state", "open"), draft=p["draft"], ci=p.get("ci", "none"),
                        approvals=p.get("approvals", 0), changes_requested=p.get("changes_requested", False),
                        open_threads=p.get("open_threads", 0), behind=p.get("behind", False),
                        conflict=p.get("conflict", False), new_comments=comments, sha=p.get("sha"))

    def ci_log(self, project, number, max_lines=200):
        return "\n".join(self._pr(number).get("log", "").splitlines()[-max_lines:])

    def rerun_ci(self, project, sha):
        prs = self.prs()
        p = next((p for p in prs if p.get("sha") == sha), None) or next(p for p in prs if p["project"] == project)
        p["reruns"] = p.get("reruns", []) + [sha]
        self._save(prs)
        if p.get("rerun_error"):
            raise RuntimeError(p["rerun_error"])
        return 1

    def mark_ready(self, project, number):
        self.set_pr(number, draft=False)

    def reply(self, project, number, comment_id, text):
        p = self._pr(number)
        replies = p.get("replies", []) + [{"to": comment_id, "text": text}]
        self.set_pr(number, replies=replies)
        return f"i:reply-{number}-{len(replies)}"

    def merge(self, project, number, method, native, sha):
        if self._pr(number).get("sha") not in (None, sha):
            raise RuntimeError("head moved")          # like the platform's 409
        self.set_pr(number, merge_requested={"method": method, "native": native, "sha": sha},
                    **({} if native else {"state": "merged"}))
        return not native
