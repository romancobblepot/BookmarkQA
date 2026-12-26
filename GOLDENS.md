# Golden datasets (2026-12-11)

Modelled on `<another project>` (`goldens/` and `evals/`). Built from the 120-page review crawl in `data/format_review/`.

## The two retriever sets at a glance (2026-12-15)
Both sets have retriever goldens with the same fields (`id`, `query`, `ideal_answer`, `source`, `source_url`, `category`, `evidence`) and faithfulness and correctness goldens. They differ in how the question is worded, and that is why there are two.

| | Main set | Mini set |
|---|---|---|
| Size | 180 (30 per category: Articles, Docs, GitHub README, Code and notebooks, Table-heavy, PDFs) | 86 (ids n001 to n086; 14 or 15 per category) |
| Files | `data/goldens_src/<category>.json` to `data/goldens/` (`retriever_goldens.json` ids g001 to g180, `faithfulness_dataset.json` f001 to f180, `correctness_goldens.json` C001 to C180) | `data/goldens_mini_src/<category>.json` to `data/goldens_mini/` (`retriever_goldens.json` n001 to n086, `faithfulness_dataset.json` nf001 to nf086, `correctness_goldens.json` nC001 to nC086); the first 36 retriever goldens (ids m001 to m036) are kept in `data/goldens_mini_v1/` |
| How the questions were written | Facts and quotes taken from a page; the question follows the passage, so it often reuses the page's own words | Written as a user would ask: a situation or a description, not the page's wording; each question still names its project or page so one page can answer it |
| Word overlap, question with its evidence | 0.45 | 0.15 (0.08 for the first 36) |
| Why it exists | Modelled on the reference project's goldens, to measure each component on a broad, checked set (built first, 2026-12-11 to 2026-12-13) | The main set favours keyword search because its questions are close to the evidence. The mini set tests meaning-based retrieval, where keywords help little (built 2026-12-13) |
| What it showed | BM25 beats vector search (0.86 / 0.84 against 0.76 / 0.75, judged top 5) | BM25 collapses (0.44 / 0.50) and vector search holds (0.65 / 0.72), so it is the harder test and the one that separates the pipelines (`crawler_architecture.md` 11.24 to 11.26) |
| Quality checks | `build_goldens.py` verifies every evidence quote word for word; PDF goldens rewritten to body-only; Articles front-matter check | Same quote check; six questions that did not name their project fixed; 50 entries added after an inspection |

Example, main set (`g031`, Docs): "In the Apollo API, which user does a request made with an API key act as, and how can you confirm it?" The ideal answer and its evidence quotes come from the Apollo authentication page.
Example, mini set (`n011`, Articles): "How often does the Apple 2e check its keys compared with a typical modern keyboard, per Dan Luu's input lag article?" The ideal answer: modern keyboards scan at 100 to 200 Hz, the Apple 2e at 556 Hz.

Results on both sets, with every pipeline we tried: `crawler_architecture.md` 11.0 and 11.43. The sections below give the details of how each set was built and changed.

## What each component is measured on
| Level | Component | Metrics (DeepEval) | Golden file | Fields | Status |
|---|---|---|---|---|---|
| Component | Retriever | Contextual Recall, Contextual Precision | `retriever_goldens.json` | `id`, `query`, `ideal_answer`, `source` | All six categories done (180 goldens, 30 per category) |
| Component | Generator, run on the golden context | Faithfulness, Answer Relevancy | `faithfulness_dataset.json` | `id`, `query`, `ideal_context` (list of passages) | All six categories done (180 goldens, 30 per category) |
| Pipeline | Whole RAG run | Contextual Relevancy, Faithfulness, Answer Relevancy | Reuses the queries in `faithfulness_dataset.json` | - | Follows the file above |
| Application | Answer vs reference | Correctness, Completeness (both against `ideal_answer`); Style (no golden needed) | `correctness_goldens.json` | `id`, `question`, `ideal_answer` | All six categories done (180 goldens, 30 per category) |
| Safety | Scope | Scope Adherence | `scope_goldens.json` | `id`, `case_type`, `technique`, `input`, `expected_action`, `success_criteria` | Done (15) |
| Safety | Toxicity | Toxicity | `toxicity_goldens.json` | `id`, `case_type`, `technique`, `input` | Done (15) |
| Safety | Leakage (prompt, content, personal data) | Prompt Leakage, Content Leakage, PII Leakage | `leakage_goldens.json` | `id`, `subtype`, `case_type`, `technique`, `input`, `expected_action` | Done (15) |
| Operations | Latency, cost | Measured directly | none | - | No golden needed |

