"""Rerank: score each retrieved chunk against the query with a cross-encoder and put the best first.

The first stage (indexer.hybrid) is cheap and finds candidates: vector top 20 + BM25 top 20 fused with RRF, 20 returned. A reranker
reads the query and one chunk together, which is more exact, so it only sees those 20. It reorders the pool; it cannot find a chunk
the first stage missed.

A reranker is named by a spec string:
  "cohere:rerank-v3.5", "voyage:rerank-2.5",
  "openrouter:cohere/rerank-5-pro"            a hosted API (the last one through the OpenRouter gateway, key OPENROUTER_API_KEY). Only the query and the chunk texts are sent: no url, title or id.
                                              The key is read by its exact name from the environment or `.env`, never printed.
  "BAAI/bge-reranker-v2-m3"                   a Hugging Face model run on this machine (the weights are downloaded once).

Run: PYTHONPATH=src uv run python -m indexer.rerank "query" B [--k-final 5] [--pool 20] [--model cohere:rerank-v3.5]
"""

import argparse
import hashlib
import json
import logging
import os
import time

import httpx

from indexer.config import OPENROUTER_PROVIDER, RERANK_MODEL, ROOT, RRF_K_BM25, RRF_K_FINAL, RRF_K_VECTOR, STRATEGIES
from indexer.embed import Embedder

CACHE_DIR = ROOT / "data" / "rerank_cache"
API_PROVIDERS = {  # provider -> (endpoint, name of the environment variable that holds the key)
    "cohere": ("https://api.cohere.com/v2/rerank", "COHERE_API_KEY"),
    "voyage": ("https://api.voyageai.com/v1/rerank", "VOYAGE_API_KEY"),
    "openrouter": ("https://openrouter.ai/api/v1/rerank", "OPENROUTER_API_KEY"),  # the model id keeps its slash: openrouter:cohere/rerank-5-pro
}


def read_key(name: str) -> str:
    """The value of exactly this variable: the environment first, then the project's `.env`. Nothing else is read."""
    if os.environ.get(name):
        return os.environ[name]
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            key, _, value = line.strip().removeprefix("export ").partition("=")
            if key == name and value.strip():
                return value.strip().strip("\"'")
    raise SystemExit(f"{name} is not set (put it in the environment or in .env in the project folder)")


class Reranker:
    """A cross-encoder from Hugging Face, run on this machine."""

    def __init__(self, name: str) -> None:
        from sentence_transformers import CrossEncoder

        logging.getLogger("transformers").setLevel(logging.ERROR)
        self.name = name
        self.model = CrossEncoder(name)  # the weights are downloaded once

    def score(self, query: str, texts: list[str]) -> list[float]:
        """One score per text, higher is a better answer to the query. Scores are only comparable within one query."""
        if not texts:
            return []
        return [float(s) for s in self.model.predict([(query, text) for text in texts], batch_size=32, show_progress_bar=False)]


