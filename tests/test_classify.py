import httpx
import pytest

from crawler.classify import classify, classify_error, extract

URL = "https://site.example/post"
LONG = " ".join(["word"] * 150)


def page(title="A post", body=LONG, head=""):
    html = f"<html><head><title>{title}</title>{head}</head><body><article><p>{body}</p></article></body></html>"
    return html.encode()


def outcome(body=None, status=200, url=URL, final_url=None):
    body = page() if body is None else body
    return classify(url, status, final_url or url, body, extract(body, "text/html"))


def test_extracts_title_description_and_text():
    content = extract(page(head='<meta name="description" content="About it">'), "text/html")

    assert (content.title, content.description) == ("A post", "About it")
    assert len(content.text.split()) == 150


def test_plain_text_takes_its_first_line_as_title():
    content = extract(b"\n# Notes\nbody", "text/plain")

    assert (content.title, content.text) == ("# Notes", "\n# Notes\nbody")


def test_unsupported_and_empty_bodies_extract_nothing():
    assert extract(b"%PDF-1.7", "application/pdf").text == ""
    assert extract(b"", "text/html").text == ""


@pytest.mark.parametrize(
    "status, expected",
    [(404, "dead"), (410, "dead"), (401, "login_required"), (403, "blocked"),
     (429, "blocked"), (999, "blocked"), (500, "error")],
)
def test_status_codes(status, expected):
    assert outcome(status=status) == expected


def test_content_bar():
    assert outcome() == "success"
    assert outcome(page(body="too short")) == "thin"
    assert outcome(page(title="")) == "thin"


def test_redirect_to_sign_in():
    assert outcome(final_url="https://accounts.google.com/v3/signin") == "login_required"
    assert outcome(final_url="https://site.example/login?next=/post") == "login_required"


def test_paywall_marker():
    head = '<script type="application/ld+json">{"isAccessibleForFree":false}</script>'

    assert outcome(page(head=head)) == "login_required"


def test_short_bot_check_and_soft_404_pages():
    assert outcome(page(title="Just a moment...", body="Checking")) == "blocked"
    assert outcome(page(title="Page not found", body="Sorry")) == "dead"


def test_long_article_about_captchas_is_still_success():
    assert outcome(page(title="How CAPTCHA works")) == "success"


def test_youtube_needs_a_real_description():
    url = "https://www.youtube.com/watch?v=x"
    real = page(body="footer links", head='<meta name="description" content="A talk on crawlers">')

    content = extract(real, "text/html", url)

    assert content.text == "A talk on crawlers"
    assert classify(url, 200, url, real, content) == "success"


@pytest.mark.parametrize(
    "generic",
    ["Enjoy the videos and music you love, upload", "Enjoy the videos and music that you love, upload",
     "Share your videos with friends, family and the world"],
)
def test_youtube_generic_description_is_thin(generic):
    url = "https://youtu.be/x"
    body = page(head=f'<meta name="description" content="{generic}">')

    content = extract(body, "text/html", url)

    assert content.text == ""
    assert classify(url, 200, url, body, content) == "thin"


def test_errors():
    assert classify_error(TimeoutError()) == "timeout"
    assert classify_error(httpx.ReadTimeout("slow")) == "timeout"
    assert classify_error(httpx.ConnectError("[Errno 8] nodename nor servname provided")) == "dead"
    assert classify_error(httpx.ConnectError("certificate verify failed")) == "error"


@pytest.mark.parametrize("title", ["SurveyMonkey Apply - Log in", "Sign in | Example", "Login"])
def test_log_in_page_by_title(title):
    assert outcome(page(title=title)) == "login_required"


def test_article_about_signing_in_is_still_success():
    assert outcome(page(title="How to sign in with OAuth")) == "success"


def test_cookie_notices_are_not_content():
    body = (
        "<html><head><title>Cart</title></head><body class='cookie-consent-open'>"
        f"<div id='onetrust-consent-sdk'><p>{LONG}</p></div>"
        f"<div class='cookie-banner'><p>{LONG}</p></div>"
        "<main><article><p>Your basket is empty today.</p></article></main></body></html>"
    ).encode()

    text = extract(body, "text/html").text

    assert "basket" in text and "word" not in text


@pytest.mark.parametrize(
    "notice",
    ["JavaScript is disabled. We need to verify that you're not a robot.",
     "Performing security verification", "Checking your browser before accessing"],
)
def test_bot_check_text_without_a_telling_title(notice):
    assert outcome(page(title="", body=notice)) == "blocked"


def listing(items):
    rows = "".join(f"<div><a href='/p/{n}'>Person {n}</a> <span>Professor</span></div>" for n in range(items))
    return f"<html><head><title>Faculty</title></head><body><main><p>Our faculty.</p>{rows}</main></body></html>".encode()


def test_long_main_content_is_used_when_the_extractor_drops_it(monkeypatch):
    monkeypatch.setattr("trafilatura.extract", lambda *a, **k: "Our faculty.")

    assert len(extract(listing(200), "text/html").text.split()) >= 500


def test_short_main_content_is_not_padded_with_page_furniture(monkeypatch):
    monkeypatch.setattr("trafilatura.extract", lambda *a, **k: "Our faculty.")

    assert extract(listing(20), "text/html").text == "Our faculty."


def test_recall_pass_is_used_when_the_default_comes_up_short(monkeypatch):
    monkeypatch.setattr("trafilatura.extract", lambda *a, **k: LONG if k.get("favor_recall") else "few words")

    assert extract(listing(3), "text/html").text == LONG


def test_paywall_tag_on_a_listed_item_does_not_lock_the_page():
    head = (
        '<script type="application/ld+json">{"@graph":[{"@type":"ItemList","itemListElement":'
        '[{"item":{"@type":"Course","isAccessibleForFree":false}}]}]}</script>'
    )

    assert outcome(page(head=head)) == "success"


@pytest.mark.parametrize(
    "title, notice, expected",
    [
        ("Jotform - Form is missing", "Oops, it looks like this form is missing!", "dead"),
        ("at", "Access to this job is now unavailable.", "dead"),
        ("", "This site is temporarily unavailable. Please try again later.", "error"),
        ("Microsoft Teams", "Oops, unknown error! Retry", "error"),
        ("Amazon.in", "Click the button below to continue shopping", "blocked"),
    ],
)
def test_error_screens_are_not_reachable_pages(title, notice, expected):
    assert outcome(page(title=title, body=notice)) == expected


def test_empty_page_after_a_redirect_to_another_site_is_an_error():
    assert outcome(b"<html><body></body></html>", final_url="https://ads.invalid/x") == "error"


@pytest.mark.parametrize(
    "notice",
    [
        "You are not logged in. Please Login",
        "The question is why. Create your account to unlock 80 hours of courses. Sign in or register",
    ],
)
def test_short_page_that_asks_for_sign_in_needs_login(notice):
    assert outcome(page(body=notice)) == "login_required"
