import pytest

from tq.platforms.files import Files


@pytest.fixture
def tracker(tmp_path):
    return Files("files", {"type": "files", "path": str(tmp_path / "tickets"), "import": True})


def test_create_fetch_comment_emit(tracker, tmp_path):
    ref = tracker.create("Rate limiting for API", "Body text", parent=None)
    assert ref == "file:rate-limiting-for-api"
    assert tracker.create("Rate limiting for API", "again", parent=None) == "file:rate-limiting-for-api-2"
    sub = tracker.create("Sub", "s", parent=ref)

    t = tracker.fetch(ref)
    assert (t.ref, t.instance, t.title, t.body, t.status, t.closed) == (ref, "files", "Rate limiting for API", "Body text", "new", False)
    assert tracker.fetch(sub).parent == ref and tracker.fetch(ref).children == [sub]

    before = t.content_hash
    tracker.comment(ref, "Plan: do it")
    assert "Plan: do it" in (tmp_path / "tickets" / "rate-limiting-for-api.md").read_text()
    tracker.emit(ref, "in_progress")
    t = tracker.fetch(ref)
    assert t.status == "in_progress" and t.content_hash != before
    tracker.emit(ref, "done")
    assert tracker.fetch(ref).closed


def test_search_returns_new_tickets(tracker):
    a = tracker.create("A", "", parent=None)
    b = tracker.create("B", "", parent=None)
    tracker.emit(b, "in_progress")
    assert tracker.search() == [a]


def test_handwritten_ticket(tracker, tmp_path):
    (tmp_path / "tickets").mkdir(parents=True, exist_ok=True)
    (tmp_path / "tickets" / "idea.md").write_text("---\ntitle: Idea\npriority: P1\nblocked_by: [file:other]\n---\nText\n")
    t = tracker.fetch("file:idea")
    assert (t.title, t.priority, t.blocked_by, t.body, t.status) == ("Idea", "P1", ["file:other"], "Text", "new")


def test_unknown_ticket(tracker):
    with pytest.raises(LookupError):
        tracker.fetch("file:nope")


def test_files_me_and_assignee_share_one_format(tmp_path):
    (tmp_path / "a.md").write_text("---\ntitle: A\nassignee: SAM\n---\nb\n")
    t = Files("f", {"path": str(tmp_path), "user": "Sam@Example.com"})
    assert t.me() == t.fetch("file:a").assignee == "sam"


def test_ref_outside_ticket_dir_is_rejected(tracker, tmp_path):
    secret = tmp_path / "secret.md"
    secret.write_text("---\ntitle: Secret\n---\nx\n")
    before = secret.read_bytes()
    for ref in ["file:../secret", f"file:{tmp_path / 'secret'}"]:
        with pytest.raises(LookupError):
            tracker.fetch(ref)
        with pytest.raises(LookupError):
            tracker.comment(ref, "x")
        with pytest.raises(LookupError):
            tracker.emit(ref, "done")
    assert secret.read_bytes() == before
