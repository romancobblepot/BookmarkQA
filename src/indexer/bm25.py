"""BM25 keyword index: exact-word retrieval over the same chunks as the vector index.

The index is built from a strategy's Chroma collection, so both retrievers hold identical chunks. It is one
JSON file per strategy in data/bm25/. Words are lowercase letters and digits (Unicode ligatures such as "fi"
are expanded first); there is no stemming and no stop-word list, because BM25's idf already gives common
words almost no weight.

Run: PYTHONPATH=src uv run python -m indexer.bm25 build [--strategy A|B|both]
     PYTHONPATH=src uv run python -m indexer.bm25 search "query" B [-k 5]
"""

import argparse
import json
import math
import re
import unicodedata
from collections import Counter

from indexer.config import BM25_B, BM25_DIR, BM25_K1, SOURCE_INDEX_DIR, STRATEGIES

_cache: dict[str, dict] = {}


def tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKC", text).lower())


def path(strategy: str):
    return BM25_DIR / f"bm25_{strategy}.json"


def build_index(strategy: str, texts: list[str], metas: list[dict]) -> dict:
    postings: dict[str, list[list[int]]] = {}
    lengths = []
    for i, text in enumerate(texts):
        words = tokenize(text)
        lengths.append(len(words))
        for term, count in Counter(words).items():
            postings.setdefault(term, []).append([i, count])
    return {"strategy": strategy, "k1": BM25_K1, "b": BM25_B, "n_docs": len(texts),
            "avg_len": sum(lengths) / max(len(lengths), 1), "doc_len": lengths, "postings": postings,
            "docs": [{"text": t, "meta": m} for t, m in zip(texts, metas)]}


def build(strategy: str) -> dict:
    from indexer import store  # here only: the worker imports this module for `tokenize` and has no chromadb

    found = store.client(SOURCE_INDEX_DIR).get_collection(store.collection_name(strategy)).get(include=["documents", "metadatas"])
    order =sorted(range(len(found["ids"])), key=lambda i: found["ids"][i])  # the same file for the same chunks
    index = build_index(strategy, [found["documents"][i] for i in order], [found["metadatas"][i] for i in order])
    BM25_DIR.mkdir(parents=True, exist_ok=True)
    path(strategy).write_text(json.dumps(index), encoding="utf-8")
    _cache.pop(strategy, None)
    return index


def load(strategy: str) -> dict:
    if strategy not in _cache:
        if not path(strategy).exists():
            raise SystemExit(f"No BM25 index for strategy {strategy}: run `python -m indexer.bm25 build` first.")
        _cache[strategy] = json.loads(path(strategy).read_text(encoding="utf-8"))
    return _cache[strategy]


def rank(index: dict, query: str, k: int) -> list[tuple[int, float]]:
    """The k best (document number, BM25 score) pairs. Documents with no query word are never returned."""
    n, avg, k1, b = index["n_docs"], index["avg_len"], index["k1"], index["b"]
    scores: dict[int, float] = {}
    for term in set(tokenize(query)):
        posting = index["postings"].get(term, [])
        idf = math.log(1 + (n - len(posting) + 0.5) / (len(posting) + 0.5))
        for doc, tf in posting:
            norm = tf + k1 * (1 - b + b * index["doc_len"][doc] / avg)
            scores[doc] = scores.get(doc, 0.0) + idf * tf * (k1 + 1) / norm
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:k]


def search(query: str, strategy: str, k: int = 5) -> list[dict]:
    """The same hit shape as store.search: {"text", "score", **chunk metadata}."""
    index = load(strategy)
    return [{"text": index["docs"][doc]["text"], "score": score, **index["docs"][doc]["meta"]}
            for doc, score in rank(index, query, k)]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    make = sub.add_parser("build")
    make.add_argument("--strategy", default="both", choices=[*STRATEGIES, "both"])
    find = sub.add_parser("search")
    find.add_argument("query")
    find.add_argument("strategy", choices=STRATEGIES)
    find.add_argument("-k", type=int, default=5)
    args = parser.parse_args()
    if args.command == "build":
        for strategy in STRATEGIES if args.strategy == "both" else (args.strategy,):
            index = build(strategy)
            print(f"Strategy {strategy}: {index['n_docs']} chunks, {len(index['postings'])} distinct words, "
                  f"mean {index['avg_len']:.0f} words per chunk -> {path(strategy)}")
        return
    for rank_no, hit in enumerate(search(args.query, args.strategy, args.k), 1):
        where = f" > {hit['heading_path']}" if hit["heading_path"] else ""
        print(f"{rank_no}. {hit['score']:.2f}  {hit['title']}{where}\n   {hit['url']}\n   {' '.join(hit['text'].split())[:200]}")


if __name__ == "__main__":
    main()
