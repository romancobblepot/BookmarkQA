"""Hybrid search for one tenant on Pinecone: a dense search and a BM25 search in the tenant's namespace, merged with the same RRF as
the local hybrid (`hybrid.rrf`). The tenant id is a required argument with no default, and `PineconeStore` refuses to search without
a namespace, so no path can search across tenants or in a shared space."""

from concurrent.futures import ThreadPoolExecutor

from indexer import hybrid, tenants
from indexer.config import RRF_K_BM25, RRF_K_FINAL, RRF_K_VECTOR, RRF_WEIGHT_BM25, RRF_WEIGHT_VECTOR
from indexer.pinecone_store import PineconeStore, search_text

FIELDS = ["text", "url", "title", "category", "heading_path", "chunk_index"]
MAX_QUERY_WORDS = 200


def to_hits(matches: list[dict]) -> list[dict]:
    """Pinecone matches in the hit shape of the local searches: {"text", "score", url, title, category, heading_path, chunk_index}."""
    return [{"id": match.get("_id", ""), "score": match["_score"], **{field: match.get(field, "") for field in FIELDS},
             "chunk_index": int(match["chunk_index"])} for match in matches]


def _scoped(index: PineconeStore, tenant_id: str) -> PineconeStore:
    if not tenants.TENANT_ID.fullmatch(tenant_id or ""):
        raise ValueError("a valid tenant id is required")
    return index.for_namespace(tenant_id)


def dense(tenant_id: str, vector: list[float], index: PineconeStore, k: int) -> list[dict]:
    """The tenant's `k` chunks nearest to the embedded query."""
    score_by = {"type": "dense_vector", "fields": ["embedding"], "values": [float(x) for x in vector]}
    return to_hits(_scoped(index, tenant_id).search(score_by, k, FIELDS))


def keyword(tenant_id: str, query: str, index: PineconeStore, k: int) -> list[dict]:
    """The tenant's `k` best chunks by BM25. Pinecone gets the query's words as the local tokenizer splits them, as the stored
    `search_text` was made; a query with no such words finds nothing."""
    store = _scoped(index, tenant_id)
    words = " ".join(search_text(query).split()[:MAX_QUERY_WORDS])
    return to_hits(store.search({"type": "text", "fields": ["search_text"], "query": words}, k, FIELDS)) if words else []


def search(query: str, tenant_id: str, vector: list[float], index: PineconeStore, k_vector: int = RRF_K_VECTOR,
           k_bm25: int = RRF_K_BM25, k_final: int = RRF_K_FINAL, weights: list[float] | None = None) -> list[dict]:
    """The fused candidates of this tenant for `query` (`vector` is the embedded query). The two searches run at the same time, one
    thread each; the vector ranking still goes first into the fusion, whichever answers first, and if either fails the search fails."""
    _scoped(index, tenant_id)  # refuse a bad tenant id before any request
    index.host  # looked up here once, not by both threads
    with ThreadPoolExecutor(max_workers=2) as pool:
        nearest = pool.submit(dense, tenant_id, vector, index, k_vector)
        worded = pool.submit(keyword, tenant_id, query, index, k_bm25)
        rankings = [nearest.result(), worded.result()]
    return hybrid.rrf(rankings, weights=weights or [RRF_WEIGHT_VECTOR, RRF_WEIGHT_BM25])[:k_final]
