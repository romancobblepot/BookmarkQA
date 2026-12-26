"""Turn a fetched page into Markdown: HTML pages, code files and notebooks (PDFs are in indexer.pdf).

Moved here from build_markdown.py on 2026-12-18 so that the ingestion worker and build_markdown.py use one copy (crawler_architecture.md
11.96). The functions are unchanged except for three outside dependencies that became parameters: `symbols_of` and `code_sections`
take a `fetch(url) -> bytes` for GitHub's symbol list (without one, a non-Python file is not split by symbols) and a `stats` counter,
and `notebook_markdown` takes the notebook's bytes instead of fetching them. Every function takes a `stats` Counter that collects what
it saw.
"""

import ast
import collections
import json
import re
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import lxml.html
import trafilatura

from crawler import github
from crawler.classify import _drop_cookie_notices

# ---------------------------------------------------------------- HTML pages (articles, docs, README, tables)

LAYOUT_TABLE = re.compile(r"navbox|sidebar|infobox|metadata|ambox|mbox|nowraplinks|toc", re.I)
NAVIGATION = re.compile(r"navheader|navfooter|nav-?bar|breadcrumb", re.I)
LANGUAGE = re.compile(r"(?:language|lang|highlight-source|highlight)-([a-z0-9+#]+)", re.I)


def _cell_text(cell) -> str:
    for junk in cell.xpath(".//script|.//style"):
        junk.drop_tree()
    for element in cell.iter("br", "p", "li", "div"):
        element.tail = " " + (element.tail or "")
    return " ".join(cell.text_content().split()).replace("|", "\\|")


def _span(cell, name: str) -> int:
    value = cell.get(name, "1").strip()
    return min(int(value), 200) if value.isdigit() and int(value) > 0 else 1


def table_to_markdown(table) -> str | None:
    """A Markdown table, or None for a layout or navigation table."""
    classes = " ".join(table.get("class", "").split()) + " " + table.get("role", "")
    if (LAYOUT_TABLE.search(classes) or "presentation" in classes or table.xpath(".//table")
            or table.xpath("ancestor::nav|ancestor::footer|ancestor::*[@role='navigation']")
            or any(NAVIGATION.search(a.get("class", "")) for a in table.iterancestors())):
        return None
    rows = [r for r in table.xpath("./thead/tr|./tbody/tr|./tfoot/tr|./tr") if r.xpath("./th|./td")]
    grid: dict[tuple[int, int], str] = {}
    all_header = []
    for r, row in enumerate(rows):
        cells = row.xpath("./th|./td")
        all_header.append(all(c.tag == "th" for c in cells))
        c = 0
        for cell in cells:
            while (r, c) in grid:
                c += 1
            text = _cell_text(cell)
            for dr in range(_span(cell, "rowspan")):
                grid[r + dr, c] = text  # a merged value is repeated in every row it covers
                for dc in range(1, _span(cell, "colspan")):
                    grid[r + dr, c + dc] = ""
            c += _span(cell, "colspan")
    if len(rows) < 2 or not grid:
        return None
    width = max(c for _, c in grid) + 1
    matrix = [[grid.get((r, c), "") for c in range(width)] for r in range(len(rows))]
    if width < 2:
        return None
    leading = 0
    while leading < len(matrix) and all_header[leading]:
        leading += 1
    header_at = max(leading - 1, 0)  # one header row: the last of the leading header rows
    caption = table.xpath("./caption")
    captions = [" ".join(caption[0].text_content().split())] if caption else []
    for row in matrix[:header_at]:  # an earlier header row that is one value across the table is a title
        distinct = {v for v in row if v}
        if len(distinct) == 1 and not captions:
            captions.append(distinct.pop())
    header, body = matrix[header_at], matrix[header_at + 1:]
    if not body:
        return None
    lines = ["| " + " | ".join(h or " " for h in header) + " |", "|" + "---|" * width]
    lines += ["| " + " | ".join(row) + " |" for row in body]
    return ("\n".join(captions) + "\n\n" if captions else "") + "\n".join(lines)


