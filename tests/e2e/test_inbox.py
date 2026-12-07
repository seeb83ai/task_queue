import pytest

from tq import actions, store, web


@pytest.fixture
def server_url(env, cfg):
    db = store.connect(env / "tq.db")
    actions.add(db, "Proposed by agent", proposed=True, source="agent:1")
    srv = web.start(env / "tq.db", host="127.0.0.1", port=0, cfg=cfg)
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


def test_add_with_repo_and_priority(page, server_url):
    page.goto(server_url)
    page.locator('select[name="repo"]').select_option("api")
    page.locator('select[name="priority"]').select_option("P1")
    page.get_by_placeholder("Idea, ticket ref or URL").fill("With repo")
    page.keyboard.press("Enter")
    card = page.locator('[data-column="new"] .card', has_text="With repo")
    card.wait_for()
    assert "api" in card.locator(".chip.repo").inner_text() and "P1" in card.locator(".prio").inner_text()
