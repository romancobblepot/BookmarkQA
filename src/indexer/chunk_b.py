"""Strategy B: one chunk per heading.

A chunk runs from one heading to the next heading of any level, with no merging. A section over the size limit
is split by paragraph; a code fence or a table is kept whole unless it alone is over the limit (then it is split
by lines, each part fenced again or given the table header). Text before the first heading is its own chunk.
A page with no headings, or with a code fence left open, returns None: the caller uses strategy A for it.
"""

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

from langchain_text_splitters import RecursiveCharacterTextSplitter

from indexer.chunk import Chunk
from indexer.pages import Page

FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")
HEADING = re.compile(r"^(#{1,6})\s+(\S.*?)(?:\s+#+)?\s*$")
TABLE_SEPARATOR = re.compile(r"^\s*\|?[\s:\-|]+\|?\s*$")


@dataclass
class Section:
    level: int  # 0 for the text before the first heading
    path: list[str]
    lines: list[str] = field(default_factory=list)


def closes(fence: tuple[str, int], line: str) -> bool:
    match = FENCE.match(line)
    return bool(match) and match.group(1)[0] == fence[0] and len(match.group(1)) >= fence[1] and not match.group(2).strip()


def parse_sections(body: str) -> list[Section] | None:
    """The sections of a page, or None if a code fence is never closed."""
    sections = [Section(0, [])]
    stack: list[tuple[int, str]] = []
    fence = None
    for line in body.splitlines():
        if fence:
            sections[-1].lines.append(line)
            if closes(fence, line):
                fence = None
            continue
        opening = FENCE.match(line)
        if opening:
            fence = (opening.group(1)[0], len(opening.group(1)))
            sections[-1].lines.append(line)
            continue
        heading = HEADING.match(line)
        if heading:
            level = len(heading.group(1))
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, heading.group(2).strip()))
            sections.append(Section(level, [title for _, title in stack], [line]))
        else:
            sections[-1].lines.append(line)
    return None if fence else sections


def to_blocks(lines: list[str]) -> list[tuple[str, list[str]]]:
    """Paragraphs, code fences and tables: the pieces a section is packed from."""
    blocks, i = [], 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        opening = FENCE.match(line)
        if opening:
            fence = (opening.group(1)[0], len(opening.group(1)))
            j = i + 1
            while j < len(lines) and not closes(fence, lines[j]):
                j += 1
            blocks.append(("fence", lines[i:j + 1]))
            i = j + 1
        elif line.lstrip().startswith("|"):
            j = i
            while j < len(lines) and lines[j].lstrip().startswith("|"):
                j += 1
            blocks.append(("table", lines[i:j]))
            i = j
        else:
            j = i
            while j < len(lines) and lines[j].strip() and not FENCE.match(lines[j]) and not lines[j].lstrip().startswith("|"):
                j += 1
            blocks.append(("text", lines[i:j]))
            i = j
    return blocks


def by_tokens(text: str, count: Callable[[str], int], limit: int) -> list[str]:
    splitter = RecursiveCharacterTextSplitter(chunk_size=limit, chunk_overlap=0, length_function=count)
    return [t for t in splitter.split_text(text) if t.strip()]


def split_block(kind: str, lines: list[str], count: Callable[[str], int], limit: int) -> list[str]:
    """Split one block that alone is over the limit."""
    if kind == "fence":
        opening, closing, inner = lines[0], lines[-1], lines[1:-1]
        wrap = lambda group: "\n".join([opening, *group, closing])
        rows, build = inner, wrap
    elif kind == "table":
        has_header = len(lines) > 2 and TABLE_SEPARATOR.match(lines[1])
        header = lines[:2] if has_header else []
        rows = lines[2:] if has_header else lines
        build = lambda group: "\n".join([*header, *group])
    else:
        return by_tokens("\n".join(lines), count, limit)
    parts, group = [], []
    for row in rows:
        if group and count(build(group + [row])) > limit:
            parts.append(build(group))
            group = []
        if not group and count(build([row])) > limit and kind == "fence":
            parts.extend(wrap([piece]) for piece in by_tokens(row, count, max(limit - count(wrap([""])), 1)))
            continue
        group.append(row)
    if group:
        parts.append(build(group))
    return parts


def split_section(heading: str, body_lines: list[str], count: Callable[[str], int], limit: int, notes: Counter) -> list[str]:
    """A section over the limit, packed paragraph by paragraph; every part starts with the section's heading."""
    prefix = heading + "\n\n" if heading else ""
    parts: list[str] = []
    group: list[str] = []

    def flush() -> None:
        if group:
            parts.append((prefix + "\n\n".join(group)).strip())
            group.clear()

    for kind, lines in to_blocks(body_lines):
        block = "\n".join(lines)
        if count(prefix + block) > limit:
            flush()
            notes["block over the limit, split by lines"] += 1
            room = max(limit - count(prefix), 1)
            for target in (room, int(room * .9), int(room * .75), int(room * .5)):
                pieces = split_block(kind, lines, count, max(target, 1))
                if all(count(prefix + piece) <= limit for piece in pieces):
                    break
            parts.extend((prefix + piece).strip() for piece in pieces)
            continue
        if group and count(prefix + "\n\n".join([*group, block])) > limit:
            flush()
        group.append(block)
    flush()
    return parts


def chunk_b(page: Page, count: Callable[[str], int], limit: int, notes: Counter | None = None) -> list[Chunk] | None:
    notes = notes if notes is not None else Counter()
    sections = parse_sections(page.body)
    if sections is None:
        notes["page with an unclosed code fence"] += 1
        return None
    if len(sections) == 1:
        notes["page with no headings"] += 1
        return None
    chunks: list[Chunk] = []
    for section in sections:
        heading = section.lines[0] if section.level else ""
        body_lines = section.lines[1:] if section.level else section.lines
        if not "\n".join(body_lines).strip():
            if section.level:
                notes["heading with no text under it"] += 1
            continue
        text = "\n".join(section.lines).strip()
        pieces = [text] if count(text) <= limit else split_section(heading, body_lines, count, limit, notes)
        if len(pieces) > 1:
            notes["section split by size"] += 1
        for piece in pieces:
            chunks.append(Chunk("B", page.url, page.title, page.category, " > ".join(section.path), len(chunks), piece))
    return chunks
