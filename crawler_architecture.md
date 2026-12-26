# Crawler architecture

The Iteration 7 design, chosen as the best solution (2026-12-10). It includes one fix made after the last full run (the "Loading" screen check), covered by tests but not re-run.

Section 9 holds the output formats agreed on 2026-12-11. They are **not implemented yet**; sections 1–8 describe what the crawler does today.

## 1. Overview

```
Chrome "Bookmarks" file
        │  bookmarks.py
        ▼
SQLite (data/crawler.db) ──► crawl.py ──► fallback ladder (fetchers.py)
        ▲                       │                  │ response
        │                       │                  ▼
        │                       │        extract + classify (classify.py)
        │                       │                  │
        │                       ◄── best attempt ──┘
        └── attempts, pages, raw HTML (data/html/)
                                │
                           report.py ──► Iteration_N.json + Markdown summary
```

| Module | Job |
|---|---|
| `crawler/bookmarks.py` | Import web URLs from every bookmark folder, one row per URL |
| `crawler/crawl.py` | Run the crawl, climb the ladder, pick the best attempt, store results |
| `crawler/fetchers.py` | The six fetch strategies |
| `crawler/classify.py` | Extract title and text, name the outcome |
| `crawler/github.py` | Recognise GitHub URLs and build raw-file addresses |
| `crawler/report.py` | Benchmarks and per-URL JSON log |

**Stack:** Python 3.12, uv, `httpx`, `curl_cffi`, Playwright (installed Google Chrome), `trafilatura`, `pypdf`, SQLite, pytest.

## 2. Fallback ladder

Each URL starts at rung 1. A later rung runs only if the best result so far is one it can help with.

| # | Strategy | What it does | Tried when the best result is | Helps with |
|---|---|---|---|---|
| 1 | `plain_get` | `httpx` GET, default headers | always first | Ordinary pages |
| 2 | `browser_headers` | `httpx` GET with Chrome User-Agent and Accept headers | `blocked`, `error`, `timeout` | Sites refusing script User-Agents |
| 3 | `curl_cffi` | Client that mimics Chrome's TLS and HTTP fingerprint | `blocked`, `error`, `timeout`, `dead` | Fingerprint-based refusals |
| 4 | `github_raw` | Fetch the README or file from `raw.githubusercontent.com` | `thin` (repository root or file only) | GitHub pages that are mostly menus |
| 5 | `headless` | Real Chrome runs the page's scripts | `blocked`, `error`, `timeout`, `thin`, `dead` | JavaScript-built pages, self-completing checks |
| 6 | `url_variants` | Same path on the sibling host (`www.` added or removed, `m.` removed), over https | `dead`, `error`, `timeout` | Moved or retired host names |

`success` and `login_required` end the climb.

Successes by strategy in the last run (run 11, 187 in all): `plain_get` 135, `browser_headers` 30, `headless` 15, `github_raw` 5, `curl_cffi` 2, `url_variants` 0.

### What headless Chrome does
1. Opens a fresh, empty context per page: sandbox on, downloads off.
2. Waits for the DOM (10 s), then for the network to go quiet (4 s).
3. If a bot check is showing, waits up to 6 s for it to finish by itself.
4. On Notion hosts only, clicks to open collapsed sections (at most 20).
5. If the page has under 200 words and a frame holds more (over 100), takes the frame's content. Consent, ad, captcha and payment frames are skipped.

### Choosing the best attempt
Order, best first: `success`, `thin`, `login_required`, `dead`, `blocked`, `timeout`, `error`. Between equal outcomes, more words wins. Exceptions:

- A sign-in page or "not found" seen by the browser replaces a `thin` result.
- A bot check or error screen seen by the browser replaces a `thin` result under 20 words.
- If a short page already has 20 or more words, the browser's version must add 20 or more to replace it (otherwise menus win).
- An address variant replaces the result only if it succeeds. A variant that lands on the home page is rejected.

## 3. Other fallbacks and retries

### Text extraction (`extract`)
Current behaviour. The agreed replacement formats are in section 9.

| Content | Method |
|---|---|
| PDF | First 50 pages; title from metadata, else file name |
| Plain text | As is; notebooks (`.ipynb`) give their cells |
| YouTube | Video description (generic site text is ignored) |
| GitHub | README or rendered file, plus pinned repositories on profiles |
| Other HTML | 1. `trafilatura`<br>2. if under 100 words, `trafilatura` favouring recall<br>3. if still short, the `<main>` element, only if it has 500 or more words |

Cookie banners are removed before extraction.