def prepare_readme(article):
    """Strip GitHub's wrapper and attributes from each heading."""
    for wrapper in article.xpath(".//div[contains(concat(' ', @class, ' '), ' markdown-heading ')]"):
        for anchor in wrapper.xpath("./a"):
            anchor.drop_tree()
        for h in wrapper.xpath("./h1|./h2|./h3|./h4|./h5|./h6"):
            h.attrib.clear()
        wrapper.drop_tag()
    return article


def html_to_markdown(body: bytes, url: str, stats: collections.Counter, tree=None) -> str:
    """`tree`: the page as the crawler already parsed it (`Content.tree`, which has had its cookie notices dropped), to save parsing it again;
    a GitHub page is always parsed here, because its README is cut out of the page first."""
    if tree is None or urlsplit(url).hostname in github.HOSTS:
        if urlsplit(url).hostname in github.HOSTS:
            found = lxml.html.fromstring(body).xpath("//article[contains(concat(' ', @class, ' '), ' markdown-body ')]")
            if found:
                body = f"<html><body>{lxml.html.tostring(prepare_readme(found[0]), encoding='unicode')}</body></html>".encode()
        tree = trafilatura.load_html(body)
    _drop_cookie_notices(tree)
    for link in tree.xpath("//a[contains(concat(' ', @class, ' '), ' headerlink ')]"):
        link.drop_tree()
    pieces: dict[str, str] = {}

    def words_of(element) -> str:
        return re.sub(r"\[\s*edit\s*\]", "", " ".join(element.text_content().split())).strip()

    def stand_in(element, kind: str, replacement: str) -> None:
        if kind == "HEADING":  # a wrapper that holds only the heading (and an anchor) goes with it
            while (parent := element.getparent()) is not None and parent.tag in ("div", "span", "header") \
                    and words_of(parent) == words_of(element):
                element = parent
        while (parent := element.getparent()) is not None and len(parent) == 1 and not (parent.text or "").strip() \
                and re.search(r"highlight|codehilite|code", parent.get("class", ""), re.I) and kind == "CODE":
            element = parent  # a wrapper that holds only the code goes with it
        marker = element.makeelement("p")
        key = f"{kind}MARKER{len(pieces)}"
        marker.text, marker.tail = f"{key} stands where a {kind.lower()} was on this page.", element.tail
        pieces[key] = replacement
        element.getparent().replace(element, marker)

    for table in list(tree.iter("table")):
        if table.getparent() is None:
            continue
        markdown = table_to_markdown(table)
        if markdown:
            stand_in(table, "TABLE", markdown)
        elif not table.xpath(".//table"):  # a small layout or navigation table is left out
            if len(table.text_content().split()) > 150:  # the page itself sits in it (old sites): keep the text
                table.drop_tag()
            else:
                table.drop_tree()
    for pre in list(tree.iter("pre")):
        if pre.getparent() is None:
            continue
        code = pre.text_content().strip("\n")
        if not code.strip():
            continue
        names = " ".join(filter(None, [pre.get("class"), *[c.get("class") for c in pre.iter("code")],
                                       *[a.get("class") for a in pre.xpath("ancestor::div[position() <= 3]")]]))
        language = LANGUAGE.search(names or "")
        fence = "````" if "```" in code else "```"
        stand_in(pre, "CODE", f"{fence}{language.group(1).lower() if language else ''}\n{code}\n{fence}")
    for heading in list(tree.xpath("//h1|//h2|//h3|//h4|//h5|//h6")):  # the extractor drops many headings that hold a link or anchor
        text = re.sub(r"\s+[#¶]$", "", re.sub(r"\[edit\]", "", " ".join(heading.text_content().split()))).strip()
        if text and heading.getparent() is not None:
            stand_in(heading, "HEADING", "#" * int(heading.tag[1]) + " " + text)
    markdown = trafilatura.extract(tree, output_format="markdown", include_links=False) or ""
    if len(markdown.split()) < 20:
        markdown = trafilatura.extract(tree, output_format="markdown", include_links=False, favor_recall=True) or markdown
    for key, replacement in pieces.items():
        word = key.split("MARKER")[0].lower()
        label = {"table": "tables", "code": "code blocks", "heading": "headings"}[word]
        stats[f"{label} on page"] += 1
        pattern = rf"{key} stands where a {word} was on this page\."
        if re.search(pattern, markdown):
            markdown = re.sub(pattern, lambda _: f"\n\n{replacement}\n\n", markdown)
        else:
            stats[f"{label} lost"] += 1
    markdown = re.sub(r"\s*¶", "", markdown)
    return re.sub(r"\n{3,}", "\n\n", markdown).strip()


