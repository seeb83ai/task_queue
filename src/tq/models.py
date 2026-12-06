"""Data passed between platforms and steps. Steps never see platform details."""
import hashlib
import json
from dataclasses import dataclass, field


@dataclass
class Ticket:
    ref: str
    instance: str
    title: str
    body: str = ""
    status: str = "new"
    priority: str | None = None
    assignee: str | None = None
    url: str = ""
    parent: str | None = None
    children: list = field(default_factory=list)
    blocked_by: list = field(default_factory=list)
    closed: bool = False

    @property
    def content_hash(self):
        data = [self.title, self.body, self.status, self.assignee, self.parent, sorted(self.blocked_by), self.closed]
        return hashlib.sha256(json.dumps(data).encode()).hexdigest()[:16]