### Retries
| Retry | Detail |
|---|---|
| Between rungs | Wait 2 s, or the server's `Retry-After` on a 429 (up to 30 s) |
| `dead` pages | Tried again at the end of the run before being called dead |
| Empty-handed articles | Article pages still `thin` are retried one at a time, so a busy browser doesn't cost them |
| Interrupted run | Running the same iteration again resumes it |

## 4. Outcomes

| Outcome | Rules |
|---|---|
| `success` | Title and content (below) |
| `thin` | Page fetched, no usable content |
| `login_required` | 401 or 402; redirect to a sign-in address; paywall marked in the page's structured data; "Log in" title; short page asking to sign in |
| `blocked` | 403, 429 or 999; short bot-check page |
| `dead` | 404 or 410; domain does not resolve; short "not found" or "form is missing" page |
| `timeout` | Time limit reached |
| `error` | Other 4xx or 5xx; short error screen; redirect to another site that shows nothing; any other failure |

"Short" means under 100 words. Title and text guesses are not applied to short GitHub pages.

### What counts as content
- 100 or more words with a title.
- YouTube: a real description.
- **Short article pages** count if all of these hold:
  - Title and some text.
  - Not a "Loading" or JavaScript notice, redirect notice, copyright footer or cookie banner.
  - Known to be complete: the browser also saw it, or it is a file (not HTML), or a bot check stopped the browser after 20 or more words were fetched.
- Pages matching `non_article.txt` (carts, searches, apps, feeds) never count when short.

`non_article.txt` affects both which short pages count and the success benchmark, so review it when bookmarks change.

## 5. Limits and politeness

| Setting | Value |
|---|---|
| Time per attempt / per URL | 15 s / 60 s |
| Concurrent HTTP attempts / browser pages | 16 / 4 |
| Per host | One URL at a time, 1 s apart |
| Largest response | 30 MB |

Settings live in `CONFIG` in `crawler/crawl.py`, and each run records the values it used.

## 6. Data

| Table | Fields |
|---|---|
| `bookmarks` | url, title, folder, category |
| `runs` | id, iteration, config, started_at, finished_at |
| `attempts` | run_id, url, strategy, status_code, error, duration_s, outcome |
| `pages` | run_id, url, final_url, title, text, words, html_path, outcome, strategy |

Raw HTML is saved under `data/html/<run>/`; PDF and text bodies are not saved. All data stays on this machine.

## 7. Boundaries

- No sign-in, no use of your Chrome cookies, no paywall bypass.
- CAPTCHAs are not solved. The only clicks are Notion's collapsed sections.
- No public archives (your decision).
- robots.txt is not checked (your decision).
- TLS certificate checks stay on.
- Links on pages are not followed.

## 8. Performance and known limits

| Metric (run 11) | Result | Target |
|---|---|---|
| Unreachable | 53 of 256 | As few as possible |
| Success, reachable article pages | 98.9% (181 of 183)* | 90% or more |
| URLs ending in `error` | 2.3% | 2% or less |
| Time per URL, median / 95th | 1.1 s / 12.7 s | 3 s / 30 s |
| Full run | 4.1 min | 10 min or less |

\*One of these was a "Loading" screen, since fixed; without it, 98.4% (calculated, not re-run).

- A half-loaded page with a few words can still pass as success.
- Slow or bot-protected pages vary between runs.
- A sleeping Mac stalls the run. Use `caffeinate -i` to prevent idle sleep.
- Not built: re-running only the failed URLs.

## 9. Output format (agreed 2026-12-11, not implemented)

Decided in the format review (tasks 1–3 of `plan_11122026.md`; 120 pages crawled into a separate review database, samples and counts in `data/format_review/`). **The crawler still produces the plain text described in section 3.** Chunking (task 4) is agreed in section 11.

### 9.1 How a page is routed
The first match wins. These are cheap checks on the response and the URL; no classifier is added. The PDF, `.ipynb` and GitHub checks already exist in `extract`; the code-file and table rules are proposed.

| Check | Format |
|---|---|
| Response is a PDF (content type, or `.pdf` in the URL) | PDF |
| URL path ends `.ipynb` | Notebook |
| GitHub blob or raw URL with a code extension (`.py`, `.js`, `.yaml`, `Dockerfile`, …) | Code file |
| GitHub repository root | README (same as articles) |
| Any other HTML | Articles and Docs format |

- **Tables are not a page type.** The table step runs on every HTML page.
- **Docs and articles share one format**, so they need no separate detection.
- **Gaps:** a code file or notebook outside GitHub would fall to the HTML path (a raw `.py` file would need an extension check); a PDF served as `application/octet-stream` with no `.pdf` in the URL would be missed. Neither appeared in the review set.

