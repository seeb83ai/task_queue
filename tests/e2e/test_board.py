import pytest

from tq import store, web


@pytest.fixture
def server_url(env):
    db = store.connect(env / "tq.db")
    store.add_task(db, title="Visible idea", source="user", state="new")
    srv = web.start(env / "tq.db", host="127.0.0.1", port=0)
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_board_shows_task_in_new_column(page, server_url):
    page.goto(server_url)
    page.locator('[data-column="new"] .card', has_text="Visible idea").wait_for()
