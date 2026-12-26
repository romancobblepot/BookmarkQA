import asyncio
import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from crawler import github
from crawler.classify import classify, classify_error, extract
from crawler.crawl import CONFIG, climb, limits, run
from crawler.fetchers import Raw, open_ladder, variant

LONG = " ".join(["word"] * 150)
PAGE = f"<html><head><title>Ok</title></head><body><article><p>{LONG}</p></article></body></html>"
FAST = {**CONFIG, "ladder": ["plain_get", "browser_headers"], "host_delay_s": 0, "backoff_s": 0}


def crawl(tmp_path, handler, url="https://site.example/a", config=FAST):
    database = tmp_path / "crawler.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE bookmarks (url TEXT PRIMARY KEY, title TEXT, folder TEXT, category TEXT)")
        connection.execute("INSERT INTO bookmarks VALUES (?, '', 'Bar', NULL)", (url,))
    run(database, iteration=2, config=config, transport=httpx.MockTransport(handler))
    db = sqlite3.connect(database)
    attempts = db.execute("SELECT strategy, outcome FROM attempts ORDER BY id").fetchall()
    return db.execute("SELECT outcome, strategy FROM pages").fetchone(), attempts


def test_blocked_url_climbs_to_the_next_rung(tmp_path):
    def handler(request):
        if "Mozilla" in request.headers["user-agent"]:
            return httpx.Response(200, html=PAGE)
        return httpx.Response(403)

    page, attempts = crawl(tmp_path, handler)

    assert page == ("success", "browser_headers")
    assert attempts == [("plain_get", "blocked"), ("browser_headers", "success")]


def test_success_and_login_required_stop_at_the_first_rung(tmp_path):
    page, attempts = crawl(tmp_path, lambda request: httpx.Response(401))

    assert page == ("login_required", "plain_get")
    assert len(attempts) == 1


def test_the_best_result_is_kept(tmp_path):
    def handler(request):
        return httpx.Response(500 if "Mozilla" in request.headers["user-agent"] else 403)

    page, _ = crawl(tmp_path, handler)

    assert page == ("blocked", "plain_get")


def test_github_thin_page_falls_back_to_the_raw_readme(tmp_path):
    def handler(request):
        if request.url.host == "raw.githubusercontent.com":
            return httpx.Response(200, text=LONG, headers={"content-type": "text/plain"})
        return httpx.Response(200, html="<html><head><title>o/r</title></head><body><nav>menu</nav></body></html>")

    page, attempts = crawl(
        tmp_path, handler, url="https://github.com/o/r",
        config={**FAST, "ladder": ["plain_get", "github_raw"]},
    )

    assert page == ("success", "github_raw")
    assert attempts == [("plain_get", "thin"), ("github_raw", "success")]


@pytest.mark.parametrize(
    "url, raw",
    [
        ("https://github.com/o/r", "https://raw.githubusercontent.com/o/r/HEAD/README.md"),
        ("https://github.com/o/r/blob/main/a/b.ipynb", "https://raw.githubusercontent.com/o/r/main/a/b.ipynb"),
        ("https://github.com/o", None),
        ("https://github.com/topics/rag", None),
        ("https://site.example/o/r", None),
    ],
)
def test_github_raw_url(url, raw):
    assert github.raw_url(url) == raw


def test_github_text_is_the_readme_without_menus():
    body = (
        "<html><head><title>o/r</title></head><body><nav><p>Sign in Products</p></nav>"
        f"<article class='markdown-body entry-content'><p>{LONG}</p></article></body></html>"
    ).encode()

    assert extract(body, "text/html", "https://github.com/o/r").text == LONG


def test_github_repo_without_a_readme_in_the_page_has_no_text():
    body = f"<html><head><title>o/r: captcha solver</title></head><body><nav><p>{LONG}</p></nav></body></html>".encode()
    url = "https://github.com/o/r"

    content = extract(body, "text/html", url)

    assert content.text == ""
    assert classify(url, 200, url, body, content) == "thin"


def test_notebook_text_is_its_cells():
    notebook = json.dumps({"cells": [{"source": ["# Title\n", "one"]}, {"source": "two"}]}).encode()

    content = extract(notebook, "text/plain", "https://github.com/o/r/blob/main/n.ipynb")

    assert content.text == "# Title\none\n\ntwo"
    assert content.title == "o/r/blob/main/n.ipynb"


