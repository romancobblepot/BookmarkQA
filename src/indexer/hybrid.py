"""Hybrid retrieval: the vector search and the BM25 keyword search, merged with Reciprocal Rank Fusion (RRF).

RRF gives a chunk the score  sum over the rankings of 1 / (c + rank)  (rank starts at 1). Only ranks are used, so the
two retrievers' very different score scales (cosine against BM25) never have to be compared. A chunk found by both
rises above a chunk found by one. c = 60 is the value from the original RRF paper (config.RRF_C).

Run: PYTHONPATH=src uv run python -m indexer.hybrid "query" B [--k-final 20] [--k-vector 15] [--k-bm25 30] [--weight-vector 1] [--weight-bm25 1]
"""

import argparse

from indexer import bm25
from indexer.config import RRF_C, RRF_K_BM25, RRF_K_FINAL, RRF_K_VECTOR, RRF_WEIGHT_BM25, RRF_WEIGHT_VECTOR, STRATEGIES
from indexer.embed import Embedder, make_embedder


def chunk_key(hit: dict) -> tuple[str, int]:
    return hit["url"], hit["chunk_index"]


def rrf(rankings: list[list[dict]], c: int = RRF_C, weights: list[float] | None = None) -> list[dict]:
    """Merge ranked hit lists (best first) into one list, best first. Each list counts `weights[i] / (c + rank)` (all 1 when
    `weights` is None), so a heavier list pulls its hits up.

    A hit is the dict the searches return; two hits are the same chunk when `chunk_key` agrees. Each result is the
    first-seen copy of the chunk with `score` replaced by the RRF score and `ranks` added: the 1-based rank in each
    input list, None where that list did not return the chunk. Equal scores keep the order of first appearance."""
    weights = weights or [1.0] * len(rankings)
    fused: dict[tuple[str, int], dict] = {}
    for position, ranking in enumerate(rankings):
        for rank, hit in enumerate(ranking, 1):
            entry = fused.setdefault(chunk_key(hit), {**hit, "score": 0.0, "ranks": [None] * len(rankings)})
            entry["score"] += weights[position] / (c + rank)
            entry["ranks"][position] = rank
    return sorted(fused.values(), key=lambda hit: -hit["score"])  # sorted() is stable


def search(query: str, strategy: str, k_final: int = RRF_K_FINAL, k_vector: int = RRF_K_VECTOR, k_bm25: int = RRF_K_BM25,
           embedder: Embedder | None = None, vector: list[float] | None = None,
           weight_vector: float = RRF_WEIGHT_VECTOR, weight_bm25: float = RRF_WEIGHT_BM25) -> list[dict]:
    """Take the top `k_vector` hits of the vector search and the top `k_bm25` of BM25, fuse them with weighted RRF and return
    the best `k_final`. `ranks` on each hit is [vector rank, bm25 rank]. `vector` is the embedded query when the caller has it."""
    if vector is None:
        vector = (embedder or make_embedder()).encode_queries([query])[0]
    from indexer import store  # here only: the query service imports this module for `rrf` and has no chromadb

    return rrf([store.search(vector, k_vector, strategy), bm25.search(query, strategy, k_bm25)],
               weights=[weight_vector, weight_bm25])[:k_final]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query")
    parser.add_argument("strategy", choices=STRATEGIES)
    parser.add_argument("--k-final", type=int, default=RRF_K_FINAL)
    parser.add_argument("--k-vector", type=int, default=RRF_K_VECTOR)
    parser.add_argument("--k-bm25", type=int, default=RRF_K_BM25)
    parser.add_argument("--weight-vector", type=float, default=RRF_WEIGHT_VECTOR)
    parser.add_argument("--weight-bm25", type=float, default=RRF_WEIGHT_BM25)
    args = parser.parse_args()
    for number, hit in enumerate(search(args.query, args.strategy, args.k_final, args.k_vector, args.k_bm25,
                                        weight_vector=args.weight_vector, weight_bm25=args.weight_bm25), 1):
        vector_rank, bm25_rank = hit["ranks"]
        where = f" > {hit['heading_path']}" if hit["heading_path"] else ""
        print(f"{number}. {hit['score']:.4f} (vector #{vector_rank}, bm25 #{bm25_rank})  {hit['title']}{where}\n"
              f"   {hit['url']}\n   {' '.join(hit['text'].split())[:160]}")


if __name__ == "__main__":
    main()
