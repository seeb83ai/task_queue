import pytest
from playwright.sync_api import expect

from tq import store, web


@pytest.fixture
def server_url(env):
    db = store.connect(env / "tq.db")
    store.add_task(db, title="Plan me", source="user", state="planned")
    srv = web.start(env / "tq.db", host="127.0.0.1", port=0)
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_action_button_disabled_while_pending_and_enabled_after_error(page, server_url):
    held = []
    page.route("**/api/tasks/*/approve", lambda route: held.append(route))
    messages = []
    page.on("dialog", lambda d: (messages.append(d.message), d.accept()))
    page.goto(server_url)
    button = page.locator('[data-column="planned"] .card button[data-action="approve"]')
    button.click()
    expect(button).to_be_disabled()
    with page.expect_response("**/api/state"):
        pass  # next 3s poll re-renders the board
    expect(page.locator('[data-column="planned"] .card button[data-action="approve"]')).to_be_disabled()
    held[0].fulfill(status=400, json={"error": "boom"})
    expect(page.locator('[data-column="planned"] .card button[data-action="approve"]')).to_be_enabled()
    assert messages == ["boom"]
