"""The chat page in a real browser against the preview's made-up API (tests/preview_webapp.py, 11.278): the welcome of an empty chat, the Copy button, the
site name after a source, and the waiting text before the first words. No AWS, no model: invented data only."""
import pytest

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

import browser_choice  # noqa: E402  (tests/browser_choice.py: E2E_BROWSER=firefox|webkit, Chrome by default)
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
            launched = browser_choice.launch(playwright)
        except Exception as error:  # no Chrome here
            pytest.skip(f"Chrome could not be started: {str(error)[:80]}")
        yield launched
        launched.close()


@pytest.fixture
def page(browser, site):
    context = browser.new_context(**browser_choice.desktop_options(clipboard=True))
    page = context.new_page()
    page.goto(f"{site}/callback?code=alice")
    expect(page.locator("#app")).to_be_visible()
    yield page
    context.close()


def open_first_chat(page):
    page.get_by_role("button", name="what is speculative decoding").first.click()
    expect(page.locator(".answer-body")).to_be_visible()


def test_an_empty_chat_welcomes_with_the_number_of_bookmarks_and_files_in_the_knowledge_base_and_a_way_to_both_lists(page):
    welcome = page.locator(".welcome")
    expect(welcome).to_be_visible()  # the page opens on an empty chat
    expect(welcome).to_contain_text("Ask about your bookmarks & files")
    expect(welcome).to_contain_text("3 bookmarks are in your knowledge base.")  # the preview's list has 3 indexed
    expect(welcome).to_contain_text("1 file is in your knowledge base.")  # and 2 uploaded files, one of them still waiting
    open_first_chat(page)
    expect(page.locator(".welcome")).to_have_count(0)  # an open chat has no welcome
    page.click("#new-chat")
    expect(page.locator(".welcome")).to_be_visible()
    page.click(".welcome-link")
    expect(page.locator("#bookmarks-panel")).to_be_visible()
    page.click("#close-bookmarks")
    expect(page.locator(".welcome")).to_be_visible()  # back on the empty chat
    page.get_by_role("button", name="Open My files").click()
    expect(page.locator("#files-panel")).to_be_visible()
    page.click("#close-files")
    expect(page.locator(".welcome")).to_be_visible()


def test_the_copy_button_puts_the_answer_with_its_page_links_on_the_clipboard_and_shows_a_tick(page):
    open_first_chat(page)
    copy = page.get_by_role("button", name="Copy answer")
    copy.click()
    expect(page.get_by_role("button", name="Copied")).to_be_visible()
    if browser_choice.NAME != "webkit":  # WebKit does not let a script read the clipboard back; there the tick (shown after the write succeeded) is all that can be checked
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


def open_usage(page):
    page.click("#account-menu-button")
    page.get_by_role("menuitem", name="Usage", exact=True).click()


def test_usage_is_an_account_menu_item_that_opens_a_popup_with_bars_and_renewal_times(page):
    open_usage(page)
    dialog = page.locator("#usage-dialog")
    expect(dialog).to_be_visible()
    expect(page.locator("#account-menu")).to_be_hidden()  # choosing the item closed the menu
    expect(dialog.locator("h3")).to_have_text(["Chat", "Bookmarks sent for indexing", "File uploads"])
    chat = dialog.locator(".usage-group").first
    expect(chat.locator(".usage-label")).to_have_text(["This hour", "Today"])
    expect(chat.locator(".usage-percent")).to_have_text(["42%", "30%"])
    bar = chat.get_by_role("progressbar").first
    expect(bar).to_have_attribute("aria-valuenow", "42")
    expect(bar).to_have_attribute("title", "42,000 of 100,000 tokens")  # the exact numbers on hover
    expect(chat.locator(".usage-renew").first).to_contain_text("Renews in 41 min")
    classes = page.eval_on_selector_all(".usage-fill", "nodes => nodes.map(n => n.className)")
    assert classes == ["usage-fill ok", "usage-fill ok", "usage-fill warn", "usage-fill ok", "usage-fill full"]  # 42, 30, 87, 17 and 100 percent
    assert page.evaluate("document.querySelector('.usage-fill').style.width") == "42%"