### 9.2 Summary
| Category | Output | Headings come from | Status |
|---|---|---|---|
| Articles | Markdown from `trafilatura` | The page's `<h1>`–`<h6>` tags | Agreed |
| Code files | Markdown, code in fences | Class and function names | Agreed |
| Notebooks | Markdown, one block per cell | Text cells; else names, comments or cell number | Agreed |
| Table-heavy | `trafilatura` for text, tables read from the HTML | HTML heading tags | Agreed |
| PDFs | Markdown | Outline, else bold lines | Agreed |
| GitHub README | Same as articles | The README's heading tags | Agreed |
| Docs | Same as articles | The page's heading tags | Agreed |

### 9.3 Code fix (articles, GitHub README, Docs)
Take each code block (`<pre>`) out of the page before extraction and put it back in a code fence afterwards. The `¶` heading links are removed at the same step.

| Code blocks kept line by line | As is | With the fix |
|---|---|---|
| Articles | 25 of 27 | 26 of 27 |
| GitHub README | 146 of 168 | 168 of 168 |
| Docs | 523 of 752 | 722 of 752 |

### 9.4 Articles
- Switch `trafilatura` to Markdown output: headings, lists, bold, inline code and tables are marked.
- Code blocks use the code fix above.
- Not kept: links, images, maths.

### 9.5 GitHub README
- Markdown from `trafilatura`, as for articles, instead of today's code that joins everything into one line.
- One extra step first: remove GitHub's wrapper around each heading. Without it only 3 of 283 headings survive; with it, 280.
- Code blocks use the code fix above. Tested on 18 saved READMEs: 280 of 283 headings and all 168 code blocks kept. No sample made yet.
- Open: 2 of 20 arrived as the raw README file, which keeps badges and HTML tags.

### 9.6 Docs
- Markdown from `trafilatura`, as for articles, with the code fix above.
- Sample: `data/format_review/2_docs/05_..._code-fix.md`.
- Open: function entries such as `asyncio.create_task(...)` are not headings (42 on that page).

### 9.7 Code files
- Sections from GitHub's symbol list: `##` for a class or top-level function, `###` for a method.
- Functions inside functions stay with their parent. Comments and decorators stay with what follows.
- Names go in backticks, so `__rsub__` keeps its underscores.
- Python from other sites: Python's built-in `ast`.
- YAML splits at `---`; Dockerfiles at instructions and comments.
- Open: GitHub's symbol list is undocumented and could change. For C it gives only where a function starts.

### 9.8 Notebooks
- Text cells kept as written; code cells in fences with the language.
- Text results under `Output:`; images marked `[image]`.
- Without text cells: the function or class name, else the first-line comment, else `Cell N`. No invented titles.
- Splitting must ignore `#` lines inside code fences.
- Open: noisy results (such as `pip` notices) are kept.

### 9.9 Table-heavy pages
- Read tables from the HTML with `lxml`, so cell text is not lost.
- Repeat merged values in every row they cover; put the caption above the table; keep one header row.
- Leave out layout and navigation tables.
- Repeat the header row if a long table is split later.
- Open: a page title can go missing (worldometers); footnotes lose their numbers; some cells get odd spacing.

### 9.10 PDFs
1. Use the PDF's built-in outline when it has one (6 of 15 tested).
2. Otherwise, take short, standalone **bold** lines.
3. Numbering sets the level where present (`3.2.1` is `###`).
- Bold is judged from the font's name **and** its recorded weight, since `pypdf` has no bold flag.
- Open: about half of bold lines are not headings (167 of 314 were); headings in small capitals are missed (LoRA paper).
- No sample made yet.
- Not discussed: line breaks, split words, tables, superscripts, lost letters, the 50-page limit.

### 9.11 Markdown versions of the review pages (built 2026-12-12)
`build_markdown.py` writes one `.md` per reachable review page to `data/format_review_md/<category>/` (same file name as the `.txt`; 113 files: 20 articles, 20 docs, 20 README, 18 code and notebooks, 19 table-heavy, 16 PDFs). Each file starts with `url` and `title`. The `.txt` files and the crawler are unchanged. Re-fetched files (PDFs, notebooks, GitHub symbol lists) are cached in `data/format_review_cache/`.

| What was built | Result |
|---|---|
| Headings | Kept through a stand-in step, because the extractor dropped headings that hold a link or anchor (Kubernetes, PostgreSQL, PNG spec). Headings it still drops are mostly menus and footers |
| Code blocks (HTML) | 38 of 697 lost on docs, 4 of 56 on table-heavy: the extractor drops whole sections of some pages (Django queries, Redis) |
| Tables | Read from the HTML; 11 of 103 lost (PNG spec examples, one x-rates table). Layout and navigation tables are left out |
| Code files | Split by GitHub's symbol list: 9 files; 3 of them with a partial list because GitHub timed out. YAML and the Dockerfile template are split by the file itself |
| Notebooks | 442 text cells, 305 code cells, 204 text outputs, 29 images |
| PDFs | 6 with an outline, 9 without (bold lines). NCBI's PDF is now served as a web page, so its stored text is kept with no headings |

