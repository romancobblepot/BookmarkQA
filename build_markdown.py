"""Write a Markdown version of every successfully crawled review page (crawler_architecture.md section 9).

Reads data/format_review/<category>/*.txt (for the URL, title and outcome) and review.db (for the saved HTML).
Writes data/format_review_md/<category>/<same name>.md. Files fetched again (PDFs, notebooks, GitHub symbol
lists) are kept in data/format_review_cache/. The crawler itself is not changed.

Run: unset VIRTUAL_ENV && PYTHONPATH=src uv run python build_markdown.py
"""

import collections
import hashlib
import logging
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from crawler import github
from indexer.convert import code_sections, html_to_markdown, notebook_markdown
from indexer.pdf import pdf_markdown

logging.disable(logging.CRITICAL)

REVIEW = Path("data/format_review")
OUT = Path("data/format_review_md")
CACHE = Path("data/format_review_cache")
CATEGORIES = ["1_articles", "2_docs", "3_github_readme", "4_code_and_notebooks", "5_table_heavy", "6_pdfs"]
DB = sqlite3.connect(f"file:{REVIEW / 'review.db'}?mode=ro", uri=True)
STATS = collections.defaultdict(collections.Counter)


# ---------------------------------------------------------------- fetching

def fetch(url: str, folder: str, suffix: str, delay: float = 0.0) -> bytes:
    path = CACHE / folder / (hashlib.sha1(url.encode()).hexdigest()[:16] + suffix)
    if not path.exists():
        response = httpx.get(url, follow_redirects=True, timeout=60)
        response.raise_for_status()
        if suffix == ".pdf" and not response.content.startswith(b"%PDF"):
            return response.content
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(response.content)
        time.sleep(delay)
    return path.read_bytes()


# ---------------------------------------------------------------- driver

def main() -> None:
    for category in CATEGORIES:
        folder = OUT / category
        folder.mkdir(parents=True, exist_ok=True)
        for old in folder.glob("*.md"):
            old.unlink()
        for page in sorted((REVIEW / category).glob("*.txt")):
            head = page.read_text(encoding="utf-8").split("-" * 80 + "\n", 1)
            fields = dict(line.split(": ", 1) for line in head[0].splitlines() if ": " in line)
            url, title = fields["URL"], fields.get("Title", "")
            stats = STATS[category]
            if "Outcome: success" not in head[0]:
                stats["skipped (not reachable)"] += 1
                continue
            row = DB.execute("select html_path, text from pages where url=? and outcome='success' order by run_id desc limit 1", (url,)).fetchone()
            html_path, stored = row if row else (None, head[1])
            try:
                path = urlsplit(url).path
                if category == "6_pdfs":
                    raw = fetch(url, "pdf", ".pdf")
                    if raw.startswith(b"%PDF"):
                        markdown = pdf_markdown(raw, stats)
                    elif html_path:
                        markdown = html_to_markdown(Path(html_path).read_bytes(), url, stats)
                    else:  # the server no longer sends the PDF (a check page): keep the text stored at crawl time
                        markdown = re.sub(r"(?m)^#", r"\\#", stored.strip())
                        stats["PDF not served now, stored text kept"] += 1
                elif path.endswith(".ipynb"):
                    markdown = notebook_markdown(fetch(github.raw_url(url), "ipynb", ".ipynb", delay=0.5), stats)
                elif category == "4_code_and_notebooks":
                    markdown = code_sections(stored, url, stats, lambda link: fetch(link, "symbols", ".html", delay=1.0))
                elif html_path:
                    markdown = html_to_markdown(Path(html_path).read_bytes(), url, stats)
                else:
                    markdown = stored.strip()  # a README that arrived as the raw Markdown file
                    stats["raw README kept as is"] += 1
            except Exception as error:  # report it, keep going
                stats["failed"] += 1
                print(f"FAILED {category}/{page.name}: {type(error).__name__}: {error}")
                continue
            (folder / page.with_suffix(".md").name).write_text(
                f"---\nurl: {url}\ntitle: {title}\n---\n\n{markdown}\n", encoding="utf-8")
            stats["written"] += 1
    for category, stats in STATS.items():
        print(category, dict(stats))


if __name__ == "__main__":
    main()
