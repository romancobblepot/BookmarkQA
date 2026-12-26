"""Embed the chunks already in the index with another embedding model, into a separate index folder.

The chunks (ids, texts, metadata) are copied from the main index (`data/index`) unchanged, so only the embedding model differs
and a comparison with the main index tests the model and nothing else. The BM25 files are shared (same chunks).
A hosted model (cohere:<model>) receives the chunk texts and nothing else: no url, title or id. A run that stops can be started
again: chunks already in the new index are skipped.

Run: PYTHONPATH=src uv run python -m indexer.reembed --strategy B [--dry-run]
The model and the target folder are the defaults in config.py (INDEXER_EMBEDDING_MODEL and INDEXER_INDEX_NAME override them).
"""

import argparse

import chromadb
from chromadb.config import Settings

from indexer import store
from indexer.config import EMBEDDING_MODEL, INDEX_DIR, SOURCE_INDEX_DIR, STRATEGIES
from indexer.embed import ApiEmbedder, MixedQueryEmbedder, make_embedder

SOURCE_DIR = SOURCE_INDEX_DIR


def reembed(strategy: str, embedder, source_dir=SOURCE_DIR, batch: int = 96, dry_run: bool = False) -> dict:
    """Copy the strategy's collection from `source_dir` into the current index folder, embedding the texts with `embedder`."""
    if source_dir.resolve() == INDEX_DIR.resolve():
        raise SystemExit("the new index must be another folder: set INDEXER_INDEX_NAME")
    source = chromadb.PersistentClient(path=str(source_dir), settings=Settings(anonymized_telemetry=False))
    found = source.get_collection(store.collection_name(strategy)).get(include=["documents", "metadatas"])
    ids, texts, metas = found["ids"], found["documents"], found["metadatas"]
    target = None
    done: set[str] = set()
    if not dry_run:
        existing = {c.name if hasattr(c, "name") else c for c in store.client().list_collections()}
        if store.collection_name(strategy) in existing:
            target = store.client().get_collection(store.collection_name(strategy))
            done = set(target.get(include=[])["ids"])
    todo = [i for i, chunk_id in enumerate(ids) if chunk_id not in done]
    print(f"Strategy {strategy}: {len(ids)} chunks in the main index, {len(done)} already in the new index, {len(todo)} to embed "
          f"({sum(len(texts[i]) for i in todo):,} characters)")
    for start in range(0, len(todo), batch):
        part = todo[start:start + batch]
        vectors = embedder.encode([texts[i] for i in part])
        if dry_run:
            continue
        if target is None:  # created after the first answer, when the vector size is known
            target = store.client().create_collection(store.collection_name(strategy), metadata={
                "hnsw:space": "cosine", "embedding_model": embedder.name, "dimensions": len(vectors[0]),
                "copied_from": f"{source_dir.name}/{store.collection_name(strategy)}"})
        target.upsert(ids=[ids[i] for i in part], embeddings=vectors, documents=[texts[i] for i in part],
                      metadatas=[metas[i] for i in part])
        print(f"  embedded {min(start + batch, len(todo))}/{len(todo)}", flush=True)
    return {"chunks": len(ids), "embedded": len(todo)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--strategy", default="B", choices=STRATEGIES)
    parser.add_argument("--dry-run", action="store_true", help="count what would be sent, call nothing (hosted models only)")
    args = parser.parse_args()
    embedder = make_embedder(EMBEDDING_MODEL, **({"dry_run": True} if args.dry_run else {}))
    print(f"embedding model {embedder.name} into {INDEX_DIR}")
    result = reembed(args.strategy, embedder, dry_run=args.dry_run)
    embedder = embedder.embedders[0] if isinstance(embedder, MixedQueryEmbedder) else embedder  # a mix embeds chunks with its first model
    if isinstance(embedder, ApiEmbedder):
        print(f"{embedder.requests} requests, {embedder.texts} chunk texts, {embedder.chars:,} characters"
              f"{' would be sent' if args.dry_run else ' sent'}")
    print(result)


if __name__ == "__main__":
    main()
