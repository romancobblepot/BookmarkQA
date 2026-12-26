"""Retrieval eval on retriever_goldens.json, with no LLM: everything is checked against the golden's own quotes.

For each golden the query is searched in a strategy's collection and the top k chunks are compared with
`source_url` (the page) and `evidence` (word-for-word quotes from that page).

  page hit@k       a top-k chunk comes from the golden's page
  MRR              1 / rank of the first chunk from the golden's page
  evidence@k       share of the evidence quotes found in the top-k chunks together
  all evidence@k   share of goldens whose quotes are all found in the top-k chunks
  answer@k         share of goldens where the top-k chunks hold the evidence, or any `alternatives` group (another
                   passage on the page that answers the same question). Equal to all evidence@k where a golden has none.
  context chars    characters the top-k chunks put in front of the generator
  ceiling          share of quotes found in the page's Markdown at all (the best any chunking can do)

A quote is found when it appears in the text with everything but letters and digits removed, because the
quotes come from the plain-text pages and the chunks from the Markdown ones.

Run: PYTHONPATH=src uv run python -W ignore -m evals.eval_retriever [--k 1 3 5 10] [--mode vector|bm25|hybrid|rerank]
(--mode bm25 searches the BM25 keyword index and writes retriever_results_bm25.json; --mode hybrid fuses the vector top
--k-vector and the BM25 top --k-bm25 with RRF and writes retriever_results_hybrid.json; --mode rerank reorders the hybrid's top --pool with the cross-encoder and writes
retriever_results_rerank.json; vector is the default.)
"""

import argparse
import json
import re
import statistics
from collections import defaultdict
from pathlib import Path

from indexer import bm25, hybrid, rerank, store, tenant_search
from indexer.config import (EMBEDDING_MODEL, MARKDOWN_DIR, RERANK_MODEL, ROOT, RRF_K_BM25, RRF_K_FINAL, RRF_K_VECTOR, RRF_WEIGHT_BM25, RRF_WEIGHT_VECTOR,
                            STRATEGIES)
from indexer.embed import make_embedder
from indexer.pages import load_pages
from indexer.pinecone_store import PineconeStore, clean_url

GOLDENS = ROOT / "data" / "goldens" / "retriever_goldens.json"
RESULTS = ROOT / "data" / "eval" / "retriever_results.json"
RESULTS_BM25 = ROOT / "data" / "eval" / "retriever_results_bm25.json"
RESULTS_HYBRID = ROOT / "data" / "eval" / "retriever_results_hybrid.json"
RESULTS_RERANK = ROOT / "data" / "eval" / "retriever_results_rerank.json"


def squash(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.lower())


def answered(groups: list[list[str]], text: str) -> bool:
    """True when every quote of at least one group is in `text` (both already squashed)."""
    return any(all(q in text for q in group) for group in groups)


def evaluate(strategy: str, goldens: list[dict], search, ks: list[int], pages: dict[str, str]) -> list[dict]:
    """`search(number, golden, n)` returns the top n hits for the golden at that position (best first)."""
    rows = []
    for number, golden in enumerate(goldens):
        hits = search(number, golden, max(ks))
        evidence = [squash(q) for q in golden["evidence"]]
        groups = [evidence] + [[squash(q) for q in group] for group in golden.get("alternatives", [])]
        row = {"id": golden["id"], "category": golden["category"], "source_url": golden["source_url"],
               "ceiling": sum(q in pages.get(golden["source_url"], "") for q in evidence) / len(evidence),
               "first_page_rank": next((i + 1 for i, h in enumerate(hits) if h["url"] == golden["source_url"]), None)}
        for k in ks:
            top = hits[:k]
            joined = squash(" ".join(h["text"] for h in top))
            found = [q in joined for q in evidence]
            row[f"page_hit@{k}"] = any(h["url"] == golden["source_url"] for h in top)
            row[f"evidence@{k}"] = sum(found) / len(found)
            row[f"all_evidence@{k}"] = all(found)
            row[f"answer@{k}"] = answered(groups, joined)
            row[f"context_chars@{k}"] = sum(len(h["text"]) for h in top)
        rows.append(row)
    return rows