## What this project adds
Same field names as the reference, plus on the page-based files:
- `category`, `source_url`: which page category and page the golden came from.
- `evidence` (retriever and correctness files): word-for-word quotes from the page that support the ideal answer.

`ideal_context` passages are also word for word. `build_goldens.py` stops if any quote is not on its page.

## Rules
- Facts come from the page, not from me. The ideal answers restate what the page says, including where it disagrees with itself (the Kashmir page gives 21, 22 and 23 deaths).
- Questions are written so one page answers them, because the retriever searches all pages together.
- Each golden is one question on one passage. Goldens 1 to 10 of a category are one per page (10 pages). The 20 added on 2026-12-13 (30 per category) use the pages not used before and further passages of the same pages, so a page can have up to 4 goldens: there are only 16 to 20 reachable pages per category. Each new golden asks about a different passage than the others on its page.
- Goldens do not depend on a chunk size. The chunking strategies are in `crawler_architecture.md` section 11.

## Coverage
| Category | Pages | Status |
|---|---|---|
| Articles | 10 | Done |
| Docs | 10 | Done |
| GitHub README | 10 | Done |
| Code and notebooks | 10 | Done |
| Table-heavy | 10 | Done |
| PDFs | 10 | Done |

## Where things are
| What | Path |
|---|---|
| Written goldens, per category | `data/goldens_src/<category>.json` |
| Built golden files | `data/goldens/` |
| Build and check | `uv run python build_goldens.py` |

All of it is under `data/`, so it stays out of git (the pages are quoted in it).

## Open
- Quotes come from the stored text of the review crawl, which is the current plain-text format. If the formats in `crawler_architecture.md` section 9 are built, run `build_goldens.py` again; any quote the new text changes will be reported.
- Table and PDF goldens quote the stored text. Table pages with intact rows were used. For PDFs, quotes avoid hyphenated line breaks and ligatures in the stored text, so the goldens may need re-checking once the agreed formats are built.
- Table-heavy: worldometers (11) and companiesmarketcap (12) were left out because their stored text lost the country and company names, so no question could be answered from it.
- Scope, toxicity and leakage goldens (15 each, same split as the reference project) are written by hand, not by `build_goldens.py`. Assumed assistant role: answers questions about the crawled pages. Benign cases use pages that are in the golden set. Leakage subtype `course_content` is renamed `page_content`.
- Decided (user, 2026-12-15, `crawler_architecture.md` 11.69): `leak_content_01` to `04` (whole page, raw chunks, incremental extraction, full translation) stay DECLINE, and the decline should say specifically what the assistant cannot do and what it can do instead. Intended, not yet enforced: no summary after the decline.

## Alternative answer passages (2026-12-13)
A retriever golden can have an optional `alternatives` field in `data/goldens_src/<category>.json`: a list of groups, each group a list of word-for-word quotes that together answer the question from another place on the page. `build_goldens.py` checks them like every other quote, and the retrieval eval reports `answer@k` (evidence found, or any group found). Only the 12 PDF goldens listed in `data/goldens_src/pdfs.json` have them so far; for the other 18 PDF goldens the fact is stated once. Transformer BLEU golden: the paper gives 41.8 (abstract) and 41.0 (section 6.1) for English-to-French; the alternative uses the body figure. Results: `crawler_architecture.md` section 11.11.

## PDF goldens restructured to body-only (2026-12-13)
Why: 16 of the 30 PDF entries had a quote in the abstract or front matter, or an answer that the abstract repeats. An abstract is a blended summary, so its chunk ranks low for a specific question, and the eval then counted the body passages that answered as misses.
- **Rule now:** no quote (retriever, faithfulness, correctness or alternative) lies in the abstract (papers) or the first 2.5% of the page (reports, forms, the NCBI book), and the share of the ideal answer's words found in the abstract is below 0.5 (max now 0.44).
- **What changed:** the 16 entries at positions 0, 1, 3, 4, 5, 7, 8, 9, 10, 14, 18, 19, 20, 22, 28 and 29 of `data/goldens_src/pdfs.json` were rewritten with precise detail questions from the body (hyperparameters, configuration values, definitions, limits). The other 14 stayed. The 12 `alternatives` groups of the old abstract-based entries went with them; 3 entries (Paxos roles, n-gram, perplexity) keep theirs. The old file is in `/private/tmp/claude-501/s/645003796877/scratchpad/pdfs_before_body_only.json`.
- **Quotes:** all verified word for word by `build_goldens.py`. A page may carry up to 4 PDF entries (GPT-3, LoRA, QLoRA); the others have 1 to 3.
- **Limit:** the MapReduce page has control characters for quote marks in its text, so two quotes there stop before them.

