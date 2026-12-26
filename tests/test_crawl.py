import asyncio
import sqlite3

import httpx

from crawler.crawl import CONFIG, run
from crawler.report import report, results

LONG = " ".join(["word"] * 150)
MOCKED = ["plain_get", "browser_headers"]  # curl_cffi would go to the real network
FAST = {**CONFIG, "ladder": MOCKED, "host_delay_s": 0, "backoff_s": 0, "attempt_timeout_s": 0.2}


async def handler(request):
    path = request.url.path
    if path == "/gone":
        return httpx.Response(404)
    if path == "/slow":
        await asyncio.sleep(1)
    if path == "/boom":
        raise RuntimeError("boom")
    return httpx.Response(
        200, html=f"<html><head><title>Ok</title></head><body><article><p>{LONG}</p></article></body></html>"
    )


def seed(database, *paths):
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE bookmarks (url TEXT PRIMARY KEY, title TEXT, folder TEXT, category TEXT)")
        connection.executemany(
            "INSERT INTO bookmarks VALUES (?, '', 'Bar', NULL)",
            [(f"https://site.example{p}",) for p in paths],
        )


def crawl(database):
    run(database, iteration=1, config=FAST, transport=httpx.MockTransport(handler))


def rows(database, sql):
    return sqlite3.connect(database).execute(sql).fetchall()


def test_every_url_gets_an_outcome_and_dead_ones_a_second_try(tmp_path):
    database = tmp_path / "crawler.db"
    seed(database, "/ok", "/gone", "/slow", "/boom")

    crawl(database)

    assert dict(rows(database, "SELECT substr(url, 21), outcome FROM pages")) == {
        "/ok": "success", "/gone": "dead", "/slow": "timeout", "/boom": "error",
    }
    assert rows(database, "SELECT COUNT(*) FROM attempts WHERE url LIKE '%/gone'") == [(2,)]
    assert rows(database, "SELECT COUNT(*) FROM attempts WHERE url LIKE '%/boom'") == [(2,)]
    assert rows(database, "SELECT COUNT(*) FROM runs WHERE finished_at IS NOT NULL") == [(1,)]
    assert len(list((tmp_path / "html").rglob("*.html"))) == 1


def test_page_that_gave_nothing_is_tried_again_at_the_end(tmp_path):
    database = tmp_path / "crawler.db"
    seed(database, "/app")
    served = []

    async def slow_to_fill(request):
        served.append(request)
        body = "" if len(served) == 1 else f"<article><p>{LONG}</p></article>"
        return httpx.Response(200, html=f"<html><head><title>App</title></head><body>{body}</body></html>")

    run(database, iteration=1, config=FAST, transport=httpx.MockTransport(slow_to_fill))

    assert rows(database, "SELECT outcome FROM pages") == [("success",)]


def test_unfinished_run_is_resumed(tmp_path):
    database = tmp_path / "crawler.db"
    seed(database, "/ok", "/other")
    crawl(database)
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE runs SET finished_at = NULL")
        connection.execute("DELETE FROM pages WHERE url LIKE '%/other'")

    crawl(database)

    assert rows(database, "SELECT COUNT(*) FROM runs") == [(1,)]
    assert rows(database, "SELECT COUNT(*) FROM attempts WHERE url LIKE '%/ok'") == [(1,)]
    assert rows(database, "SELECT COUNT(*) FROM pages") == [(2,)]


def test_report_counts_unreachable_and_success_rate(tmp_path):
    database = tmp_path / "crawler.db"
    seed(database, "/ok", "/gone")
    crawl(database)

    text = report(database, iteration=1)

    assert "| P0 | Unreachable URLs | As few as possible | 1 of 2 |" in text
    assert "| info | Success on all reachable pages | none | 100.0% (1 of 1) |" in text
    assert "https://site.example" not in text  # per-URL results belong in the JSON log


def test_report_also_counts_article_pages_only(tmp_path):
    database = tmp_path / "crawler.db"
    seed(database, "/ok", "/cart")
    crawl(database)
    patterns = tmp_path / "non_article.txt"
    patterns.write_text("# pages without an article\n/cart$\n")

    text = report(database, iteration=1, non_article=patterns)

    assert "| P1 | Success on reachable article pages | ≥ 90% | 100.0% (1 of 1) |" in text
    assert "| info | Success on all reachable pages | none | 100.0% (2 of 2) |" in text


def test_results_log_has_one_entry_per_url(tmp_path):
    database = tmp_path / "crawler.db"
    seed(database, "/ok", "/gone")
    crawl(database)

    log = results(database, iteration=1)

    assert log["outcomes"] == {"dead": 1, "success": 1}
    assert [(r["url"], r["outcome"], r["status_code"], r["attempts"]) for r in log["results"]] == [
        ("https://site.example/gone", "dead", 404, 2),
        ("https://site.example/ok", "success", 200, 1),
    ]