def test_the_usage_popup_closes_with_its_button_escape_and_a_click_outside(page):
    dialog = page.locator("#usage-dialog")
    open_usage(page)
    page.click("#usage-close")
    expect(dialog).to_be_hidden()
    open_usage(page)
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    open_usage(page)
    page.mouse.click(5, 400)  # the dimmed area
    expect(dialog).to_be_hidden()


def test_when_usage_cannot_be_read_the_popup_says_so_and_shows_no_bars(page, site):
    api = preview_webapp.LAST_API
    api.usage_status = 503
    try:
        open_usage(page)
        expect(page.locator(".usage-message")).to_have_text("Usage is not available right now.")
        expect(page.locator(".usage-row")).to_have_count(0)
    finally:
        api.usage_status = 200


def test_on_a_phone_the_chat_menu_opens_in_front_of_the_drawer_and_its_items_can_be_tapped(browser, site):
    context = browser.new_context(**browser_choice.phone_options())  # the sidebar is a drawer here (z-index 30)
    page = context.new_page()
    page.goto(f"{site}/callback?code=alice")
    expect(page.locator("#app")).to_be_visible()
    expect(page.locator("#sidebar-expand .icon-phone")).to_be_visible()  # a phone shows three lines on the open button ...
    expect(page.locator("#sidebar-expand .icon-wide")).to_be_hidden()
    page.tap("#sidebar-expand")
    expect(page.locator("#sidebar")).to_be_visible()
    open_chat_menu(page, "what is speculative decoding")
    menu = page.locator("#session-menu")
    expect(menu).to_be_visible()
    box = menu.bounding_box()
    in_front = page.evaluate("([x, y]) => document.getElementById('session-menu').contains(document.elementFromPoint(x, y))", [box["x"] + box["width"] / 2, box["y"] + 12])
    assert in_front, "the drawer covers the menu"
    page.get_by_role("menuitem", name="Pin", exact=True).tap()
    expect(page.locator("#pinned-list").get_by_role("button", name="what is speculative decoding")).to_be_visible()
    context.close()


def test_on_a_wide_window_the_open_button_keeps_the_panel_icon_not_the_three_lines(page):
    shown = page.evaluate("(sel) => getComputedStyle(document.querySelector(sel)).display", "#sidebar-expand .icon-phone")
    assert shown == "none"
    assert page.evaluate("(sel) => getComputedStyle(document.querySelector(sel)).display", "#sidebar-expand .icon-wide") != "none"


TALL = "() => { const box = document.getElementById('messages'); const pad = document.createElement('div'); pad.id = 'test-pad'; pad.style.height = '3000px'; box.append(pad); box.scrollTop = 0; }"
AT_BOTTOM = "() => { const box = document.getElementById('messages'); return box.scrollHeight - box.scrollTop - box.clientHeight < 80; }"


def check_the_jump_button(page):
    button = page.locator("#jump-down")
    open_first_chat(page)
    expect(button).to_be_hidden()  # a short chat is at its bottom
    page.evaluate(TALL)  # a long chat, scrolled to its top
    expect(button).to_be_visible()
    box, composer = button.bounding_box(), page.locator(".composer-box").bounding_box()
    assert box["y"] + box["height"] <= composer["y"], "the button sits above the message bar"
    page.evaluate("() => { const box = document.getElementById('messages'); box.scrollTop = box.scrollHeight - box.clientHeight - 40; }")
    expect(button).to_be_hidden()  # within 80 px of the bottom: no button
    page.evaluate("() => { document.getElementById('messages').scrollTop = 0; }")
    expect(button).to_be_visible()
    button.click() if page.viewport_size["width"] > 700 else button.tap()
    page.wait_for_function(AT_BOTTOM)  # it scrolled to the bottom (smoothly)
    expect(button).to_be_hidden()
    page.evaluate("() => { document.getElementById('test-pad').remove(); }")