class Server(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("content-type", "text/html")
        self.end_headers()
        app = (
            "<html><head><title>App</title></head><body><article id='root'></article>"
            f"<script>document.getElementById('root').innerHTML = '<p>{LONG}</p>'</script></body></html>"
        )
        check = (
            "<html><head><title>Just a moment...</title></head><body><p>Performing security verification</p>"
            f"<script>setTimeout(() => {{ document.title = 'Ok'; document.body.innerHTML = '<article><p>{LONG}</p></article>' }}, 5500)</script>"
            "</body></html>"
        )
        shell = "<html><head><title>Notebook</title></head><body><p>menu</p><iframe src='/'></iframe></body></html>"
        toggle = (
            "<html><head><title>Notes</title></head><body><article id='a'>"
            "<div role='button' aria-label='Open' aria-expanded='false' onclick=\"this.setAttribute('aria-expanded','true');"
            f"document.getElementById('a').insertAdjacentHTML('beforeend','<p>{LONG}</p>')\">section</div></article></body></html>"
        )
        pages = {"/app": app, "/check": check, "/shell": shell, "/toggle": toggle}
        self.wfile.write(pages.get(self.path, PAGE).encode())

    def log_message(self, *args):
        pass


@pytest.fixture
def local_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/"
    server.shutdown()


def fetch_with(name, url, config=CONFIG):
    async def go():
        async with open_ladder(config) as ladder:
            return await ladder[name](url)

    return asyncio.run(go())


def test_curl_cffi_rung_returns_the_response(local_url):
    raw = fetch_with("curl_cffi", local_url)

    assert (raw.status, raw.content_type, raw.body) == (200, "text/html", PAGE.encode())


def pdf(text):
    stream = f"BT /F1 12 Tf 10 100 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 144] /Contents 4 0 R"
        b" /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref
    return bytes(out)


def test_pdf_text_and_title():
    url = "https://site.example/papers/thesis.pdf"

    content = extract(pdf(LONG), "application/pdf", url)

    assert (content.title, content.text) == ("thesis.pdf", LONG)
    assert classify(url, 200, url, pdf(LONG), content) == "success"


def test_broken_pdf_extracts_nothing():
    assert extract(b"%PDF-1.4 garbage", "application/pdf", "https://site.example/a.pdf").text == ""


@pytest.mark.parametrize(
    "rendered_url, expected",
    [("https://site.example/login", "login_required"), ("https://site.example/a", "success")],
)
def test_a_login_found_by_rendering_replaces_a_thin_result(rendered_url, expected):
    def rung(final_url, status):
        async def get(url):
            return Raw(status, final_url, "text/html", b"<html><head><title>T</title></head><body>x</body></html>")

        return get

    async def go():
        ladder = {"plain_get": rung("https://site.example/a", 200), "headless": rung(rendered_url, 200)}
        config = {**FAST, "ladder": ["plain_get", "headless"]}
        return await climb("https://site.example/a", ladder, limits(config), lambda result: None, config)

    best, _ = asyncio.run(go())

    assert best.outcome == expected


def test_headless_rung_sees_text_written_by_javascript(local_url):
    async def go():
        async with open_ladder(CONFIG) as ladder:
            return await ladder["headless"](local_url + "app")

    raw = asyncio.run(go())

    assert raw.status == 200
    assert extract(raw.body, raw.content_type).text == LONG


def test_headless_rung_waits_for_an_automatic_bot_check(local_url):
    async def go():
        async with open_ladder(CONFIG) as ladder:
            return await ladder["headless"](local_url + "check")

    raw = asyncio.run(go())

    assert extract(raw.body, raw.content_type).text == LONG


def render(url, config=CONFIG):
    raw = fetch_with("headless", url, config)
    return extract(raw.body, raw.content_type)


def test_headless_rung_reads_content_held_in_a_frame(local_url):
    content = render(local_url + "shell")

    assert content.title == "Notebook"
    assert content.text.split()[:100] == LONG.split()[:100]


def test_headless_rung_opens_collapsed_sections_only_on_listed_hosts(local_url):
    assert "word word" not in render(local_url + "toggle").text
    assert "word word" in render(local_url + "toggle", {**CONFIG, "toggle_hosts": ["127.0.0.1"]}).text


def test_curl_cffi_errors_are_named():
    with pytest.raises(Exception) as failure:
        fetch_with("curl_cffi", "https://no-such-host.invalid/")

    assert classify_error(failure.value) == "dead"


@pytest.mark.parametrize(
    "url, other",
    [
        ("http://m.site.example/a?b=1#c", "https://site.example/a?b=1#c"),
        ("https://en.m.site.example/a", "https://en.site.example/a"),
        ("https://www.site.example/a", "https://site.example/a"),
        ("https://site.example/a", "https://www.site.example/a"),
    ],
)
def test_address_variant(url, other):
    assert variant(url) == other


def test_404_is_retried_with_a_browser_like_rung_and_can_recover(tmp_path):
    def handler(request):
        if "Mozilla" in request.headers["user-agent"]:
            return httpx.Response(200, html=PAGE)
        return httpx.Response(404)

    page, attempts = crawl(tmp_path, handler, config={**FAST, "ladder": ["plain_get", "url_variants"]})

    assert page == ("success", "url_variants")
    assert attempts == [("plain_get", "dead"), ("url_variants", "success")]


def test_every_dead_url_gets_a_second_pass(tmp_path):
    page, attempts = crawl(tmp_path, lambda request: httpx.Response(404))

    assert page[0] == "dead"
    assert [a for a in attempts if a[0] == "plain_get"] == [("plain_get", "dead")] * 2


def test_variant_that_lands_on_the_home_page_is_rejected():
    async def go():
        def handler(request):
            if request.url.path == "/":
                return httpx.Response(200, html=PAGE)
            return httpx.Response(301, headers={"location": "https://site.example/"})

        async with open_ladder(CONFIG, transport=httpx.MockTransport(handler)) as ladder:
            return await ladder["url_variants"]("https://m.site.example/article")

    with pytest.raises(ValueError, match="home page"):
        asyncio.run(go())


def test_github_profile_includes_pinned_repositories():
    body = (
        "<html><head><title>o</title></head><body><article class='markdown-body'><p>Hello there.</p></article>"
        f"<div class='pinned-item-list-item-content'>{LONG}</div></body></html>"
    ).encode()

    assert extract(body, "text/html", "https://github.com/o").text == f"Hello there. {LONG}"


def screen(status, text):
    async def get(url):
        html = f"<html><head><title>T</title></head><body><p>{text}</p></body></html>"
        return Raw(status, url, "text/html", html.encode())

    return get


def best_of(rungs, **settings):
    async def go():
        config = {**FAST, "ladder": list(rungs), **settings}
        best, _ = await climb("https://site.example/a", rungs, limits(config), lambda result: None, config)
        return best.outcome

    return asyncio.run(go())


def test_bot_check_seen_by_rendering_replaces_an_empty_shell_only():
    assert best_of({"plain_get": screen(200, "menu"), "headless": screen(403, "x")}) == "blocked"
    assert best_of({"plain_get": screen(200, "word " * 50), "headless": screen(403, "x")}) == "success"


def test_a_failing_address_variant_does_not_change_the_outcome():
    async def no_such_host(url):
        raise httpx.ConnectError("[Errno 8] nodename nor servname provided")

    async def refused(url):
        raise httpx.ConnectError("connection refused")

    assert best_of({"plain_get": refused, "url_variants": no_such_host}) == "error"


SHORT = "A short note that is all this page has to say."


def never(url):
    async def get(url):
        raise TimeoutError

    return get(url)


def test_short_page_the_browser_also_saw_counts_as_success():
    assert best_of({"plain_get": screen(200, SHORT), "headless": screen(200, SHORT)}) == "success"


def test_short_page_the_browser_could_not_render_stays_thin():
    assert best_of({"plain_get": screen(200, SHORT), "headless": never}) == "thin"


@pytest.mark.parametrize(
    "text",
    [
        "You need to enable JavaScript to run this app.",
        "L o a d i n g",
        "L</p><p>o</p><p>a</p><p>d</p><p>i</p><p>n</p><p>g",
        "© 2026 Example LLC. All rights reserved.",
        "Please click here if you are not redirected within a few seconds.",
        "Example uses cookies to deliver and improve its services. OK, got it.",
    ],
)
def test_placeholder_text_is_not_a_short_article(text):
    assert best_of({"plain_get": screen(200, text), "headless": screen(200, text)}) == "thin"


def test_short_non_article_page_stays_thin():
    rungs = {"plain_get": screen(200, SHORT), "headless": screen(200, SHORT)}

    assert best_of(rungs, non_article=["site\\.example"]) == "thin"


def test_rendered_text_must_add_a_real_amount_to_replace_a_short_page():
    def best_words(rendered):
        async def go():
            rungs = {"plain_get": screen(200, "word " * 44), "headless": screen(200, "menu " * rendered)}
            config = {**FAST, "ladder": list(rungs)}
            best, _ = await climb("https://site.example/a", rungs, limits(config), lambda result: None, config)
            return best.strategy

        return asyncio.run(go())

    assert best_words(45) == "plain_get"
    assert best_words(90) == "headless"


def test_a_result_keeps_the_bytes_of_a_response_that_is_not_html_and_only_those():
    import asyncio

    from crawler.crawl import attempt
    from crawler.fetchers import Raw

    def result(content_type, body):
        async def get(url):
            return Raw(status=200, final_url=url, content_type=content_type, body=body)

        return asyncio.run(attempt("plain_get", get, "https://example.com/a", 5))

    pdf = result("application/pdf", b"%PDF-1.4 bytes")
    assert pdf.body == b"%PDF-1.4 bytes" and pdf.html == b""
    code = result("text/plain; charset=utf-8", b"print(1)\n")
    assert code.body == b"print(1)\n" and code.html == b""
    page = result("text/html; charset=utf-8", b"<html><body>hi</body></html>")
    assert page.html == b"<html><body>hi</body></html>" and page.body == b""