- Not done: line breaks and split words in PDFs, links, images, maths. Wikipedia `[edit]` is removed from headings only.
- Open: the README that arrived raw (2) is kept as is. Bold lines that are not headings remain in PDFs without an outline (the Raft figure labels).
- Run: `uv run python build_markdown.py`

## 10. Commands

```
uv run python -m crawler.bookmarks "Profile 1"      # import bookmarks
caffeinate -i uv run python -m crawler.crawl N      # crawl as iteration N
uv run python -m crawler.report N                   # write Iteration_N.json, print summary
uv run pytest -q                                    # tests (141, crawler and indexer)
```
The indexer commands (build, reembed, rerank, evals) are listed in 11.6.


## 11. The hosted system (condensed)

> This public copy keeps sections 1 to 10 as they were. The full design log (every decision, measurement and live check, hundreds of sections) is private and not published. Comments in the code that say "crawler_architecture.md 11.NNN" point into that private log. This section is a short summary of what those sections built, and it may be behind the code.

**What it is.** A question-and-answer service over a person's own bookmarks. A browser extension (or the web app) sends the bookmark list to an API; workers fetch and index the pages; the person asks questions in a chat and gets answers that come only from their own pages, with sources.

**Parts (folders).**

| Part | Where | Job |
|---|---|---|
| Crawler | `crawler/` | Sections 1 to 10: fetch ladder, classify, report |
| Indexer library | `src/indexer/` | Cleaning to Markdown, chunking, embedding, hybrid search (vectors plus BM25), reranking, answer generation, chat, limits |
| Ingest API | `src/indexer/ingest_service.py` | Receives bookmarks, file uploads and removal requests; queues work |
| Workers | `src/indexer/worker.py` | `urls` worker (fetch, browser fallback, clean, chunk, embed, store) and `files` worker (PDF and other uploads) |
| Query service | `src/indexer/service.py`, `chat_service.py` | `POST /query`, and `POST /chat` as a server-sent event stream |
| Web app | `webapp/` | Sign-in, bookmark and file lists, chat |
| Extension | `extension/` | Reads bookmarks in the browser (read-only) and sends only URL, title, folder and dates |
| Deploy files | `deploy/`, `docker/`, `.github/workflows/` | Task definitions, IAM policy examples, alarms, WAF rules, images, CI and a button-started deploy |
| Evaluations | `evals/`, `data/goldens*`, `docs/chat_quality_evals.md` | Retrieval, generation, router, safety and chat tests with question sets |

**Flow.** Extension or web app, then the ingest API (token checked on every request), then a queue, then a worker: fetch the page (plain request first, headless browser when the page needs it), clean it to Markdown, split it into chunks, embed the chunks, store the vectors in a vector index kept per person (namespace per tenant) and the page text in object storage. A question goes to the query service: a small router decides whether the question needs the bookmarks at all; if it does, the service searches (vectors and BM25), reranks, and asks a language model to answer only from the retrieved chunks, with sources. Repeated questions are answered from a cache. Chats are stored in a key-value table.

**Rules that shape the design.**
- Answers come only from the person's own pages; nothing else is used as a source.
- Every request carries a sign-in token; the person's id comes from the token, never from the request body. One person cannot see another's pages, chats or files.
- Logins, paywalls and CAPTCHAs are not bypassed; the fetcher refuses private and local addresses (no requests into the cloud network).
- Per-person limits (tokens per hour and day, ingestion jobs, uploads) are enforced in a conditional-write table; running out gives a 429 with the time to wait.
- Page text goes only to the services listed for it in the private log (embedding, reranking, generation, storage); an evaluation judge sees question, ideal answer and retrieved text only for test sets.
- Everything runs on ARM64 containers; secrets come from the cloud secret store, never from the repository.

**Quality.** Retrieval, answer faithfulness, routing, safety (leakage, toxicity, out-of-scope) and multi-turn chat are measured with the question sets in `data/goldens*` and the scripts in `evals/`. Results and the reasoning behind each choice are in the private log; `docs/chat_quality_evals.md` has the chat results.

**Placeholders.** This copy has had personal values replaced: tenant ids are `t_aaaaaaaaaaaaaaaa` (real) and `t_bbbbbbbbbbbbbbbb` (test) in the check scripts, and file paths say `<project folder>`. The live check scripts in `deploy/checks/` refuse to run against any tenant but the test tenant you put in them.
