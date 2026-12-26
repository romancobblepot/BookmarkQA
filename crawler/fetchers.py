"""The rungs of the fallback ladder. Each makes one request and returns a Raw response."""

import asyncio
import io
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from html import escape
from urllib.parse import urlsplit, urlunsplit

import httpx
from curl_cffi.requests import AsyncSession
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout
from playwright.async_api import async_playwright

from crawler import github
from crawler.classify import BOT_TEXT

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


@dataclass(frozen=True)
class Raw:
    status: int
    final_url: str
    content_type: str
    body: bytes
    retry_after: str = ""


def variant(url: str) -> str:
    """The same page on the sibling host: without "m.", or with or without "www.", over https."""
    parts = urlsplit(url)
    host = parts.netloc
    if host.startswith("m."):
        host = host[2:]
    elif ".m." in host:
        host = host.replace(".m.", ".", 1)
    elif host.startswith("www."):
        host = host[4:]
    else:
        host = f"www.{host}"
    return urlunsplit(("https", host, parts.path, parts.query, parts.fragment))


async def _read(chunks: AsyncIterator[bytes], max_bytes: int) -> bytes:
    """The whole response, refused past `max_bytes`. A BytesIO hands over its buffer in `getvalue()` without copying it, where
    `bytes(bytearray)` made a second copy of the whole body (about 100 MB more at the PDF limit)."""
    body, size = io.BytesIO(), 0
    async for chunk in chunks:
        size += len(chunk)
        if size > max_bytes:
            raise ValueError(f"response larger than {max_bytes} bytes")
        body.write(chunk)
    return body.getvalue()


def _limit(response, config: dict) -> int:
    """The byte limit for this response: PDFs may have their own (config "max_pdf_bytes"); everything else keeps "max_bytes"."""
    if "pdf" in response.headers.get("content-type", "").lower():
        return config.get("max_pdf_bytes", config["max_bytes"])
    return config["max_bytes"]


def _raw(response, body: bytes) -> Raw:
    return Raw(
        status=response.status_code,
        final_url=str(response.url),
        content_type=(response.headers.get("content-type") or "").lower(),
        body=body,
        retry_after=response.headers.get("retry-after") or "",
    )


# True once the page no longer looks like a check that completes by itself.
CHECK_DONE = f"""() => !new RegExp({f"just a moment|{BOT_TEXT}"!r}, "i")
    .test(document.title + " " + (document.body?.innerText || "").slice(0, 600))"""


# Frames that never hold the page's own content.
OTHER_FRAMES = re.compile(r"consent|cookie|privacy|recaptcha|doubleclick|googlesyndication|stripe|intercom", re.I)
SHELL_PAGE_WORDS = 200  # a page with fewer words may keep its content in a frame
MIN_FRAME_WORDS = 100
MAX_SECTIONS = 20
PAGE_TEXT = """() => [document.body?.innerHTML || "",
    (document.body?.innerText || "").split(/\\s+/).filter(Boolean).length]"""


async def _framed_content(page) -> str | None:
    """The largest frame, when it holds the content and the page around it does not."""
    _, size = await page.evaluate(PAGE_TEXT)
    if size >= SHELL_PAGE_WORDS:
        return None
    found = None
    for frame in page.frames[1:]:
        if OTHER_FRAMES.search(frame.url):
            continue
        with suppress(PlaywrightError):
            html, words = await frame.evaluate(PAGE_TEXT)
            if words > max(size, MIN_FRAME_WORDS):
                found, size = html, words
    if found is None:
        return None
    title = escape(await page.title())
    return f"<html><head><title>{title}</title></head><body><article>{found}</article></body></html>"


async def _open_sections(page) -> None:
    """Expand collapsed sections; only ever disclosure toggles, on listed hosts."""
    closed = page.locator("[aria-label='Open'][aria-expanded='false']")
    with suppress(PlaywrightError):
        for _ in range(MAX_SECTIONS):
            if not await closed.count():
                break
            await closed.first.click(timeout=1000)
            await page.wait_for_timeout(300)


