import json
import sqlite3

from crawler.bookmarks import ingest, parse_bookmarks


def url(name, address):
    return {"type": "url", "name": name, "url": address}


def folder(name, *children):
    return {"type": "folder", "name": name, "children": list(children)}


def write(path, **roots):
    path.write_text(json.dumps({"roots": roots}))
    return path


def test_walks_nested_folders(tmp_path):
    source = write(
        tmp_path / "Bookmarks",
        bookmark_bar=folder("Bar", folder("Dev", url("A", "https://a.example"))),
        other=folder("Other", url("B", "http://b.example")),
    )

    found = parse_bookmarks(source)

    assert [(b.url, b.title, b.folder) for b in found] == [
        ("https://a.example", "A", "Bar/Dev"),
        ("http://b.example", "B", "Other"),
    ]


def test_skips_non_web_and_duplicate_urls(tmp_path):
    source = write(
        tmp_path / "Bookmarks",
        bookmark_bar=folder(
            "Bar",
            url("first", "https://a.example"),
            url("again", "https://a.example"),
            url("js", "javascript:alert(1)"),
            url("internal", "chrome://settings"),
        ),
    )

    assert [b.title for b in parse_bookmarks(source)] == ["first"]


def test_ingest_is_repeatable(tmp_path):
    source = write(tmp_path / "Bookmarks", bookmark_bar=folder("Bar", url("A", "https://a.example")))
    database = tmp_path / "data" / "crawler.db"

    ingest(source, database)
    ingest(source, database)

    rows = sqlite3.connect(database).execute("SELECT url, title, folder FROM bookmarks").fetchall()
    assert rows == [("https://a.example", "A", "Bar")]


def test_category_is_the_users_folder_name(tmp_path):
    source = write(
        tmp_path / "Bookmarks",
        bookmark_bar=folder(
            "Bar",
            url("loose", "https://a.example"),
            url("loose copy", "https://b.example"),
            folder("AI/ML", url("filed", "https://b.example")),
        ),
    )

    found = parse_bookmarks(source)

    assert [(b.url, b.category) for b in found] == [
        ("https://a.example", None),
        ("https://b.example", "AI/ML"),
    ]


def test_ingest_upgrades_a_table_without_category(tmp_path):
    source = write(
        tmp_path / "Bookmarks",
        bookmark_bar=folder("Bar", folder("Dev", url("A", "https://a.example"))),
    )
    database = tmp_path / "crawler.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE bookmarks (url TEXT PRIMARY KEY, title TEXT, folder TEXT)")

    ingest(source, database)

    rows = sqlite3.connect(database).execute("SELECT category FROM bookmarks").fetchall()
    assert rows == [("Dev",)]