def test_on_a_wide_window_the_arrow_button_shows_when_the_chat_is_scrolled_up_and_takes_you_to_the_bottom(page):
    expect(page.locator("#jump-down")).to_be_hidden()  # the welcome page never shows it
    check_the_jump_button(page)
    page.click("#new-chat")
    expect(page.locator(".welcome")).to_be_visible()
    expect(page.locator("#jump-down")).to_be_hidden()


def test_on_a_phone_the_arrow_button_shows_when_the_chat_is_scrolled_up_and_takes_you_to_the_bottom(browser, site):
    context = browser.new_context(**browser_choice.phone_options())
    page = context.new_page()
    page.goto(f"{site}/callback?code=alice")
    expect(page.locator("#app")).to_be_visible()
    page.tap("#sidebar-expand")
    page.get_by_role("button", name="what is speculative decoding").first.tap()  # a chat opened from the drawer: it closes
    expect(page.locator(".answer-body")).to_be_visible()
    check_the_jump_button_phone(page)
    context.close()


def check_the_jump_button_phone(page):
    button = page.locator("#jump-down")
    expect(button).to_be_hidden()
    page.evaluate(TALL)
    expect(button).to_be_visible()
    box, composer = button.bounding_box(), page.locator(".composer-box").bounding_box()
    assert box["y"] + box["height"] <= composer["y"]
    button.tap()
    page.wait_for_function(AT_BOTTOM)
    expect(button).to_be_hidden()


def open_extension_guide(page):
    page.click("#account-menu-button")
    page.get_by_role("menuitem", name="Get the extension", exact=True).click()
    expect(page.locator("#extension-dialog")).to_be_visible()


def check_the_pictures_load(page, count):
    """Every step picture of the open guide is on the page, has a description and really loaded (it has a width)."""
    pictures = page.locator("#extension-panel img")
    assert pictures.count() == count, pictures.count()
    for i in range(count):
        picture = pictures.nth(i)
        picture.scroll_into_view_if_needed()
        assert picture.get_attribute("alt")
        page.wait_for_function("(el) => el.complete && el.naturalWidth > 100", arg=picture.element_handle())
    expect(page.locator("#extension-panel a.extension-shot").first).to_have_attribute("target", "_blank")


def check_the_extension_guide(page, tap=False):
    open_extension_guide(page)
    tabs = page.locator("#extension-tabs").get_by_role("tab")
    expect(tabs).to_have_text(["Firefox", "Chrome"])  # the two browsers, Firefox first
    panel = page.locator("#extension-panel")
    page.get_by_role("tab", name="Firefox").click() if not tap else page.get_by_role("tab", name="Firefox").tap()
    expect(page.get_by_role("tab", name="Firefox")).to_have_attribute("aria-selected", "true")
    expect(panel).to_contain_text("Click Add.")
    expect(panel).to_contain_text("Allow access")
    expect(panel).not_to_contain_text("Load unpacked")
    check_the_pictures_load(page, 8)
    expect(panel.get_by_role("link", name="Download for Firefox")).to_have_attribute("href", "/firefox/bookmarkqa.xpi")
    page.get_by_role("tab", name="Chrome").click() if not tap else page.get_by_role("tab", name="Chrome").tap()
    expect(page.get_by_role("tab", name="Chrome")).to_have_attribute("aria-selected", "true")
    expect(panel).to_contain_text("Load unpacked")
    expect(panel).not_to_contain_text("Allow access")
    check_the_pictures_load(page, 7)
    link = panel.get_by_role("link", name="Download for Chrome")
    expect(link).to_have_attribute("href", "/chrome/bookmarkqa-chrome.zip")
    expect(link).to_have_attribute("download", "")
    for heading in ("What it does", "Install", "First set-up", "Using it"):
        expect(panel.get_by_role("heading", name=heading)).to_be_visible()
    page.click("#extension-close")
    expect(page.locator("#extension-dialog")).to_be_hidden()