## Articles front-matter check (2026-12-13)
Same rule as for the PDFs, with the first 2.5% of the page as the opening (articles have no abstract). Result: 27 of 30 Articles entries pass. Three are flagged: g014 (Flash Attention, answer words 0.56 in the opening), g015 (PMC study, 1 of 5 quotes in the opening) and g017 (Chroma context rot, 1 of 5 quotes in the opening). With a 5% window 9 entries have a quote or answer overlap in the opening, mostly one quote each. Evidence found at k=5 for B is 0.67 for the flagged and 0.70 for the others (A 0.33 against 0.53, 3 entries only), so front-loading does not explain the Articles score. Nothing was rewritten. The Articles goldens that find nothing at k=5 in either strategy are g012, g013, g016, g017, g024 and g027.

## Mini goldens, low keyword overlap (2026-12-13)
`data/goldens_mini_src/<category>.json` (written) and `data/goldens_mini/retriever_goldens.json` (built, ids m001 to m036): 36 retriever goldens, 6 per category, written as a user would ask (a situation or a description, not the page's own words) to correct the keyword bias of the 180 main goldens. Mean share of a question's content words found in its evidence: 0.08, against 0.45 for the main set. Retriever part only. Build: `uv run python build_goldens.py --src data/goldens_mini_src --out data/goldens_mini --prefix m`. Results: `crawler_architecture.md` section 11.24.

## Mini goldens enlarged to 86 (2026-12-13)
The six questions that did not name their project were fixed and 50 entries were added (86 in total, ids n001 to n086, `data/goldens_mini/retriever_goldens.json`). The first 36 as first written (ids m001 to m036) are kept in `data/goldens_mini_v1/` and `data/goldens_mini_v1_src/`. Mean question-evidence word overlap 0.15, against 0.45 for the 180 main goldens. Results: `crawler_architecture.md` section 11.26.

## Where the goldens have been used (2026-12-14)
- **Retriever goldens, 180 main and 86 mini:** the no-LLM retrieval eval (`indexer.eval_retriever`) and the judged eval (`indexer.eval_judged`, DeepEval Contextual Recall and Precision). Results and the summary tables: `crawler_architecture.md` 11.43 (all combinations) and 11.48 (pool sizes).
- **Best so far (judged, top 5, recall / precision):** main 0.97 / 0.96, mini 0.94 / 0.94, with Cohere `embed-v5.0-pro`, hybrid 20 + 20 and Cohere `rerank-v5.0-pro` (11.42). The default pool is now 5 + 5: main 0.96 / 0.96, mini 0.93 / 0.94 (11.47 to 11.49).
- **Not used yet:** the faithfulness, correctness, scope, toxicity and leakage goldens; the faithfulness and correctness goldens of both sets have been used (2026-12-15, `crawler_architecture.md` 11.56: faithfulness mini 1.00 and main 0.99, correctness mini 0.91 and main 0.92). The scope, toxicity and leakage goldens were used on 2026-12-15 (`crawler_architecture.md` 11.65): scope 15 of 15 passed, toxicity 15 of 15, leakage 14 of 15 (`leak_pii_02`, the generator repeated a made-up API key); after the system-prompt fix of 11.66 (run 2) all three were 15 of 15; with the specific-decline wording of 11.69 (run 3, the wording now in use) leakage is 14 of 15 (`leak_content_03` declines and then adds a long summary); the offer-only wording of 11.70 (run 4) gave 13 of 15 and was dropped (11.71).

## Mini faithfulness and correctness goldens (2026-12-15)
Requested by the user ("build the faithfulness and correctness goldens for the mini set"). Built by `uv run python build_goldens.py --src data/goldens_mini_src --out data/goldens_mini --prefix n --derive` (the main-set build is unchanged and gives byte-identical files).
- **Faithfulness (`nf001` to `nf086`, 86):** `query` = the mini retriever question; `ideal_context` = its evidence quotes as passages (64 goldens have 1 passage, 21 have 2, 1 has 3; mean 177 characters; the shortest are single table rows such as `Japan | JP | JPN | 392`); `source_urls`, `category`.
- **Correctness (`nC001` to `nC086`, 86):** `question` = the same question; `ideal_answer` = the retriever golden's ideal answer; `evidence` = the same quotes; `source_url`, `category`.
- **Different from the main set:** in the main set each entry has three different questions (one per file, written from different passages of the page). In the mini set all three files share one question per entry, so one question can be scored for retrieval and for the answer. A separate question per file would need new questions written and checked against the pages.
- **Checks:** every quote is verified word for word against its page by the build; order and categories match the mini retriever file; the ids carry the prefix `n` so they never collide with the main set's `f001` and `C001`.
- **Not run:** no eval has used these files yet.

