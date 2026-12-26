"""Chroma on disk: one collection per strategy."""

import chromadb
from chromadb.config import Settings

from indexer.chunk import Chunk
from indexer.config import INDEX_DIR


def client(path=None) -> chromadb.ClientAPI:
    """The Chroma folder at `path`, by default the search index (INDEX_DIR)."""
    folder = path or INDEX_DIR
    folder.mkdir(parents=True, exist_ok=True)
    return chromadb.PersistentClient(path=str(folder), settings=Settings(anonymized_telemetry=False))


def collection_name(strategy: str) -> str:
    return f"chunks_{strategy}"


def reset(strategy: str, settings: dict[str, str | int], path=None):
    """An empty collection; a full rebuild replaces the old one. The build settings are kept with it."""
    db = client(path)
    if collection_name(strategy) in {c.name if hasattr(c, "name") else c for c in db.list_collections()}:
        db.delete_collection(collection_name(strategy))
    return db.create_collection(collection_name(strategy), metadata={"hnsw:space": "cosine", **settings})


def add(collection, chunks: list[Chunk], vectors: list[list[float]], token_counts: list[int], batch: int = 500) -> None:
    for start in range(0, len(chunks), batch):
        part = chunks[start:start + batch]
        collection.upsert(
            ids=[c.chunk_id for c in part],
            embeddings=vectors[start:start + batch],
            documents=[c.text for c in part],
            metadatas=[{"strategy": c.strategy, "url": c.url, "title": c.title, "category": c.category,
                        "heading_path": c.heading_path, "chunk_index": c.chunk_index, "fallback": c.fallback,
                        "token_count": token_counts[start + i]} for i, c in enumerate(part)])


def search(query_vector: list[float], k: int, strategy: str) -> list[dict]:
    collection = client().get_collection(collection_name(strategy))
    found = collection.query(query_embeddings=[query_vector], n_results=k)
    return [{"text": text, "score": 1 - distance, **meta}
            for text, distance, meta in zip(found["documents"][0], found["distances"][0], found["metadatas"][0])]