class Browser:
    """The installed Chrome, started on first use, with an empty profile per page."""

    def __init__(self, config: dict):
        self.config = config
        self.playwright = self.browser = None
        self.starting = asyncio.Lock()

    async def _start(self):
        async with self.starting:
            if self.browser is None:
                self.playwright = await async_playwright().start()
                # The crawler uses the installed Chrome with its sandbox; the worker passes its own options (indexer.pagefetch).
                options = self.config.get("browser_launch") or {"channel": "chrome", "chromium_sandbox": True}
                self.browser = await self.playwright.chromium.launch(**options)
        return self.browser

    async def get(self, url: str) -> Raw:
        """Load a page, let its scripts run and return the resulting HTML."""
        browser = await self._start()
        context = await browser.new_context(
            user_agent=BROWSER_HEADERS["User-Agent"], accept_downloads=False
        )
        try:
            page = await context.new_page()
            statuses = []  # a page may navigate again after its first response
            page.on("response", lambda r: statuses.append(r.status)
                    if r.request.is_navigation_request() and r.frame == page.main_frame else None)
            await page.goto(url, wait_until="domcontentloaded",
                            timeout=self.config["render_load_s"] * 1000)
            with suppress(PlaywrightTimeout):  # some pages never go quiet
                await page.wait_for_load_state("networkidle", timeout=self.config["render_idle_s"] * 1000)
            # Wait only; nothing is clicked or solved. A check still there stays `blocked`.
            with suppress(PlaywrightError):
                await page.wait_for_function(CHECK_DONE, timeout=self.config["render_challenge_s"] * 1000)
                await page.wait_for_load_state("domcontentloaded")
            host = urlsplit(page.url).hostname or ""
            if any(host == h or host.endswith(f".{h}") for h in self.config["toggle_hosts"]):
                await _open_sections(page)
            body = (await _framed_content(page) or await page.content()).encode()
            if len(body) > self.config["max_bytes"]:
                raise ValueError(f"page larger than {self.config['max_bytes']} bytes")
            return Raw(statuses[-1] if statuses else 200, page.url, "text/html; charset=utf-8", body)
        finally:
            await context.close()

    async def close(self) -> None:
        if self.browser:
            await self.browser.close()
        if self.playwright:
            await self.playwright.stop()


@asynccontextmanager
async def open_ladder(config: dict, transport=None):
    """Yield every rung by name as `async (url) -> Raw`."""
    options = {
        "follow_redirects": True,
        "timeout": config["attempt_timeout_s"],
        "transport": transport,
    }
    async with (
        httpx.AsyncClient(**options) as plain,
        httpx.AsyncClient(headers=BROWSER_HEADERS, **options) as browser,
        AsyncSession(impersonate="chrome", timeout=config["attempt_timeout_s"]) as curl,
    ):

        def httpx_get(client: httpx.AsyncClient):
            async def get(url: str) -> Raw:
                async with client.stream("GET", url) as response:
                    return _raw(response, await _read(response.aiter_bytes(), _limit(response, config)))

            return get

        async def curl_get(url: str) -> Raw:
            response = await curl.get(url, stream=True, allow_redirects=True)
            try:
                return _raw(response, await _read(response.aiter_content(), config["max_bytes"]))
            finally:
                await response.aclose()

        async def github_raw(url: str) -> Raw:
            return await httpx_get(plain)(github.raw_url(url))

        async def url_variants(url: str) -> Raw:
            raw = await httpx_get(browser)(variant(url))
            if urlsplit(url).path.strip("/") and not urlsplit(raw.final_url).path.strip("/"):
                raise ValueError("address variant redirected to the home page")
            return raw

        chrome = Browser(config)
        try:
            yield {
                "plain_get": httpx_get(plain),
                "browser_headers": httpx_get(browser),
                "curl_cffi": curl_get,
                "github_raw": github_raw,
                "headless": chrome.get,
                "url_variants": url_variants,
            }
        finally:
            await chrome.close()
