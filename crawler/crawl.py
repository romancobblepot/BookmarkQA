"""Crawl every bookmark, climbing the fallback ladder, and record each attempt.

Usage: python -m crawler.crawl ITERATION
"""

import asyncio
import hashlib
import json
import sqlite3
import sys
import time
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from crawler import github
from crawler.bookmarks import DATABASE
from crawler.classify import (
    NON_ARTICLE, Content, classify, classify_error, extract, has_own_text, is_article,
    non_article_patterns,
)
from crawler.fetchers import open_ladder

CONFIG = {
    "ladder": ["plain_get", "browser_headers", "curl_cffi", "github_raw", "headless", "url_variants"],
    "attempt_timeout_s": 15,
    "render_load_s": 10,
    "render_idle_s": 4,
    "render_challenge_s": 6,
    "toggle_hosts": ["notion.site", "notion.so"],
    "render_concurrency": 4,
    "url_timeout_s": 60,
    "backoff_s": 2.0,
    "concurrency": 16,
    "host_delay_s": 1.0,
    "max_retry_after_s": 30,
    "max_bytes": 30_000_000,
}

# Which outcomes so far make a later rung worth trying. Logins and paywalls are
# never retried; a 404 is, because some servers send one to scripts.
REFUSED = {"blocked", "error", "timeout"}
CLIMB_ON = {
    "browser_headers": REFUSED,
    "curl_cffi": REFUSED | {"dead"},
    "github_raw": {"thin"},
    "headless": REFUSED | {"thin", "dead"},
    "url_variants": {"dead", "error", "timeout"},
}
# Only rendering reveals these behind a script-built page, so they replace `thin`.
SEEN_BY_RENDERING = {"login_required", "dead"}
# These also do, when all that was fetched before is an empty shell.
REFUSAL_SCREENS = {"blocked", "error"}
SHELL_WORDS = 20
# Lower is better; the best attempt becomes the page.
RANK = {o: i for i, o in enumerate(
    ("success", "thin", "login_required", "dead", "blocked", "timeout", "error"))}

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY, iteration INTEGER, config TEXT, started_at TEXT, finished_at TEXT);
CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY, run_id INTEGER, url TEXT, strategy TEXT, status_code INTEGER,
    error TEXT, duration_s REAL, outcome TEXT);
CREATE TABLE IF NOT EXISTS pages (
    run_id INTEGER, url TEXT, final_url TEXT, title TEXT, text TEXT, words INTEGER,
    html_path TEXT, outcome TEXT, strategy TEXT, PRIMARY KEY (run_id, url));
"""


@dataclass(frozen=True)
class Result:
    url: str
    strategy: str
    outcome: str
    duration_s: float
    status_code: int | None = None
    error: str | None = None
    final_url: str | None = None
    content: Content = Content()
    html: bytes = b""
    body: bytes = b""  # the response bytes when it is not HTML (a PDF, a notebook, a code file); the batch crawl does not store it
    retry_after_s: float = 0

    @property
    def words(self) -> int:
        return len(self.content.text.split())


def _retry_after(status: int, header: str) -> float:
    if status != 429:
        return 0
    return float(header) if header.isdigit() else 5


async def attempt(strategy: str, get, url: str, timeout_s: float, keep_tree: bool = False) -> Result:
    """Make one attempt. Never raises, so one bad URL cannot stop a run."""
    started = time.monotonic()
    try:
        async with asyncio.timeout(timeout_s):
            raw = await get(url)
        duration = time.monotonic() - started
        content = await asyncio.to_thread(extract, raw.body, raw.content_type, url, keep_tree)
        return Result(
            url=url,
            strategy=strategy,
            outcome=classify(url, raw.status, raw.final_url, raw.body, content),
            duration_s=duration,
            status_code=raw.status,
            final_url=raw.final_url,
            content=content,
            html=raw.body if "html" in raw.content_type else b"",
            body=b"" if "html" in raw.content_type else raw.body,
            retry_after_s=_retry_after(raw.status, raw.retry_after),
        )
    except Exception as error:  # every failure is recorded against its URL
        return Result(
            url=url,
            strategy=strategy,
            outcome=classify_error(error),
            duration_s=time.monotonic() - started,
            error=f"{type(error).__name__}: {error}"[:300],
        )


def _applies(strategy: str, url: str, outcome: str, climb_on: dict = CLIMB_ON) -> bool:
    if strategy == "github_raw" and github.raw_url(url) is None:
        return False
    return outcome in climb_on[strategy]


def limits(config: dict) -> dict:
    """How many attempts may run at once; browser pages are far heavier."""
    shared = asyncio.Semaphore(config["concurrency"])
    return {**dict.fromkeys(config["ladder"], shared),
            "headless": asyncio.Semaphore(config["render_concurrency"])}


def _replaces(last: Result, best: Result | None) -> bool:
    """Whether the newest attempt becomes the page."""
    if best is None:
        return True
    if last.strategy == "url_variants":  # a failing variant says nothing about the address
        return last.outcome == "success"
    if last.strategy == "headless" and best.outcome == "thin":
        if last.outcome in SEEN_BY_RENDERING:
            return True
        if last.outcome in REFUSAL_SCREENS and last.status_code and best.words < SHELL_WORDS:
            return True
        # A few extra rendered words are usually menus, not more of the page.
        if last.outcome == "thin" and best.words >= SHELL_WORDS and last.words - best.words < SHELL_WORDS:
            return False
    return (RANK[last.outcome], -last.words) < (RANK[best.outcome], -best.words)


def _short_article(page: Result, browser: str | None, config: dict) -> bool:
    """A short article counts once it is known to be all the page gives.

    Known means a browser saw the page too, or it is a file rather than HTML, or
    a bot check turned the browser away and the page already had real text.
    """
    complete = (browser in ("success", "thin") or not page.html
                or (browser == "blocked" and page.words >= SHELL_WORDS))
    return (page.outcome == "thin" and complete
            and is_article(page.url, config.get("non_article", [])) and has_own_text(page.content))


async def climb(url: str, ladder: dict, slots: dict, record, config: dict):
    """Try rungs in order within the URL's time limit; return the best and the last result."""
    best = last = None
    browser = None  # what headless Chrome saw
    spent = 0.0
    for strategy in config["ladder"]:
        if best:
            if not _applies(strategy, url, best.outcome, config.get("climb_on", CLIMB_ON)):  # the worker narrows the browser to thin pages
                continue
            wait = max(config["backoff_s"], min(last.retry_after_s, config["max_retry_after_s"]))
            if spent + wait >= config["url_timeout_s"]:
                break
            await asyncio.sleep(wait)
            spent += wait
        timeout_s = min(config["attempt_timeout_s"], config["url_timeout_s"] - spent)
        async with slots[strategy]:
            last = await attempt(strategy, ladder[strategy], url, timeout_s, config.get("keep_tree", False))
        spent += last.duration_s
        record(last)
        if strategy == "headless":
            browser = last.outcome
        if _replaces(last, best):
            best = last
        elif last.content.tree is not None:  # an attempt that lost keeps no parsed page: at most one tree is held
            last = replace(last, content=replace(last.content, tree=None))
    if _short_article(best, browser, config):
        best = replace(best, outcome="success")
    return best, last