def test_get_the_extension_is_in_the_account_menu_and_shows_a_guide_for_firefox_and_for_chrome(page):
    check_the_extension_guide(page)
    open_extension_guide(page)  # Escape and a click on the dimmed area close it too
    page.keyboard.press("Escape")
    expect(page.locator("#extension-dialog")).to_be_hidden()
    open_extension_guide(page)
    page.mouse.click(5, 5)
    expect(page.locator("#extension-dialog")).to_be_hidden()
    open_extension_guide(page)  # arrow keys move between the browsers
    page.get_by_role("tab", name="Firefox").click()
    page.keyboard.press("ArrowDown")
    expect(page.get_by_role("tab", name="Chrome")).to_have_attribute("aria-selected", "true")


def test_get_the_extension_works_on_a_phone_with_the_browsers_as_tabs_on_top(browser, site):
    context = browser.new_context(**browser_choice.phone_options())
    page = context.new_page()
    page.goto(f"{site}/callback?code=alice")
    expect(page.locator("#app")).to_be_visible()
    page.tap("#sidebar-expand")
    page.tap("#account-menu-button")
    page.get_by_role("menuitem", name="Get the extension", exact=True).tap()
    expect(page.locator("#extension-dialog")).to_be_visible()
    first, second = page.get_by_role("tab").nth(0).bounding_box(), page.get_by_role("tab").nth(1).bounding_box()
    assert first["y"] == second["y"] and first["x"] < second["x"], "on a phone the two browsers sit side by side at the top"
    check_extension_text = page.locator("#extension-panel")
    page.get_by_role("tab", name="Chrome").tap()
    expect(check_extension_text).to_contain_text("Load unpacked")
    dialog = page.locator("#extension-dialog").bounding_box()
    assert dialog["x"] >= 0 and dialog["x"] + dialog["width"] <= 390, "the popup fits the phone's width"
    context.close()


def test_the_privacy_page_opens_without_script_or_policy_errors_says_what_is_sent_and_is_linked_from_the_extension_popup(page):
    problems = []
    page.on("pageerror", lambda error: problems.append(str(error)))
    page.on("console", lambda message: message.type == "error" and problems.append(message.text))
    open_extension_guide(page)
    link = page.locator("#extension-panel").get_by_role("link", name="Privacy policy")
    expect(link).to_have_attribute("href", "/privacy")
    base = page.url.split("/callback")[0].rstrip("/")
    page.goto(f"{base}/privacy")
    expect(page.get_by_role("heading", name="BookmarkQA privacy policy")).to_be_visible()
    text = page.locator("main.doc").inner_text()
    for must_say in ("web address and its name", "never creates, edits, moves or deletes", "Pinecone", "OpenRouter", "Cloudflare", "Delete my account", "not sold"):
        assert must_say in text or must_say.replace("not sold", "is not sold") in text, must_say
    assert page.locator("main.doc a").count() >= 2
    page.wait_for_timeout(300)
    assert problems == [], problems


def test_the_app_and_the_privacy_page_have_a_tab_icon_and_every_icon_address_gives_a_real_image(page):
    base = page.url.split("/callback")[0].rstrip("/")
    for path in ("", "/privacy"):
        page.goto(f"{base}{path}" if path else f"{base}/")
        links = page.eval_on_selector_all("link[rel~='icon'], link[rel='apple-touch-icon']", "(nodes) => nodes.map((n) => [n.getAttribute('rel'), n.getAttribute('href')])")
        assert sorted(href for _, href in links) == ["/apple-touch-icon.png", "/favicon.ico", "/favicon.svg"], links
        for _, href in links:
            response = page.request.get(f"{base}{href}")
            assert response.status == 200, href
            kind = response.headers["content-type"]
            assert kind.startswith("image/"), (href, kind)  # not the app's HTML page, which is what a missing file gets on the public site
            assert len(response.body()) > 100, href
