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


def test_link_chips_open_ticket_and_pr_without_opening_detail(page, env, cfg):
    db = store.connect(env / "tq.db")
    tid = store.add_task(db, title="Linked", source="user", state="new", instance="github", ext_ref="o/r#5")
    db.execute("INSERT INTO prs (task_id, key, repo, number, url, state) VALUES (?, 'k', 'api', 12, ?, 'ready')",
               (tid, "https://github.com/o/r/pull/12"))
    db.commit()
    srv = web.start(env / "tq.db", host="127.0.0.1", port=0, cfg=cfg)
    try:
        page.goto(f"http://127.0.0.1:{srv.server_port}")
        card = page.locator(".card", has_text="Linked")
        card.wait_for()
        ticket = card.locator("a.chip", has_text="o/r#5")
        assert ticket.get_attribute("href") == "https://github.com/o/r/issues/5"
        assert card.locator("a.chip", has_text="api#12").get_attribute("href") == "https://github.com/o/r/pull/12"
        with page.expect_popup() as popup:
            ticket.click()
        popup.value.close()
        assert page.locator("#detail").is_hidden()
    finally:
        srv.shutdown()
