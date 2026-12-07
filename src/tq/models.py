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
    comments: list = field(default_factory=list)   # [{"id", "author", "body"}], not part of the hash
    is_epic: bool = False
    author: str | None = None                       # platform user id of the creator, not part of the hash
    editors: list = field(default_factory=list)     # platform user ids of the last title and last body editor (None = unknown), not part of the hash

    @property
    def content_hash(self):
        data = [self.title, self.body, self.status, self.assignee, self.parent, sorted(self.blocked_by), self.closed]
        return hashlib.sha256(json.dumps(data).encode()).hexdigest()[:16]


@dataclass
class Comment:
    id: str                 # platform-prefixed, e.g. "i:12" (issue comment) or "r:34" (review comment)
    author: str
    is_bot: bool
    body: str
    created_at: str
    path: str | None = None
    line: int | None = None


@dataclass
class PRStatus:
    state: str              # open | merged | closed
    draft: bool
    ci: str                 # none | pending | green | red | infra
    approvals: int = 0
    changes_requested: bool = False
    open_threads: int = 0
    behind: bool = False
    conflict: bool = False
    new_comments: list = field(default_factory=list)
    sha: str | None = None  # head commit that state and ci refer to
