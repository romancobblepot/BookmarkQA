"""Rebuild the chunks: read the pages, chunk them, embed them with the LOCAL model, store them in the source index
(`data/index`), build the BM25 keyword index, print a report. The search index (INDEX_DIR, embedded with EMBEDDING_MODEL) is made
from these chunks by `python -m indexer.reembed`; run it after a rebuild, or searches keep using the old chunks.

Run: PYTHONPATH=src uv run python -m indexer.build [--strategy A|B|both] [--source FOLDER]
"""

import argparse
import logging
import statistics
from collections import Counter
from pathlib import Path

from indexer import bm25
from indexer.chunk import Chunk
from indexer.chunk_a import chunk_a, chunk_a_by_tokens
from indexer.chunk_b import chunk_b
from indexer.config import CHUNK_OVERLAP, CHUNK_SIZE, LOCAL_EMBEDDING_MODEL, MARKDOWN_DIR, SOURCE_INDEX_DIR, STRATEGIES
from indexer.embed import Embedder
from indexer.pages import Page, load_pages

log = logging.getLogger("indexer")


def chunk_page(strategy: str, page: Page, embedder: Embedder, notes: Counter) -> list[Chunk]:
    if strategy == "A":
        return chunk_a(page)
    chunks = chunk_b(page, embedder.count_tokens, embedder.max_tokens, notes)
    return chunks if chunks is not None else chunk_a_by_tokens(page, embedder.count_tokens, embedder.max_tokens)


def build(strategy: str, pages: list[Page], embedder: Embedder) -> None:
    from indexer import store  # here only: the worker imports this module for `chunk_page` and has no chromadb

    notes: Counter = Counter()
    chunks: list[Chunk] = []
    empty = []
    for page in pages:
        if not page.body.strip():
            empty.append(page.path.name)
            continue
        made = chunk_page(strategy, page, embedder, notes)
        if not made:
            empty.append(page.path.name)
        chunks += made
    tokens = [embedder.count_tokens(c.text) for c in chunks]
    for chunk, count in zip(chunks, tokens):
        if count > embedder.max_tokens:
            notes["chunk over the model's limit (the model cuts it off)"] += 1
            log.warning("over the limit (%d > %d tokens): %s #%d", count, embedder.max_tokens, chunk.url, chunk.chunk_index)
    vectors = embedder.encode([c.text for c in chunks], progress=True)
    settings = {"embedding_model": embedder.name, "dimensions": embedder.dimensions, "max_tokens": embedder.max_tokens,
                "chunk_size": CHUNK_SIZE, "chunk_overlap": CHUNK_OVERLAP}
    store.add(store.reset(strategy, settings, SOURCE_INDEX_DIR), chunks, vectors, tokens)
    bm25.build(strategy)  # the keyword index always matches the chunks just stored
    ordered = sorted(tokens)
    print(f"\nStrategy {strategy}: {len(pages)} pages read, {len(chunks)} chunks written, {len(empty)} pages with no chunks")
    print(f"  tokens per chunk: min {ordered[0]}, median {statistics.median(ordered):.0f}, "
          f"p95 {ordered[int(len(ordered) * .95) - 1]}, max {ordered[-1]} (model limit {embedder.max_tokens})")
    print(f"  pages chunked by A instead of B: {len({c.url for c in chunks if c.fallback})}")
    for name, number in sorted(notes.items()):
        print(f"  {name}: {number}")
    for name in empty:
        print(f"  no chunks: {name}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strategy", default="both", choices=[*STRATEGIES, "both"])
    parser.add_argument("--source", type=Path, default=MARKDOWN_DIR)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    pages = load_pages(args.source)
    print(f"{len(pages)} pages from {args.source}; local embedding model {LOCAL_EMBEDDING_MODEL}; chunks go to {SOURCE_INDEX_DIR}")
    embedder = Embedder(LOCAL_EMBEDDING_MODEL)
    for strategy in STRATEGIES if args.strategy == "both" else (args.strategy,):
        build(strategy, pages, embedder)


if __name__ == "__main__":
    main()
