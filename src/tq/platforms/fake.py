"""Fake platform for tests and demos: files tracker + a VCS that records PRs in a JSON file."""
import json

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
