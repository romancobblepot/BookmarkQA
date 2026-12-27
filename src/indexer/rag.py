"""The whole RAG pipeline: question -> hybrid search (vector + BM25, RRF) -> rerank -> top chunks -> generator -> answer.

`RagPipeline.invoke(question)` returns what the end-to-end evals score: the question, the context (the chunk texts the generator saw),
the answer, and the sources (url and heading of each chunk, for showing to a person; they are not sent to the generator).

Run: PYTHONPATH=src uv run python -m indexer.rag "your question" [--k 5] [--strategy B] [--generate-model openrouter:qwen/qwen3.8-27b]
"""

import argparse

from indexer import rerank, telemetry
from indexer.config import CONFIDENCE_TIERS, CONTEXT_FORMAT, CONTEXT_ORDER, GENERATE_MODEL, RERANK_TIE_GAP, RRF_K_FINAL, STRATEGIES
from indexer.generate import ABSTAIN, chunk_labels, distinct_pages, link_citations, make_generator


def confidence_of(best: float) -> str:
    """The tier of a best rerank score: the last of CONFIDENCE_TIERS whose lower bound it reaches."""
    tier = CONFIDENCE_TIERS[0][0]
    for name, lower in CONFIDENCE_TIERS:
        if best >= lower:
            tier = name
    return tier


def order_context(hits: list[dict], order: str = CONTEXT_ORDER, gap: float = RERANK_TIE_GAP) -> list[dict]:
    """The hits in the order the generator reads them. "rank": as given (best reranker score first). "page": pages in the order of their
    best chunk, and the chunks of one page by `chunk_index`, so a passage that was cut into two chunks reads as it does on the page.
    "ties": the rank order, except that a run of neighbours whose `rerank_score` is within `gap` of the one before (a near-tie) is put in
    page order among itself; chunks of different pages in a run keep their rank order."""
    if order == "rank":
        return list(hits)
    if order == "ties":
        ordered: list[dict] = []
        run: list[dict] = []
        for hit in hits:
            if run and abs(run[-1]["rerank_score"] - hit["rerank_score"]) <= gap + 1e-9:
                run.append(hit)
            else:
                ordered += order_context(run, "page")
                run = [hit]
        return ordered + order_context(run, "page")
    if order != "page":
        raise ValueError(f"unknown context order {order!r}, use 'page', 'rank' or 'ties'")
    first_seen: dict[str, int] = {}
    for place, hit in enumerate(hits):
        first_seen.setdefault(hit["url"], place)
    return sorted(hits, key=lambda hit: (first_seen[hit["url"]], hit["chunk_index"]))