class Store:
    def __init__(self, connection: sqlite3.Connection, html_dir: Path, run_id: int):
        self.connection, self.html_dir, self.run_id = connection, html_dir, run_id

    def attempt(self, result: Result) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT INTO attempts (run_id, url, strategy, status_code, error, duration_s, outcome)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (self.run_id, result.url, result.strategy, result.status_code, result.error,
                 result.duration_s, result.outcome),
            )

    def page(self, result: Result) -> None:
        path = None
        if result.html:
            name = hashlib.sha256(result.url.encode()).hexdigest()[:16]
            path = self.html_dir / str(self.run_id) / f"{name}.html"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(result.html)
        with self.connection:
            self.connection.execute(
                "INSERT OR REPLACE INTO pages (run_id, url, final_url, title, text, words,"
                " html_path, outcome, strategy) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (self.run_id, result.url, result.final_url, result.content.title,
                 result.content.text, result.words, str(path) if path else None,
                 result.outcome, result.strategy),
            )


async def _crawl(urls: list[str], store: Store, config: dict, transport) -> None:
    """Fetch URLs concurrently, one at a time per host with a pause between."""
    hosts: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
    slots = limits(config)
    async with open_ladder(config, transport) as ladder:

        async def one(url: str) -> None:
            async with hosts[urlsplit(url).hostname or ""]:
                best, last = await climb(url, ladder, slots, store.attempt, config)
                store.page(best)
                pause = min(last.retry_after_s, config["max_retry_after_s"])
                await asyncio.sleep(max(config["host_delay_s"], pause))

        await asyncio.gather(*(one(url) for url in urls))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _prepare(connection: sqlite3.Connection) -> None:
    connection.executescript(SCHEMA)
    if "strategy" not in {row[1] for row in connection.execute("PRAGMA table_info(pages)")}:
        connection.execute("ALTER TABLE pages ADD COLUMN strategy TEXT")  # Iteration 1 databases


def run(database: Path = DATABASE, *, iteration: int, config: dict = CONFIG, transport=None,
        non_article: Path = NON_ARTICLE) -> None:
    """Crawl all bookmarks, resuming this iteration's run if it was interrupted."""
    config = {**config, "non_article": non_article_patterns(non_article)}
    with closing(sqlite3.connect(database)) as connection:
        _prepare(connection)
        unfinished = connection.execute(
            "SELECT id FROM runs WHERE iteration = ? AND finished_at IS NULL", (iteration,)
        ).fetchone()
        if unfinished:
            run_id = unfinished[0]
        else:
            with connection:
                run_id = connection.execute(
                    "INSERT INTO runs (iteration, config, started_at) VALUES (?, ?, ?)",
                    (iteration, json.dumps(config), _now()),
                ).lastrowid
        store = Store(connection, database.parent / "html", run_id)

        def urls(sql: str, *values) -> list[str]:
            return [row[0] for row in connection.execute(sql, values)]

        todo = urls(
            "SELECT url FROM bookmarks WHERE url NOT IN (SELECT url FROM pages WHERE run_id = ?)",
            run_id,
        )
        asyncio.run(_crawl(todo, store, config, transport))
        # A URL is only called dead after a second try at the end of the run.
        recheck = urls("SELECT url FROM pages WHERE run_id = ? AND outcome = 'dead'", run_id)
        asyncio.run(_crawl(recheck, store, config, transport))
        # Slow apps can lose out to a busy browser, so retry empty-handed articles alone.
        empty = [url for url in urls("SELECT url FROM pages WHERE run_id = ? AND outcome = 'thin'", run_id)
                 if is_article(url, config["non_article"])]
        alone = {**config, "concurrency": 1, "render_concurrency": 1}
        asyncio.run(_crawl(empty, store, alone, transport))
        with connection:
            connection.execute("UPDATE runs SET finished_at = ? WHERE id = ?", (_now(), run_id))


if __name__ == "__main__":
    if len(sys.argv) != 2 or not sys.argv[1].isdigit():
        sys.exit(__doc__)
    run(iteration=int(sys.argv[1]))
    print(f"Done. Report: python -m crawler.report {sys.argv[1]}")
