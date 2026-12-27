"""The chat page in a real browser against the preview's made-up API (tests/preview_webapp.py, 11.278): the welcome of an empty chat, the Copy button, the
site name after a source, and the waiting text before the first words. No AWS, no model: invented data only."""
import pytest

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

import preview_webapp  # noqa: E402  (tests/preview_webapp.py)


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    web_origin, api, process = preview_webapp.start(tmp_path_factory.mktemp("web"))
    api.slow_seconds = 1.5
    yield web_origin
    process.terminate()
    api.server.shutdown()


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as playwright:
        try:
            launched = playwright.chromium.launch(channel="chrome", headless=True)
        except Exception as error:  # no Chrome here
            pytest.skip(f"Chrome could not be started: {str(error)[:80]}")
        yield launched
        launched.close()


@pytest.fixture
def page(browser, site):
    context = browser.new_context(viewport={"width": 1280, "height": 800}, permissions=["clipboard-read", "clipboard-write"])
    page = context.new_page()
    page.goto(f"{site}/callback?code=alice")
    expect(page.locator("#app")).to_be_visible()
    yield page
    context.close()


def open_first_chat(page):
    page.get_by_role("button", name="what is speculative decoding").first.click()
    expect(page.locator(".answer-body")).to_be_visible()


def test_an_empty_chat_welcomes_with_the_number_of_bookmarks_in_the_knowledge_and_a_way_to_the_list(page):
    welcome = page.locator(".welcome")
    expect(welcome).to_be_visible()  # the page opens on an empty chat
    expect(welcome).to_contain_text("Ask about your bookmarks")
    expect(welcome).to_contain_text("3 bookmarks are in your knowledge.")  # the preview's list has 3 indexed
    open_first_chat(page)
    expect(page.locator(".welcome")).to_have_count(0)  # an open chat has no welcome
    page.click("#new-chat")
    expect(page.locator(".welcome")).to_be_visible()
    page.click(".welcome-link")
    expect(page.locator("#bookmarks-panel")).to_be_visible()
    page.click("#close-bookmarks")
    expect(page.locator(".welcome")).to_be_visible()  # back on the empty chat


def test_the_copy_button_puts_the_answer_with_its_page_links_on_the_clipboard_and_shows_a_tick(page):
    open_first_chat(page)
    copy = page.get_by_role("button", name="Copy answer")
    copy.click()
    expect(page.get_by_role("button", name="Copied")).to_be_visible()
    text = page.evaluate("navigator.clipboard.readText()")
    assert "draft model" in text and "[1](https://example.com/speculative)" in text  # Markdown, with the links
    expect(page.get_by_role("button", name="Copy answer")).to_be_visible(timeout=4000)  # the tick goes back to the copy icon


def test_a_source_shows_its_site_in_grey_but_an_uploaded_pdf_shows_none(page):
    open_first_chat(page)
    items = page.locator(".sources li")
    expect(items.nth(0)).to_contain_text("example.com")
    expect(items.nth(0).locator(".source-site")).to_have_text("example.com")
    expect(items.nth(2).locator(".source-site")).to_have_count(0)  # the uploaded PDF


def test_the_waiting_text_shows_until_the_first_words_and_then_goes(page):
    page.fill("#input", "a slow question")
    page.press("#input", "Enter")
    waiting = page.locator(".note.pulse")
    expect(waiting).to_be_visible()
    expect(waiting).to_have_text("Searching your pages…")
    expect(page.locator(".answer-body")).to_contain_text("Speculative decoding", timeout=8000)
    expect(page.locator(".note.pulse")).to_have_count(0)  # the first words removed it
    expect(page.get_by_role("button", name="Copy answer")).to_be_visible()  # the Copy button only after the answer is complete


def open_chat_menu(page, title):
    row = page.locator(".session", has=page.get_by_role("button", name=title, exact=True))
    row.hover()
    row.get_by_role("button", name="Chat options").click()


def test_a_chat_can_be_pinned_from_its_menu_and_goes_to_the_pinned_section_and_back(page):
    pinned = page.locator("#pinned-list")
    expect(pinned.get_by_role("button", name="FastAPI path order")).to_be_visible()  # the preview starts with one pinned chat
    expect(page.locator("#sessions").get_by_role("button", name="FastAPI path order")).to_have_count(0)  # and it is not in Recents too
    open_chat_menu(page, "what is speculative decoding")
    page.get_by_role("menuitem", name="Pin", exact=True).click()
    expect(pinned.get_by_role("button", name="what is speculative decoding")).to_be_visible()
    expect(page.locator("#sessions").get_by_role("button", name="what is speculative decoding")).to_have_count(0)
    open_chat_menu(page, "what is speculative decoding")
    expect(page.get_by_role("menuitem", name="Unpin", exact=True)).to_be_visible()
    page.get_by_role("menuitem", name="Unpin", exact=True).click()
    expect(page.locator("#sessions").get_by_role("button", name="what is speculative decoding")).to_be_visible()
    expect(pinned.get_by_role("button", name="what is speculative decoding")).to_have_count(0)
    open_chat_menu(page, "FastAPI path order")  # archiving a pinned chat unpins it
    page.get_by_role("menuitem", name="Archive", exact=True).click()
    expect(page.locator("#pinned")).to_be_hidden()
    page.check("#show-archived")
    open_chat_menu(page, "FastAPI path order")
    expect(page.get_by_role("menuitem", name="Pin", exact=True)).to_have_count(0)  # an archived chat has no Pin item
    page.get_by_role("menuitem", name="Unarchive", exact=True).click()
    page.uncheck("#show-archived")
    expect(page.locator("#sessions").get_by_role("button", name="FastAPI path order")).to_be_visible()  # back, in Recents: it was unpinned by the archive
    expect(page.locator("#pinned")).to_be_hidden()
