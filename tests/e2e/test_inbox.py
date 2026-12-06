import pytest

from tq import actions, store, web


@pytest.fixture
def server_url(env):
    db = store.connect(env / "tq.db")
    actions.add(db, "Proposed by agent", proposed=True, source="agent:1")
    srv = web.start(env / "tq.db", host="127.0.0.1", port=0)
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_add_idea_from_input(page, server_url):
    page.goto(server_url)
    page.get_by_placeholder("Idea, ticket ref or URL").fill("Typed in the browser")
    page.keyboard.press("Enter")
    page.locator('[data-column="new"] .card', has_text="Typed in the browser").wait_for()


def test_accept_from_inbox(page, server_url):
    page.goto(server_url)
    card = page.locator('[data-column="proposed"] .card', has_text="Proposed by agent")
    card.get_by_role("button", name="accept").click()
    page.locator('[data-column="new"] .card', has_text="Proposed by agent").wait_for()
