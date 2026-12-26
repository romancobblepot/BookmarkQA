"""Turn a PDF into Markdown: headings from the outline, or from bold lines, and the body text (moved here from build_markdown.py on
2026-12-18, unchanged, so that the ingestion worker and build_markdown.py use one copy; crawler_architecture.md 11.94).

`pdf_markdown(body, stats, max_pages)` takes the file's bytes and a Counter that collects what it saw, and returns the Markdown; only
the first `max_pages` pages are read (default: the crawler's MAX_PDF_PAGES, 50, which the review set was built with; the worker passes
its own limit and refuses a longer PDF first, with `pdf_page_count`).
"""

import collections
import io
import math
import re

import pypdf

from crawler.classify import MAX_PDF_PAGES

NUMBERED = re.compile(r"^(\d{1,2}(?:\.\d{1,2}){0,3})\.?\s+[A-Z]")
BOLD_NAME = re.compile(r"Bold|Medi|Black|Heavy|CMBX|-B\b", re.I)
key = lambda s: re.sub(r"[^a-z]", "", re.sub(r"^[\dA-H]*(\.\d+)*\.?\s+", "", s).lower())


def outline_titles(reader):
    found = []

    def walk(items, depth):
        for item in items:
            walk(item, depth + 1) if isinstance(item, list) else found.append((depth, str(item.title)))
    walk(reader.outline, 1)
    return found


def font_weight(font):
    try:
        descriptor = font.get("/FontDescriptor")
        if descriptor is None and "/DescendantFonts" in font:
            descriptor = font["/DescendantFonts"][0].get_object().get("/FontDescriptor")
        weight = descriptor.get_object().get("/FontWeight") if descriptor is not None else None
        return float(weight) if weight is not None else None
    except Exception:
        return None


def pdf_lines(reader, max_pages=MAX_PDF_PAGES):
    """(text, size, bold) for each printed line of the first pages. Bold: the font's name or its recorded weight says so."""
    for page in reader.pages[:max_pages]:
        parts = []

        def visit(text, cm, tm, font, size):
            scale = math.hypot(tm[2], tm[3]) * math.hypot(cm[2], cm[3])
            weight = font_weight(font) if font else None
            bold = bool(BOLD_NAME.search(str((font or {}).get("/BaseFont", "")))) or (weight is not None and weight >= 600)
            parts.append((text, round(size * scale * 2) / 2, bold))
        page.extract_text(visitor_text=visit)
        line = []
        for text, size, bold in parts + [("\n", 0, False)]:
            for i, piece in enumerate(text.split("\n")):
                if i:
                    whole = " ".join("".join(p for p, _, _ in line).split())
                    solid = [(s, b, len(p.strip())) for p, s, b in line if p.strip()]
                    if whole:
                        total = sum(n for _, _, n in solid)
                        yield whole, max((s for s, _, _ in solid), default=0), sum(n for _, b, n in solid if b) > total / 2
                    line = []
                if piece:
                    line.append((piece, size, bold))


def pdf_page_count(body: bytes) -> int:
    return len(pypdf.PdfReader(io.BytesIO(body)).pages)


def pdf_markdown(body: bytes, stats: collections.Counter, max_pages: int = MAX_PDF_PAGES) -> str:
    reader = pypdf.PdfReader(io.BytesIO(body))
    lines = list(pdf_lines(reader, max_pages))
    level: dict[int, int] = {}
    toc = re.compile(r"(\. ){3,}|\.{4,}")
    outline = outline_titles(reader)
    if outline:
        stats["pdfs with an outline"] += 1
        position = 0
        for depth, title in outline:
            wanted = key(title)
            if len(wanted) < 3:
                continue
            for j in range(position, len(lines)):
                text = lines[j][0]
                found = key(text)
                if toc.search(text) or len(found) < 3:
                    continue
                if found == wanted or (len(found) >= 8 and wanted.startswith(found)):
                    number = NUMBERED.match(text)
                    level[j] = min(number.group(1).count(".") + 1 if number else depth, 6)
                    position = j + 1
                    break
    else:
        stats["pdfs without an outline"] += 1
        for j, (text, size, bold) in enumerate(lines):
            if bold and 2 < len(text) < 90 and len(key(text)) > 2 and not re.fullmatch(r"[\d\W]+", text):
                number = NUMBERED.match(text)
                level[j] = min(number.group(1).count(".") + 1, 6) if number else 2
        counts = collections.Counter(lines[j][0] for j in level)
        for j in [j for j in level if counts[lines[j][0]] >= 3]:  # a running page header is not a heading
            del level[j]
    stats["headings"] += len(level)
    out = []
    for j, (text, _, _) in enumerate(lines):
        out.append(f"\n{'#' * level[j]} {text}\n" if j in level else re.sub(r"^#", r"\\#", text))  # a body line is not a heading
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