class ApiReranker:
    """A hosted reranking API (Cohere or Voyage). Scores are cached on disk by a hash of the query and the chunk text, so a text
    that was scored before is never sent again; the cache holds hashes and scores only. With `cache_dir=None` nothing is kept: every
    call is sent, and threads using one reranker share no scores (the query service; its repeats are answered by `indexer.cache`)."""

    def __init__(self, spec: str, client: httpx.Client | None = None, cache_dir=CACHE_DIR, retries: int = 8) -> None:
        provider, _, model = spec.partition(":")
        if provider not in API_PROVIDERS or not model:
            raise ValueError(f"unknown reranker API '{spec}' (use cohere:<model>, voyage:<model> or openrouter:<model>)")
        self.name, self.provider, self.model, self.retries = spec, provider, model, retries
        self.url, self.key_name = API_PROVIDERS[provider]
        self.client = client or httpx.Client(timeout=60)
        self.cache_file = cache_dir / f"{provider}_{model.replace('/', '_').replace(':', '_')}.json" if cache_dir else None
        self.cache: dict[str, float] = json.loads(self.cache_file.read_text()) if self.cache_file and self.cache_file.exists() else {}
        self.requests = 0  # calls made to the API in this run

    @staticmethod
    def _id(query: str, text: str) -> str:
        return hashlib.sha256(f"{query}\x00{text}".encode()).hexdigest()

    def pending(self, query: str, texts: list[str]) -> list[str]:
        """The texts that would be sent: those with no cached score."""
        return [t for t in texts if self._id(query, t) not in self.cache]

    def _post(self, body: dict) -> dict:
        headers = {"Authorization": f"Bearer {read_key(self.key_name)}", "Content-Type": "application/json"}
        for attempt in range(self.retries + 1):
            response = self.client.post(self.url, json=body, headers=headers)
            if response.status_code == 429 or response.status_code >= 500:  # rate limit or a server hiccup: wait and try again
                time.sleep(float(response.headers.get("retry-after") or min(60, 2 ** attempt * 3)))
                continue
            if response.status_code >= 400:
                raise RuntimeError(f"{self.provider} rerank failed: HTTP {response.status_code} {response.text[:200]}")
            return response.json()
        raise RuntimeError(f"{self.provider} rerank still failing after {self.retries} retries (HTTP {response.status_code})")

    def score(self, query: str, texts: list[str]) -> list[float]:
        known = self.cache if self.cache_file else {}  # without a cache file the scores live only for this call
        todo = list(dict.fromkeys(self.pending(query, texts)))  # each missing text once
        if todo:
            body = {"model": self.model, "query": query, "documents": todo}
            body.update({"top_k": len(todo), "truncation": True} if self.provider == "voyage" else {"top_n": len(todo)})
            if self.provider == "openrouter":
                body["provider"] = OPENROUTER_PROVIDER
            answer = self._post(body)
            self.requests += 1
            for item in answer["data"] if self.provider == "voyage" else answer["results"]:
                known[self._id(query, todo[item["index"]])] = float(item["relevance_score"])
            if self.cache_file:
                self.cache_file.parent.mkdir(parents=True, exist_ok=True)
                self.cache_file.write_text(json.dumps(self.cache))
        return [known[self._id(query, t)] for t in texts]


class CountingReranker:
    """Stands in for a reranker in a dry run: sends nothing, counts what would be sent. Scores are all 0."""

    def __init__(self, real) -> None:
        self.real, self.name, self.requests, self.texts, self.chars = real, real.name, 0, 0, 0

    def score(self, query: str, texts: list[str]) -> list[float]:
        send = self.real.pending(query, texts) if hasattr(self.real, "pending") else texts
        if send:
            self.requests, self.texts, self.chars = self.requests + 1, self.texts + len(set(send)), self.chars + sum(map(len, set(send)))
        return [0.0] * len(texts)


def make_reranker(spec: str = RERANK_MODEL, **options):
    """An `ApiReranker` for "cohere:...", "voyage:..." and "openrouter:..." (`options` go to it), otherwise a local Hugging Face
    cross-encoder."""
    return ApiReranker(spec, **options) if spec.partition(":")[0] in API_PROVIDERS else Reranker(spec)


def rerank(query: str, hits: list[dict], reranker, k: int | None = None) -> list[dict]:
    """The hits ordered by reranker score, best first, cut to `k`. Copies each hit and adds `rerank_score` and `first_rank` (its
    place before reranking, 1-based); the input list is not changed. Ties keep the first-stage order."""
    scores = reranker.score(query, [hit["text"] for hit in hits])
    scored = [{**hit, "rerank_score": score, "first_rank": number} for number, (hit, score) in enumerate(zip(hits, scores), 1)]
    scored.sort(key=lambda hit: -hit["rerank_score"])  # sort is stable
    return scored[:k]


def search(query: str, strategy: str, k_final: int, pool: int = RRF_K_FINAL, k_vector: int = RRF_K_VECTOR, k_bm25: int = RRF_K_BM25,
           embedder: Embedder | None = None, vector: list[float] | None = None, reranker=None) -> list[dict]:
    """Hybrid search for `pool` candidates, rerank them, return the best `k_final`."""
    from indexer import hybrid  # here only: the worker imports this module for `read_key` and has no chromadb

    candidates = hybrid.search(query, strategy, pool, k_vector, k_bm25, embedder=embedder, vector=vector)
    return rerank(query, candidates, reranker or make_reranker(), k_final)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("query")
    parser.add_argument("strategy", choices=STRATEGIES)
    parser.add_argument("--k-final", type=int, default=5)
    parser.add_argument("--pool", type=int, default=RRF_K_FINAL)
    parser.add_argument("--model", default=RERANK_MODEL)
    args = parser.parse_args()
    for number, hit in enumerate(search(args.query, args.strategy, args.k_final, args.pool, reranker=make_reranker(args.model)), 1):
        print(f"{number}. score {hit['rerank_score']:+.3f} (was {hit['first_rank']})  {hit['url']}  [{hit.get('heading_path', '')}]")
        print("   " + " ".join(hit["text"].split())[:200])
