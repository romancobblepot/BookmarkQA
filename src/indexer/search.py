"""Search one strategy's collection.

Run: PYTHONPATH=src uv run python -m indexer.search "query" B [-k 5]
"""

import argparse

from indexer import store
from indexer.config import STRATEGIES
from indexer.embed import Embedder, make_embedder


def search(query: str, strategy: str, k: int = 5, embedder: Embedder | None = None) -> list[dict]:
    embedder = embedder or make_embedder()
    return store.search(embedder.encode_queries([query])[0], k, strategy)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query")
    parser.add_argument("strategy", choices=STRATEGIES)
    parser.add_argument("-k", type=int, default=5)
    args = parser.parse_args()
    for rank, hit in enumerate(search(args.query, args.strategy, args.k), 1):
        where = f" > {hit['heading_path']}" if hit["heading_path"] else ""
        print(f"{rank}. {hit['score']:.3f}  {hit['title']}{where}\n   {hit['url']}\n   {' '.join(hit['text'].split())[:200]}")


if __name__ == "__main__":
    main()
