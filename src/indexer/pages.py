"""Read the Markdown pages: front matter (url, title) and the body."""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Page:
    url: str
    title: str
    category: str
    body: str
    path: Path


def split_front_matter(text: str) -> tuple[dict[str, str], str]:
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end < 0:
        return {}, text
    meta = {}
    for line in text[4:end].splitlines():
        key, _, value = line.partition(": ")
        if key:
            meta[key.strip()] = value.strip()
    return meta, text[end + 5:].strip("\n")


def read_page(path: Path) -> Page:
    meta, body = split_front_matter(path.read_text(encoding="utf-8"))
    return Page(url=meta.get("url", ""), title=meta.get("title", ""), category=path.parent.name, body=body, path=path)


def load_pages(folder: Path) -> list[Page]:
    return [read_page(path) for path in sorted(folder.rglob("*.md"))]