def summarize(rows: list[dict], ks: list[int]) -> dict[str, float]:
    mean = lambda key: statistics.mean(float(r[key]) for r in rows)
    summary = {"goldens": len(rows), "ceiling": mean("ceiling"),
               "mrr": statistics.mean(1 / r["first_page_rank"] if r["first_page_rank"] else 0 for r in rows)}
    for k in ks:
        for name in ("page_hit", "evidence", "all_evidence", "answer", "context_chars"):
            summary[f"{name}@{k}"] = mean(f"{name}@{k}")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--k", type=int, nargs="+", default=[1, 3, 5, 10])
    parser.add_argument("--mode", choices=["vector", "bm25", "hybrid", "rerank"], default="vector",
                        help="vector search (default), the BM25 keyword index, both fused with RRF (indexer.hybrid), or the hybrid's "
                             "top --pool reordered by the cross-encoder (indexer.rerank)")
    parser.add_argument("--pool", type=int, default=RRF_K_FINAL, help="rerank: how many hybrid candidates the cross-encoder reads")
    parser.add_argument("--rerank-model", default=RERANK_MODEL, help="rerank: cohere:<model>, voyage:<model> (hosted API) or a Hugging Face id")
    parser.add_argument("--strategy", nargs="+", default=list(STRATEGIES), choices=list(STRATEGIES), help="chunking strategies to evaluate")
    parser.add_argument("--dry-run", action="store_true", help="rerank: count what would be sent to the API, send nothing, write nothing")
    parser.add_argument("--goldens", type=Path, default=GOLDENS, help="retriever goldens to evaluate (default: the 180 main goldens)")
    parser.add_argument("--tag", default="", help="added to the results file name, e.g. --tag mini -> retriever_results_hybrid_mini.json")
    parser.add_argument("--k-vector", type=int, default=RRF_K_VECTOR, help="hybrid: hits taken from the vector search")
    parser.add_argument("--k-bm25", type=int, default=RRF_K_BM25, help="hybrid: hits taken from BM25")
    parser.add_argument("--weight-vector", type=float, default=RRF_WEIGHT_VECTOR, help="hybrid: weight of the vector ranking in the RRF")
    parser.add_argument("--weight-bm25", type=float, default=RRF_WEIGHT_BM25, help="hybrid: weight of the BM25 ranking in the RRF")
    parser.add_argument("--tenant", help="search this tenant's namespace on Pinecone instead of the local index (chunking B only)")
    parser.add_argument("--seed", type=int, help="fixes which model of the query mix embeds each question, so two runs get the same vectors")
    args = parser.parse_args()
    if args.tenant:
        args.strategy = ["B"]
    ks = sorted(args.k)
    goldens = json.loads(args.goldens.read_text(encoding="utf-8"))
    pages = {p.url: squash(p.body) for p in load_pages(MARKDOWN_DIR)}
    if args.mode == "bm25":
        vectors, label, out = None, "BM25 keyword index", RESULTS_BM25
    else:
        seeded = args.seed is not None and EMBEDDING_MODEL.startswith("mix:")
        embedder = make_embedder(seed=args.seed) if seeded else make_embedder()
        vectors, label = embedder.encode_queries([g["query"] for g in goldens]), embedder.name
        out = RESULTS
        if args.mode == "hybrid":
            label, out = (f"hybrid RRF (vector top {args.k_vector} + BM25 top {args.k_bm25}, weights {args.weight_vector}:{args.weight_bm25}, "
                          f"{embedder.name})"), RESULTS_HYBRID
        if args.mode == "rerank":
            reranker = rerank.make_reranker(args.rerank_model)
            if args.dry_run:
                reranker = rerank.CountingReranker(reranker)
            label, out = (f"rerank {reranker.name} over hybrid RRF (vector top {args.k_vector} + BM25 top {args.k_bm25}, pool {args.pool}, "
                          f"{embedder.name})"), RESULTS_RERANK

    def pinecone_searcher():
        index = PineconeStore()
        original = {clean_url(url): url for url in pages}  # Pinecone holds urls without tracking parameters; the goldens have them

        def found(number: int, golden: dict, n: int) -> list[dict]:
            query = golden["query"]
            if args.mode == "vector":
                hits = tenant_search.dense(args.tenant, vectors[number], index, n)
            elif args.mode == "bm25":
                hits = tenant_search.keyword(args.tenant, query, index, n)
            else:
                size = args.pool if args.mode == "rerank" else n
                hits = tenant_search.search(query, args.tenant, vectors[number], index, args.k_vector, args.k_bm25, size,
                                            weights=[args.weight_vector, args.weight_bm25])
                if args.mode == "rerank":
                    hits = rerank.rerank(query, hits, reranker, n)
            return [{**hit, "url": original.get(hit["url"], hit["url"])} for hit in hits]

        return found

    if args.tenant:
        label = f"Pinecone ({args.mode}): {label}"

    def searcher(strategy: str):
        if args.tenant:
            return pinecone_searcher()
        if args.mode == "vector":
            return lambda number, golden, n: store.search(vectors[number], n, strategy)
        if args.mode == "bm25":
            return lambda number, golden, n: bm25.search(golden["query"], strategy, n)
        if args.mode == "rerank":
            return lambda number, golden, n: rerank.search(golden["query"], strategy, n, args.pool, args.k_vector, args.k_bm25,
                                                           vector=vectors[number], reranker=reranker)
        return lambda number, golden, n: hybrid.search(golden["query"], strategy, n, args.k_vector, args.k_bm25, vector=vectors[number],
                                                          weight_vector=args.weight_vector, weight_bm25=args.weight_bm25)
    results = {"embedding_model": label, "ks": ks, "strategies": {}}
    for strategy in args.strategy:
        rows = evaluate(strategy, goldens, searcher(strategy), ks, pages)
        by_category = defaultdict(list)
        for row in rows:
            by_category[row["category"]].append(row)
        results["strategies"][strategy] = {"summary": summarize(rows, ks), "rows": rows,
                                           "by_category": {c: summarize(r, ks) for c, r in by_category.items()}}
    if args.dry_run and args.mode == "rerank":
        print(f"Dry run, nothing sent: {reranker.name} would get {reranker.requests} requests with {reranker.texts} chunk texts "
              f"({reranker.chars:,} characters) plus the {len(goldens)} questions, for {len(args.strategy)} strategy(ies).")
        return
    if args.tag:
        out = out.with_name(f"{out.stem}_{args.tag}{out.suffix}")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, indent=1), encoding="utf-8")

    first = args.strategy[0]
    print(f"{len(goldens)} goldens, {label}; ceiling {first} {results['strategies'][first]['summary']['ceiling']:.2f}\n")
    labels = [("page_hit", "page hit"), ("evidence", "evidence"), ("all_evidence", "all evidence"), ("answer", "answer"), ("context_chars", "context chars")]
    print(f"{'':16}" + "".join(f"{s} k={k:<3}".rjust(11) for k in ks for s in args.strategy))
    for key, label in labels:
        cells = "".join(f"{results['strategies'][s]['summary'][f'{key}@{k}']:{'.0f' if key == 'context_chars' else '.2f'}}".rjust(11)
                        for k in ks for s in args.strategy)
        print(f"{label:16}{cells}")
    print(f"{'MRR':16}" + "".join(f"{results['strategies'][s]['summary']['mrr']:.2f}".rjust(11) for s in args.strategy))
    print("\nBy category (evidence, page hit at the largest k, then answer at k=5 if present):")
    kk = 5 if 5 in ks else ks[-1]
    for category in sorted(results["strategies"][first]["by_category"]):
        line = f"{category:24}"
        for s in args.strategy:
            c = results["strategies"][s]["by_category"][category]
            line += f"  {s}: ev@{kk} {c[f'evidence@{kk}']:.2f} ans@{kk} {c[f'answer@{kk}']:.2f} page@{kk} {c[f'page_hit@{kk}']:.2f} ceil {c['ceiling']:.2f}"
        print(line)
    print(f"\nPer-golden rows: {out}")


if __name__ == "__main__":
    main()
