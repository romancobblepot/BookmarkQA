"""Import Chrome bookmarks into SQLite.

Usage: python -m crawler.bookmarks "Profile 1"
"""

import json
import sqlite3
import sys
from contextlib import closing
from dataclasses import astuple, dataclass
from pathlib import Path

CHROME_DIR = Path.home() / "Library/Application Support/Google/Chrome"
DATABASE = Path("data/crawler.db")


@dataclass(frozen=True)
class Bookmark:
    url: str
    title: str
    folder: str  # full path, for display
    category: str | None  # the user's own folder; None when not filed in one


def _walk(node: dict, folders: tuple[str, ...]):
    if node.get("type") == "url":
        # folders[0] is a Chrome root such as "Bookmarks bar", not a user folder.
        category = folders[-1] if len(folders) > 1 else None
        yield Bookmark(node["url"], node.get("name", ""), "/".join(folders), category)
        return
    for child in node.get("children", []):
        yield from _walk(child, (*folders, node.get("name", "")))


def parse_bookmarks(source: Path) -> list[Bookmark]:
    """Return web bookmarks from every folder, one per URL, preferring a filed copy."""
    roots = json.loads(source.read_text(encoding="utf-8"))["roots"]
    found: dict[str, Bookmark] = {}
    for root in roots.values():
        if not isinstance(root, dict):
            continue
        for bookmark in _walk(root, ()):
            if bookmark.url.startswith(("http://", "https://")):
                kept = found.setdefault(bookmark.url, bookmark)
                if kept.category is None and bookmark.category is not None:
                    found[bookmark.url] = bookmark
    return list(found.values())


def ingest(source: Path, database: Path = DATABASE) -> int:
    """Replace the stored bookmarks with those in `source`; return the count."""
    bookmarks = parse_bookmarks(source)
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as connection, connection:
        # Rebuilt from Chrome each time, so dropping also applies schema changes.
        connection.execute("DROP TABLE IF EXISTS bookmarks")
        connection.execute(
            "CREATE TABLE bookmarks "
            "(url TEXT PRIMARY KEY, title TEXT, folder TEXT, category TEXT)"
        )
        connection.executemany(
            "INSERT INTO bookmarks VALUES (?, ?, ?, ?)", [astuple(b) for b in bookmarks]
        )
    return len(bookmarks)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    print(f"Imported {ingest(CHROME_DIR / sys.argv[1] / 'Bookmarks')} bookmarks into {DATABASE}")
