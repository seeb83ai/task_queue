"""Tracker on a directory: one markdown file per ticket with YAML frontmatter."""
import re
from datetime import UTC, datetime
from pathlib import Path

import yaml

from tq.models import Ticket

CLOSED = {"done", "closed", "cancelled"}


def user_id(v):
    # ponytail: e-mail local part = user; two e-mails with the same local part compare equal
    return str(v).strip().casefold().partition("@")[0] if v else None


class Files:
    def __init__(self, name, inst):
        self.name = name
        self.dir = Path(inst["path"]).expanduser()
        self.inst_user, self.auto_import = inst.get("user"), inst.get("import", False)

    def _path(self, ref):
        path = self.dir / f"{ref.removeprefix('file:')}.md"
        if not path.resolve().is_relative_to(self.dir.resolve()):
            raise LookupError(f"ticket {ref} is outside {self.dir}")
        return path

    def _read(self, path):
        m = re.match(r"---\n(.*?)\n---\n?(.*)", path.read_text(), re.S)
        meta, rest = (yaml.safe_load(m[1]) or {}, m[2]) if m else ({}, path.read_text())
        body, _, comments = rest.partition("\n## Comment ")
        return meta, body.strip(), ("## Comment " + comments) if comments else ""

    def _write(self, path, meta, body, comments=""):
        self.dir.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\n{yaml.safe_dump(meta, sort_keys=False)}---\n{body}\n" + (f"\n{comments}" if comments else ""))

    def fetch(self, ref):
        path = self._path(ref)
        if not path.exists():
            raise LookupError(f"ticket {ref} not found in {self.dir}")
        meta, body, _ = self._read(path)
        children = [f"file:{p.stem}" for p in sorted(self.dir.glob("*.md")) if self._read(p)[0].get("parent") == ref]
        status = meta.get("status", "new")
        _, _, comment_text = self._read(path)
        comments = [{"id": ts, "author": self.inst_user, "body": body.strip()}
                    for ts, body in re.findall(r"^## Comment (\S+)\n(.*?)(?=^## Comment |\Z)", comment_text, re.S | re.M)]
        return Ticket(ref=ref, instance=self.name, title=meta.get("title", path.stem), body=body, status=status,
                      priority=meta.get("priority"), assignee=user_id(meta.get("assignee")), url=str(path),
                      parent=meta.get("parent"), children=children, blocked_by=meta.get("blocked_by") or [],
                      closed=status in CLOSED, comments=comments, author=self.inst_user, is_epic=meta.get("type") == "epic")

    def me(self):
        return user_id(self.inst_user)

    def search(self):
        if not self.auto_import:
            return []
        return [f"file:{p.stem}" for p in sorted(self.dir.glob("*.md")) if self._read(p)[0].get("status", "new") == "new"]

    def create(self, title, body, parent=None, project=None):
        slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60] or "ticket"
        name, i = slug, 1
        while (self.dir / f"{name}.md").exists():
            i += 1
            name = f"{slug}-{i}"
        meta = {"title": title, "status": "new"} | ({"parent": parent} if parent else {})
        self._write(self.dir / f"{name}.md", meta, body)
        return f"file:{name}"

    def comment(self, ref, text):
        with self._path(ref).open("a") as f:
            f.write(f"\n## Comment {datetime.now(UTC).isoformat(timespec='seconds')}\n{text}\n")

    def emit(self, ref, event):
        meta, body, comments = self._read(self._path(ref))
        self._write(self._path(ref), meta | {"status": event}, body, comments)
