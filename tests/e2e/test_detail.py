import pytest

from tq import store, web


@pytest.fixture
def server_url(env):
    db = store.connect(env / "tq.db")
    store.add_task(db, title="Planned work", source="user", state="planned", plan_md="---\nprs: []\n---\n## Spec\nThe plan text\n")
    srv = web.start(env / "tq.db", host="127.0.0.1", port=0)
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_detail_shows_plan_and_actions_work(page, server_url):
    page.goto(server_url)
    page.locator(".card", has_text="Planned work").click()
    detail = page.locator("#detail")
    detail.get_by_text("The plan text").wait_for()
    detail.locator("select[name=priority]").select_option("P0")
    page.locator('[data-column="planned"] .card', has_text="P0").wait_for()
    page.once("dialog", lambda d: d.accept())
    detail.get_by_role("button", name="cancel").click()
    page.locator('[data-column="planned"] .card').wait_for(state="detached")


def test_agents_and_prs_views(page, server_url):
    page.goto(server_url + "/#agents")
    page.locator("#agents").get_by_text("No agents running").wait_for()
    assert not page.locator("#board").is_visible()
    page.goto(server_url + "/#prs")
    page.locator("#prs").get_by_text("No open PRs").wait_for()
