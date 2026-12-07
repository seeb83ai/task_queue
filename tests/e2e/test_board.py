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
    href = page.locator('link[rel="icon"]').get_attribute("href")
    assert href.startswith("data:image/svg+xml")


def test_column_scroll_survives_refresh(page, env):
    db = store.connect(env / "tq.db")
    for i in range(40):
        store.add_task(db, title=f"Proposed {i}", source="user", state="proposed")
    srv = web.start(env / "tq.db", host="127.0.0.1", port=0)
    try:
        page.goto(f"http://127.0.0.1:{srv.server_port}")
        cards = page.locator('[data-column="proposed"] .cards')
        page.locator('[data-column="proposed"] .card').first.wait_for()
        cards.evaluate("el => { el.scrollTop = el.scrollHeight; el.dataset.old = '1'; }")
        assert cards.evaluate("el => el.scrollTop") > 0
        page.wait_for_function("() => !document.querySelector('[data-column=\"proposed\"] .cards').dataset.old")
        assert cards.evaluate("el => el.scrollTop") > 0
    finally:
        srv.shutdown()
