"""Log an iteration: per-URL results as JSON, benchmark summary as Markdown.

Usage: python -m crawler.report ITERATION

Writes Iteration_ITERATION.json and prints the summary; it never overwrites
hand-written notes.
"""

import json
import math
import sqlite3
import statistics
import sys
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path

from crawler.bookmarks import DATABASE
from crawler.classify import NON_ARTICLE, is_article, non_article_patterns

UNREACHABLE = ("blocked", "login_required", "dead", "timeout", "error")


def _article_row(pages: list[dict], source: Path) -> tuple:
    """The success target: reachable pages that have an article to extract."""
    patterns = non_article_patterns(source)
    kept = Counter(p["outcome"] for p in pages if is_article(p["url"], patterns))
    reachable = kept["success"] + kept["thin"]
    return ("P1", "Success on reachable article pages", "≥ 90%",
            f"{_percent(kept['success'], reachable)} ({kept['success']} of {reachable})")


def _table(header: list[str], rows) -> str:
    def line(cells) -> str:
        return "| " + " | ".join(str(c).replace("|", "\\|").replace("\n", " ") for c in cells) + " |"

    return "\n".join([line(header), "|" + "---|" * len(header), *map(line, rows)])


def _percent(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f}%" if whole else "n/a"


def results(database: Path = DATABASE, *, iteration: int) -> dict:
    """Return the latest run of an iteration with the final result of every URL."""
    with closing(sqlite3.connect(database)) as db:
        db.row_factory = sqlite3.Row
        run = db.execute(
            "SELECT id AS run_id, config, started_at, finished_at FROM runs WHERE iteration = ?"
            " ORDER BY id DESC LIMIT 1",
            (iteration,),
        ).fetchone()
        rows = db.execute(
            "SELECT p.url, b.category, p.outcome, a.strategy, a.status_code, a.error, p.words,"
            " (SELECT ROUND(SUM(duration_s), 2) FROM attempts"
            "   WHERE run_id = p.run_id AND url = p.url) AS seconds,"
            " (SELECT COUNT(*) FROM attempts WHERE run_id = p.run_id AND url = p.url) AS attempts"
            " FROM pages p JOIN bookmarks b ON b.url = p.url"
            " JOIN attempts a ON a.id ="
            "   (SELECT MAX(id) FROM attempts WHERE run_id = p.run_id AND url = p.url"
            "     AND (p.strategy IS NULL OR strategy = p.strategy))"
            " WHERE p.run_id = ? ORDER BY p.outcome = 'success', p.outcome, p.url",
            (run["run_id"],),
        ).fetchall()
    return {
        "iteration": iteration,
        **dict(run),
        "config": json.loads(run["config"]),
        "outcomes": dict(Counter(row["outcome"] for row in rows)),
        "results": [dict(row) for row in rows],
    }


def report(database: Path = DATABASE, *, iteration: int, non_article: Path = NON_ARTICLE) -> str:
    """Return the benchmark summary of an iteration as Markdown."""
    log = results(database, iteration=iteration)
    pages = log["results"]
    with closing(sqlite3.connect(database)) as db:
        total = db.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0]

    outcomes = Counter(log["outcomes"])
    unreachable = sum(outcomes[o] for o in UNREACHABLE)
    reachable = outcomes["success"] + outcomes["thin"]
    times = sorted(page["seconds"] for page in pages)
    median = statistics.median(times) if times else 0
    p95 = times[math.ceil(0.95 * len(times)) - 1] if times else 0
    elapsed = (
        (datetime.fromisoformat(log["finished_at"])
         - datetime.fromisoformat(log["started_at"])).total_seconds()
        if log["finished_at"] else None
    )
    metrics = [
        ("P0", "Unreachable URLs", "As few as possible", f"{unreachable} of {total}"),
        _article_row(pages, non_article),
        ("info", "Success on all reachable pages", "none",
         f"{_percent(outcomes['success'], reachable)} ({outcomes['success']} of {reachable})"),
        ("P1", "False successes in 30 checked pages", "≤ 1", "not checked"),
        ("P1", "Crashed or unrecorded URLs", "0", total - len(pages)),
        ("P2", "URLs ending in `error`", "≤ 2%", _percent(outcomes["error"], total)),
        ("P2", "Time per URL, median / 95th", "≤ 3 s / ≤ 30 s", f"{median:.1f} s / {p95:.1f} s"),
        ("P2", "Full run", "≤ 10 min", f"{elapsed / 60:.1f} min" if elapsed is not None else "unfinished"),
    ]
    by_category: dict[str, Counter] = {}
    for page in pages:
        by_category.setdefault(page["category"] or "(no folder)", Counter())[page["outcome"]] += 1
    codes = Counter(
        (page["outcome"], page["status_code"] or (page["error"] or "").split(":")[0])
        for page in pages if page["outcome"] != "success"
    )

    return "\n\n".join([
        f"# Iteration {iteration}",
        f"Run {log['run_id']}, started {log['started_at']}. Config: `{json.dumps(log['config'])}`",
        f"Result for every URL: `Iteration_{iteration}.json`",
        "## Benchmarks",
        _table(["Priority", "Metric", "Target", "Actual"], metrics),
        "## Outcomes",
        _table(["Outcome", "URLs"], outcomes.most_common()),
        "## Failures by status code or exception",
        _table(["Outcome", "Status / exception", "URLs"],
               [(o, c, n) for (o, c), n in codes.most_common()]),
        "## Success by strategy",
        _table(["Strategy that got the page", "Success"],
               Counter(p["strategy"] for p in pages if p["outcome"] == "success").most_common()),
        "## Success by folder",
        _table(["Folder", "Success", "Total"],
               [(name, c["success"], sum(c.values())) for name, c in sorted(by_category.items())]),
    ]) + "\n"


if __name__ == "__main__":
    if len(sys.argv) != 2 or not sys.argv[1].isdigit():
        sys.exit(__doc__)
    number = int(sys.argv[1])
    Path(f"Iteration_{number}.json").write_text(
        json.dumps(results(iteration=number), indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(report(iteration=number), end="")