class RagPipeline:
    def __init__(self, strategy: str = "B", k: int = 5, pool: int = RRF_K_FINAL, generator=None, reranker=None, embedder=None,
                 order: str = CONTEXT_ORDER, context_format: str = CONTEXT_FORMAT, min_rerank_score: float = 0.0, confidence: bool = False) -> None:
        if context_format not in ("plain", "labelled"):
            raise ValueError(f"unknown context format {context_format!r}, use 'plain' or 'labelled'")
        self.strategy, self.k, self.pool, self.order, self.context_format = strategy, k, pool, order, context_format
        self.min_rerank_score = min_rerank_score  # 0 = give the generator every chunk and always call it (the evals); the query service passes config.MIN_RERANK_SCORE
        self.confidence = confidence  # True (the query service): the result says how well the best chunk matches, and a weak match changes the prompt
        self.generator = generator or make_generator()
        self.reranker, self.embedder = reranker, embedder  # None: the defaults from config.py are made on first use

    def retrieve(self, query: str, candidates=None) -> list[dict]:
        """The reranked chunks for `query`. `candidates(query)` gives the hybrid hits to rerank (the query service passes a search of
        one tenant's namespace); without it the local hybrid search is used."""
        if candidates is None:
            hits = rerank.search(query, self.strategy, self.k, self.pool, embedder=self.embedder, reranker=self.reranker)
        else:
            found = candidates(query)
            with telemetry.stage("rerank"):
                hits = rerank.rerank(query, found, self.reranker or rerank.make_reranker(), self.k) if found else []
        return order_context(hits, self.order)

    def plan(self, query: str, candidates=None, page_versions=None) -> dict:
        """Everything before the answer is written: retrieve, drop the chunks below the minimum score, read the used pages' counters, and work out what the
        generator is given (`context`, `labels` when the chunks are labelled, `extra`, the weak-match note). `finish` then makes the result from the answer;
        `invoke` is the two with the generator between. The chat streams the answer between them (11.146)."""
        retrieved = self.retrieve(query, candidates)
        if telemetry.current() is not None:  # which chunks were found, without their text or address: a short hash of the page, the chunk number, scores, ranks
            telemetry.note(returned=[{"page": telemetry.page_id(str(hit.get("url", ""))), "chunk": hit.get("chunk_index"), "rerank": hit.get("rerank_score"), "ranks": hit.get("ranks")} for hit in retrieved])
        hits = retrieved
        if self.min_rerank_score > 0:  # a chunk below the minimum is not given to the generator, even if fewer than k are left (user, 2026-12-23)
            hits = [hit for hit in retrieved if hit.get("rerank_score") is None or hit["rerank_score"] >= self.min_rerank_score]
            if len(hits) < len(retrieved):
                telemetry.note(dropped_low=len(retrieved) - len(hits))
        pages = (page_versions([hit["url"] for hit in hits]) or {}) if page_versions and hits else {}  # the used pages' counters, read before the answer is written (11.142)
        context = [hit["text"] for hit in hits]
        scores = [hit["rerank_score"] for hit in hits if hit.get("rerank_score") is not None]
        tier = confidence_of(max(scores)) if self.confidence and scores else None
        if not hits and retrieved:  # nothing close enough: no call, no tokens
            telemetry.note(generation_skipped=True, best_rerank=round(max(h.get("rerank_score") or 0.0 for h in retrieved), 4))
        labels = (chunk_labels([hit["url"] for hit in hits], [hit["chunk_index"] for hit in hits], [hit.get("title", "") for hit in hits])
                  if hits and self.context_format == "labelled" else None)
        return {"query": query, "hits": hits, "context": context, "pages": pages, "tier": tier, "labels": labels,
                "extra": {"confidence": "low"} if tier == "low" else {}}  # only the weak tier changes what the generator is told

    def invoke(self, query: str, candidates=None, page_versions=None) -> dict:
        plan = self.plan(query, candidates, page_versions)
        if not plan["hits"]:
            answer = ABSTAIN
        else:
            with telemetry.stage("generate"):
                answer = (self.generator.generate(query, plan["context"], plan["labels"], **plan["extra"]) if plan["labels"] is not None
                          else self.generator.generate(query, plan["context"], **plan["extra"]))
        return self.finish(plan, answer, page_versions is not None)

    def finish(self, plan: dict, answer: str, with_pages: bool = False) -> dict:
        query, hits, context, pages, tier = plan["query"], plan["hits"], plan["context"], plan["pages"], plan["tier"]
        abstained = answer.strip().startswith(ABSTAIN)  # the same test the evals use
        if not abstained and plan["labels"] is not None:  # the page numbers the answer wrote, "[2]", become links to those pages (11.266)
            answer = link_citations(answer, distinct_pages(hits))
        telemetry.note(abstained=abstained)
        # An answer that says the pages do not hold the answer cites nothing (user, 2026-12-23): the chunks that were looked at stay in the log.
        sources = [] if abstained else [{"url": hit["url"], "title": hit.get("title", ""), "heading_path": hit.get("heading_path", ""), "rerank_score": hit["rerank_score"]} for hit in hits]
        result = {"query": query, "context": context, "answer": answer, "sources": sources, "chunk_ids": [hit.get("id", "") for hit in hits]}  # ids: what a chat keeps (11.139)
        if with_pages:
            result["pages"] = pages
        if self.confidence:
            result["confidence"] = "none" if abstained or tier is None else tier
            telemetry.note(confidence=result["confidence"])
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("query")
    parser.add_argument("--strategy", choices=STRATEGIES, default="B")
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--generate-model", default=GENERATE_MODEL)
    args = parser.parse_args()
    pipeline = RagPipeline(args.strategy, args.k, generator=make_generator(args.generate_model))
    result = pipeline.invoke(args.query)
    print(result["answer"], "\n\nSources:")
    for number, source in enumerate(result["sources"], 1):
        print(f"{number}. {source['url']}  [{source['heading_path']}]")
    print(f"\n{pipeline.generator.last}")
