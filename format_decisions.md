# Output format decisions (2026-12-11)

Follows tasks 1–3 of `plan_11122026.md`. **Nothing here is implemented**; the crawler is unchanged.

## Summary
| Category | Output | Headings come from | Status |
|---|---|---|---|
| Articles | Markdown from `trafilatura` | The page's `<h1>`–`<h6>` tags | Agreed |
| Code files | Markdown, code in fences | Class and function names | Agreed |
| Notebooks | Markdown, one block per cell | Text cells; else names, comments or cell number | Agreed |
| Table-heavy | `trafilatura` for text, tables read from the HTML | HTML heading tags | Agreed |
| PDFs | Markdown | Outline, else bold lines | Agreed |
| GitHub README | Same as articles | The README's heading tags | Agreed |
| Docs | Same as articles | The page's heading tags | Agreed |

All six categories are reviewed.

## Code fix (articles, GitHub README, Docs)
Take each code block (`<pre>`) out of the page before extraction and put it back in a code fence afterwards. The `¶` heading links are removed at the same step.

| Code blocks kept line by line | As is | With the fix |
|---|---|---|
| Articles | 25 of 27 | 26 of 27 |
| GitHub README | 146 of 168 | 168 of 168 |
| Docs | 523 of 752 | 722 of 752 |

## Articles
- Switch `trafilatura` to Markdown output: headings, lists, bold, inline code and tables are marked.
- Code blocks use the code fix above.
- Not kept: links, images, maths.

## GitHub README
- Markdown from `trafilatura`, as for articles, instead of today's code that joins everything into one line.
- One extra step first: remove GitHub's wrapper around each heading. Without it only 3 of 283 headings survive; with it, 280.
- Code blocks use the code fix above. Tested on 18 saved READMEs: 280 of 283 headings and all 168 code blocks kept. No sample made yet.
- Open: 2 of 20 arrived as the raw README file, which keeps badges and HTML tags.

## Docs
- Markdown from `trafilatura`, as for articles, with the code fix above.
- Sample: `data/format_review/2_docs/05_..._code-fix.md`.
- Open: function entries such as `asyncio.create_task(...)` are not headings (42 on that page).

## Code files
- Sections from GitHub's symbol list: `##` for a class or top-level function, `###` for a method.
- Functions inside functions stay with their parent. Comments and decorators stay with what follows.
- Names go in backticks, so `__rsub__` keeps its underscores.
- Python from other sites: Python's built-in `ast`.
- YAML splits at `---`; Dockerfiles at instructions and comments.
- Open: GitHub's symbol list is undocumented and could change. For C it gives only where a function starts.

## Notebooks
- Text cells kept as written; code cells in fences with the language.
- Text results under `Output:`; images marked `[image]`.
- Without text cells: the function or class name, else the first-line comment, else `Cell N`. No invented titles.
- Splitting must ignore `#` lines inside code fences.
- Open: noisy results (such as `pip` notices) are kept.

## Table-heavy pages
- Read tables from the HTML with `lxml`, so cell text is not lost.
- Repeat merged values in every row they cover; put the caption above the table; keep one header row.
- Leave out layout and navigation tables.
- Repeat the header row if a long table is split later.
- Open: a page title can go missing (worldometers); footnotes lose their numbers; some cells get odd spacing.

## PDFs
1. Use the PDF's built-in outline when it has one (6 of 15 tested).
2. Otherwise, take short, standalone **bold** lines.
3. Numbering sets the level where present (`3.2.1` is `###`).
- Bold is judged from the font's name **and** its recorded weight, since `pypdf` has no bold flag.
- Open: about half of bold lines are not headings (167 of 314 were); headings in small capitals are missed (LoRA paper).
- No sample made yet.
- Not discussed: line breaks, split words, tables, superscripts, lost letters, the 50-page limit.

## Next
Chunking strategy (task 4).