# ---------------------------------------------------------------- code files

EXTENSIONS = {".py": "python", ".go": "go", ".c": "c", ".h": "c", ".hpp": "cpp", ".cc": "cpp", ".cpp": "cpp",
              ".java": "java", ".rs": "rust", ".ts": "typescript", ".js": "javascript", ".yaml": "yaml",
              ".yml": "yaml", ".json": "json", ".sh": "bash", ".template": "dockerfile"}
CLASS_KINDS = {"class", "struct", "interface", "enum", "trait", "type", "module", "namespace", "impl", "implementation"}
CALLABLE_KINDS = {"function", "method", "constructor"}
COMMENT_START = ("//", "#", "/*", "*", "@", "--")


def fenced(code: str, language: str) -> str:
    fence = "````" if "```" in code else "```"
    return f"{fence}{language}\n{code.strip(chr(10))}\n{fence}"


def symbols_of(url: str, fetch: Callable[[str], bytes], stats: collections.Counter) -> list[dict] | None:
    html = fetch(url).decode("utf-8", errors="replace")
    start = html.find('"symbols":{"timed_out"')
    if start < 0:
        return None
    info = json.JSONDecoder().raw_decode(html[start + len('"symbols":'):])[0]
    if info.get("timed_out") and info["symbols"]:
        stats["GitHub's list timed out: partial list used"] += 1
    return None if info.get("not_analyzed") or not info["symbols"] else info["symbols"]


def python_symbols(text: str) -> list[dict]:
    """The same fields as GitHub's list, from Python's own parser."""
    found = []
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found.append({"name": node.name, "kind": "class" if isinstance(node, ast.ClassDef) else "function",
                          "fully_qualified_name": node.name,
                          "extent_utf16": {"start": {"line_number": node.lineno - 1}, "end": {"line_number": node.end_lineno - 1}}})
    return found


