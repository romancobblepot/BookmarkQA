"""Fetch one page for a URL job with the crawler's own fallback ladder, on the guarded network (crawler_architecture.md 11.96).

The crawler's batch `run` works on a SQLite database; the worker needs one URL in, one `Result` out. `climb` is the crawler's per-URL
function, and `open_ladder` takes the transport every httpx rung uses, so the worker passes `GuardedTransport` (indexer.netguard): no
fetch, and no redirect hop, reaches a private, loopback or link-local address.

The rungs the worker uses: plain_get, browser_headers, github_raw, url_variants, and last headless (Chromium, added 2026-12-25, 11.196).
Not used, on purpose (user, 2026-12-18):
  - curl_cffi: curl_cffi 0.17.1 cannot be told which address to connect to, so its connection cannot be pinned to the address that
    was checked; it was the best rung for 2 of 256 pages.
The headless rung runs only for a page whose best result so far is "thin" (`climb_on`; the crawler also climbs to it after a refusal, the worker does
not), and only behind `indexer.browserproxy.GuardedProxy`: Chromium is launched with that proxy as its only way out (`--proxy-server`, `<-loopback>` so
even loopback goes through it, and `--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1` so Chromium resolves no name itself), UDP (QUIC, WebRTC) is switched off,
and nothing is clicked or solved. Chromium runs without its own sandbox (Fargate has no user namespaces; 11.196 H3); the proxy is what keeps a page
from reaching the task's credentials. One proxy and one Chromium per fetch, both closed at its end.
A short HTML article counts as a success once the browser has seen it (crawler.crawl._short_article).

`fetch_page` never raises for a page that fails: the `Result` carries the outcome (success, thin, login_required, dead, blocked,
timeout, error). A destination the guard refused has an `error` that starts with "AddressRefused".
"""

import asyncio

from crawler.classify import non_article_patterns
from crawler.crawl import CLIMB_ON, CONFIG, Result, climb, limits
from crawler.fetchers import open_ladder
from indexer.browserproxy import GuardedProxy
from indexer.config import FETCH_SECONDS, HTML_MAX_BYTES, PDF_MAX_BYTES, ROOT
from indexer.netguard import GuardedTransport

WORKER_LADDER = ["plain_get", "browser_headers", "github_raw", "url_variants", "headless"]
UNPINNABLE = {"curl_cffi"}
BROWSER_FLAGS = [
    "--proxy-bypass-list=<-loopback>",  # loopback too goes through the proxy, which refuses it
    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",  # Chromium resolves no name itself (the proxy does, and checks the address), except the proxy
    "--disable-quic", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",  # no UDP around the proxy
    "--disable-dev-shm-usage", "--disable-extensions", "--disable-background-networking", "--disable-component-update", "--disable-sync",
]
WORKER_CONFIG = {
    **CONFIG, "ladder": WORKER_LADDER, "max_pdf_bytes": PDF_MAX_BYTES, "max_bytes": HTML_MAX_BYTES,
    "attempt_timeout_s": FETCH_SECONDS, "url_timeout_s": FETCH_SECONDS,  # one 2-minute window for the whole download
    "non_article": non_article_patterns(ROOT / "non_article.txt"),
    "keep_tree": True,  # the converter reuses the page the crawler parsed, so a page is parsed once
    "climb_on": {**CLIMB_ON, "headless": {"thin"}},  # the browser is for pages whose text a script builds, not a way past a refusal (11.196 H4)
    "browser_launch": {"chromium_sandbox": False},  # the playwright Chromium of the image; the proxy flags are added in `fetch_page`
}


def guarded_launch(options: dict, port: int) -> dict:
    """The browser's launch options with the proxy's address and the flags that keep every request on it."""
    return {**options, "args": [*options.get("args", []), f"--proxy-server=http://127.0.0.1:{port}", *BROWSER_FLAGS]}


async def fetch_page(url: str, *, transport=None, config: dict | None = None) -> Result:
    """The best result of the ladder for one URL. `transport` is for tests; without it every request is guarded."""
    config = {**WORKER_CONFIG, **(config or {})}
    if UNPINNABLE & set(config["ladder"]):
        raise ValueError(f"the worker cannot use these rungs: {sorted(UNPINNABLE & set(config['ladder']))}")
    proxy = GuardedProxy() if "headless" in config["ladder"] else None
    if proxy is not None:
        config["browser_launch"] = guarded_launch(config.get("browser_launch") or {}, await proxy.start())
    try:
        async with open_ladder(config, transport or GuardedTransport()) as ladder:
            best, _ = await climb(url, ladder, limits(config), lambda result: None, config)
    finally:
        if proxy is not None:
            await proxy.close()
    return best


def fetch_page_sync(url: str, **options) -> Result:
    return asyncio.run(fetch_page(url, **options))