def code_sections(text: str, url: str, stats: collections.Counter, fetch: Callable[[str], bytes] | None = None) -> str:
    language = EXTENSIONS.get(Path(urlsplit(url).path).suffix.lower(), "")
    name = Path(urlsplit(url).path).name
    lines = text.splitlines()
    if language == "yaml":
        blocks = [b for b in re.split(r"(?m)^---\s*$", text) if b.strip()]
        out = []
        for block in blocks:
            kind = re.search(r"(?m)^kind:\s*(\S+)", block)
            ident = re.search(r"(?m)^  name:\s*(\S+)", block)
            title = "/".join(m.group(1) for m in (kind, ident) if m)
            out.append((f"## `{title}`\n\n" if title else "") + fenced(block, "yaml"))
        stats["sections"] += len(out)
        return "\n\n".join(out)
    if language == "dockerfile" or name.startswith("Dockerfile"):
        blocks = [b for b in re.split(r"\n\s*\n", text) if b.strip()]
        out = []
        for block in blocks:
            first = block.strip().splitlines()[0].strip()
            title = first.lstrip("# ").strip() or first
            out.append(f"## `{title[:70]}`\n\n" + fenced(block, "dockerfile"))
        stats["sections"] += len(out)
        return "\n\n".join(out)
    symbols = None
    source = "GitHub's symbol list"
    try:
        symbols = symbols_of(url, fetch, stats) if fetch else None  # without a fetch there is no GitHub list
    except httpx.HTTPError:
        pass
    if symbols is None and language == "python":
        try:
            symbols, source = python_symbols(text), "Python's ast"
        except SyntaxError:
            pass
    stats[f"split by {source if symbols else 'nothing (whole file)'}"] += 1
    kinds = {s["kind"] for s in symbols or []}
    stats["kinds: " + ",".join(sorted(kinds))] += 1
    chosen = sorted(
        ({"name": s.get("fully_qualified_name") or s["name"], "kind": s["kind"],
          "start": s["extent_utf16"]["start"]["line_number"], "end": s["extent_utf16"]["end"]["line_number"]}
         for s in symbols or [] if s["kind"] in CLASS_KINDS | CALLABLE_KINDS),
        key=lambda s: (s["start"], -s["end"]))
    boundaries, stack = [], []
    for s in chosen:
        while stack and not (stack[-1]["start"] <= s["start"] and s["end"] <= stack[-1]["end"]):
            stack.pop()
        if stack and stack[-1]["kind"] in CALLABLE_KINDS:
            continue  # a function inside a function stays with its parent
        if len(stack) > 1:
            continue
        level = 3 if (stack or s["kind"] == "method") else 2
        start = s["start"]
        while start > 0 and lines[start - 1].strip().startswith(COMMENT_START):  # comments and decorators go with what follows
            start -= 1
        if boundaries and start <= boundaries[-1][0]:
            start = min(boundaries[-1][0] + 1, s["start"])
        boundaries.append((start, level, s["name"]))
        stack.append(s)
    if not boundaries:
        return fenced(text, language)
    out = []
    if boundaries[0][0] > 0 and "\n".join(lines[:boundaries[0][0]]).strip():
        out.append(fenced("\n".join(lines[:boundaries[0][0]]), language))
    for i, (start, level, title) in enumerate(boundaries):
        end = boundaries[i + 1][0] if i + 1 < len(boundaries) else len(lines)
        out.append(f"{'#' * level} `{title}`\n\n" + fenced("\n".join(lines[start:end]), language))
    stats["sections"] += len(boundaries)
    return "\n\n".join(out)


# ---------------------------------------------------------------- notebooks

def notebook_markdown(data: bytes, stats: collections.Counter) -> str:
    notebook = json.loads(data)
    meta = notebook.get("metadata", {})
    language = (meta.get("language_info", {}).get("name") or meta.get("kernelspec", {}).get("language") or "python").lower()
    cells = notebook.get("cells") or (notebook.get("worksheets") or [{}])[0].get("cells", [])
    join = lambda value: "".join(value) if isinstance(value, list) else (value or "")
    has_text = any(c["cell_type"] == "markdown" and join(c.get("source")).strip() for c in cells)
    out = []
    for number, cell in enumerate(cells, 1):
        source = join(cell.get("source")).strip("\n")
        if not source.strip():
            continue
        if cell["cell_type"] == "markdown":
            out.append(source)
            stats["text cells"] += 1
            continue
        if cell["cell_type"] != "code":
            continue
        stats["code cells"] += 1
        if not has_text:
            name = re.search(r"(?m)^\s*(?:async\s+)?(?:def|class)\s+(\w+)", source)
            comment = re.match(r"\s*#\s*(.+)", source)
            title = name.group(1) if name else comment.group(1).strip() if comment else f"Cell {number}"
            out.append(f"## `{title}`" if name else f"## {title}")
        out.append(fenced(source, language))
        texts, images = [], 0
        for output in cell.get("outputs", []):
            data = output.get("data", {})
            if any(k.startswith("image/") for k in data):
                images += 1
            if output.get("output_type") == "stream":
                texts.append(join(output.get("text")))
            elif "text/plain" in data:
                texts.append(join(data["text/plain"]))
        if texts and "".join(texts).strip():
            out.append("Output:\n\n" + fenced("\n".join(t.rstrip("\n") for t in texts if t.strip()), ""))
            stats["outputs"] += 1
        out.extend(["[image]"] * images)
        stats["images"] += images
    return "\n\n".join(out)
