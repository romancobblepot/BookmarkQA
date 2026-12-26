"""Pinecone: the hosted copy of the chunk index, holding both sides of the hybrid search.

One record per chunk, in the namespace of the tenant who owns it (indexer.tenants); every read and write names a namespace. Two fields are declared in the index schema, because they are searched: `embedding` (the dense vector, cosine) and
`search_text` (Pinecone's BM25). The rest is stored with the record: `text` (the chunk as it is, for the reranker and the generator), `url`,
`title`, `category`, `heading_path`, `chunk_index`. `search_text` holds the words exactly as the local BM25 tokenizer splits them (lowercase
letters and digits, ligatures expanded), so Pinecone's tokenizer cannot split them differently; a BM25 query must be passed through
`search_text` too. The vectors are copied from the local index: nothing is embedded again. REST calls through httpx (API version
PINECONE_API_VERSION); the key is PINECONE_API_KEY from the environment or `.env`, never printed.

Run: PYTHONPATH=src uv run python -m indexer.pinecone_store migrate --tenant t_... [--dry-run]   (create the index if missing, upload, verify)
     PYTHONPATH=src uv run python -m indexer.pinecone_store verify --tenant t_...
"""

import argparse
import copy
import json
import math
import random
import re
import sys
import time
import urllib.parse

import httpx

from indexer import bm25, tenants
from indexer.address import clean_url  # noqa: F401  (defined there, without httpx, for the ingestion API; many modules import it from here)
from indexer.config import PINECONE_API_VERSION, PINECONE_CLOUD, PINECONE_INDEX, PINECONE_REGION, STRATEGIES
from indexer.embed import ProviderRefused
from indexer.rerank import read_key

CONTROL = "https://api.pinecone.io"
STORED_FIELDS = ["text", "search_text", "url", "title", "category", "heading_path", "chunk_index"]
MAX_REQUEST_BYTES, MAX_REQUEST_DOCS = 1_800_000, 1000  # Pinecone's limits are 2 MB and 1,000 documents per upsert
MAX_TOKEN_BYTES = 1024


def schema(dimension: int) -> dict:
    return {"fields": {"search_text": {"type": "string", "full_text_search": {}},
                       "embedding": {"type": "dense_vector", "dimension": dimension, "metric": "cosine"}}}


MONTHLY_LIMIT = re.compile(r"current month|monthly", re.I)  # a 429 that is a plan's monthly allowance, which waiting a few seconds does not fix


class PineconeRefused(ProviderRefused):
    """Pinecone refused the request itself: HTTP 401 (key), 402 (payment) or 403 (a plan quota, or a protection), or a 429 that says
    the plan's monthly limit is reached. Trying again changes nothing until someone fixes it. The message holds the status only."""


class PineconeUnavailable(RuntimeError):
    """Pinecone kept answering 429 or a 5xx, or could not be reached, until the retries or the retry budget ran out."""


def search_text(text: str) -> str:
    return " ".join(word for word in bm25.tokenize(text) if len(word) <= MAX_TOKEN_BYTES)


def document(chunk_id: str, text: str, vector, meta: dict) -> dict:
    """One record. Vector numbers are written with 9 significant digits: exact for the stored 32-bit floats and half the request size."""
    record = {"_id": chunk_id, "embedding": [float(f"{float(x):.9g}") for x in vector], "text": text, "url": clean_url(meta["url"]),
              "title": meta["title"], "category": meta["category"], "heading_path": meta["heading_path"],
              "chunk_index": int(meta["chunk_index"])}
    words = search_text(text)
    if meta.get("pending"):  # written hidden: searches leave it out until the page's other new chunks are written too (see `search`)
        record["pending"] = True
    if "version" in meta:  # when the page was fetched (epoch milliseconds): of two versions of a page, the higher one is the newer
        record["version"] = int(meta["version"])
    if words:  # a chunk with no letters or digits has nothing for BM25; its vector is still stored
        record["search_text"] = words
    return record


def batches(documents: list[dict], max_bytes: int = MAX_REQUEST_BYTES, max_docs: int = MAX_REQUEST_DOCS):
    part, size = [], 0
    for doc in documents:
        length = len(json.dumps(doc).encode()) + 1
        if part and (size + length > max_bytes or len(part) >= max_docs):
            yield part
            part, size = [], 0
        part.append(doc)
        size += length
    if part:
        yield part


class PineconeStore:
    def __init__(self, name: str = PINECONE_INDEX, namespace: str | None = None, client: httpx.Client | None = None, retries: int = 6,
                 retry_budget_s: float | None = None):
        self.name, self.namespace, self.retries, self.retry_budget_s = name, namespace, retries, retry_budget_s
        self.client = client or httpx.Client(timeout=120)
        self._cache: dict[str, str] = {}  # the index host, looked up once and shared by the `for_namespace` copies

    def for_namespace(self, namespace: str) -> "PineconeStore":
        """The same index and connection, reading and writing only `namespace`."""
        scoped = copy.copy(self)
        scoped.namespace = namespace
        return scoped

    def _need_namespace(self) -> str:
        if not self.namespace:
            raise ValueError("no namespace: records are read and written only inside a tenant's namespace")
        return self.namespace

    def _request(self, method: str, url: str, body: dict | None = None, allow: tuple[int, ...] = ()) -> httpx.Response:
        headers = {"Api-Key": read_key("PINECONE_API_KEY"), "X-Pinecone-Api-Version": PINECONE_API_VERSION}
        spent = 0.0  # seconds of waiting so far (with a retry budget, the request gives up when the next wait would pass it)
        for attempt in range(self.retries):
            try:
                response = self.client.request(method, url, json=body, headers=headers)
            except httpx.TransportError as error:
                wait = min(2 ** attempt, 30)
                if attempt == self.retries - 1 or (self.retry_budget_s is not None and spent + wait > self.retry_budget_s):
                    raise PineconeUnavailable(f"pinecone {method} failed: {type(error).__name__}") from error
                spent += wait
                time.sleep(wait)
                continue
            if response.status_code < 300 or response.status_code in allow:
                return response
            if response.status_code in (401, 402, 403) or (response.status_code == 429 and MONTHLY_LIMIT.search(response.text)):
                raise PineconeRefused(f"pinecone refused the request (HTTP {response.status_code})")
            if response.status_code not in (429, 500, 502, 503, 504) or attempt == self.retries - 1:
                break
            wait = min(2 ** attempt, 30)
            if self.retry_budget_s is not None and spent + wait > self.retry_budget_s:
                break
            spent += wait
            time.sleep(wait)
        path = urllib.parse.urlsplit(url).path
        if response.status_code in (429, 500, 502, 503, 504):
            raise PineconeUnavailable(f"pinecone {method} {path} failed: HTTP {response.status_code}")
        raise RuntimeError(f"pinecone {method} {path} failed: HTTP {response.status_code} {response.text[:300]}")

    def describe(self) -> dict | None:
        response = self._request("GET", f"{CONTROL}/indexes/{self.name}", allow=(404,))
        return None if response.status_code == 404 else response.json()

    def ensure(self, dimension: int, wait: float = 3.0, timeout: float = 300.0) -> dict:
        """The index, created if it does not exist, once it is ready. An existing index with another vector size is an error: nothing
        is deleted or changed."""
        info = self.describe()
        if info is None:
            self._request("POST", f"{CONTROL}/indexes", {"name": self.name, "schema": schema(dimension), "deployment": {
                "deployment_type": "managed", "cloud": PINECONE_CLOUD, "region": PINECONE_REGION}})
            print(f"created index {self.name} ({PINECONE_CLOUD} {PINECONE_REGION}, {dimension} dimensions, cosine + BM25)")
        deadline = time.monotonic() + timeout
        while info is None or not info.get("status", {}).get("ready"):
            if time.monotonic() > deadline:
                raise RuntimeError(f"index {self.name} is not ready after {timeout:.0f} s")
            time.sleep(wait)
            info = self.describe()
        found = info.get("schema", {}).get("fields", {}).get("embedding", {}).get("dimension")
        if found is not None and found != dimension:
            raise RuntimeError(f"index {self.name} has {found} dimensions, the local vectors have {dimension}")
        self._cache["host"] = info["host"]
        return info

    @property
    def host(self) -> str:
        if "host" not in self._cache:
            info = self.describe()
            if info is None:
                raise SystemExit(f"Pinecone index {self.name} does not exist: run `python -m indexer.pinecone_store migrate` first.")
            self._cache["host"] = info["host"]
        return f"https://{self._cache['host']}"

    def _documents(self, action: str, body: dict) -> dict:
        namespace = self._need_namespace()
        return self._request("POST", f"{self.host}/namespaces/{namespace}/documents/{action}", body).json()

    def upsert(self, documents: list[dict]) -> int:
        return self._documents("upsert", {"documents": documents}).get("upserted_count", 0)

    def fetch(self, ids: list[str], fields: list[str]) -> dict[str, dict]:
        return self._documents("fetch", {"ids": ids, "include_fields": fields}).get("documents", {})

    def search(self, score_by: dict, top_k: int, fields: list[str], filter: dict | None = None, include_pending: bool = False) -> list[dict]:
        """Records are ranked and returned without the `pending` ones (the new chunks of a page that is being indexed again, hidden until
        all of them are written); the indexing job passes `include_pending` to see them too."""
        body = {"score_by": [score_by], "top_k": top_k, "include_fields": fields}
        if not include_pending:
            visible = {"pending": {"$exists": False}}
            filter = {"$and": [filter, visible]} if filter else visible
        if filter:
            body["filter"] = filter  # a metadata filter, e.g. {"url": {"$eq": "https://..."}}; any stored field can be filtered
        return self._documents("search", body).get("matches", [])

    def stamp(self, ids: list[str], version: int, unhide: frozenset[str] | set[str] = frozenset()) -> None:
        """Give existing records a new `version` and, for the ids in `unhide`, remove their `pending` field, so searches see them now. No
        vectors are sent (the documents API's update: only the fields given change; it is accepted now and applied soon after; at most
        1,000 records a request)."""
        for start in range(0, len(ids), 1000):
            documents = [{"_id": i, "version": int(version), **({"_remove_fields": ["pending"]} if i in unhide else {})}
                         for i in ids[start:start + 1000]]
            self._documents("update", {"documents": documents})

    def delete(self, ids: list[str]) -> None:
        """Delete records by id (the API takes at most 1,000 at a time; the call is accepted now and applied soon after)."""
        for start in range(0, len(ids), 1000):
            self._documents("delete", {"ids": ids[start:start + 1000]})

    def delete_namespace(self) -> bool:
        """Delete the whole namespace, every record in it (a tenant's account deletion, 11.167). True if it existed, False if not, so a repeat is safe.
        Checked on the real index (API 2026-10): 200 and the record count is 0 at once; a second delete is a 404."""
        namespace = self._need_namespace()
        return self._request("DELETE", f"{self.host}/namespaces/{namespace}", allow=(404,)).status_code != 404

    def count(self) -> int:
        namespace = self._need_namespace()
        stats = self._request("POST", f"{self.host}/describe_index_stats", {}).json()
        return int(stats.get("namespaces", {}).get(namespace, {}).get("vectorCount", 0))


def load_records(strategy: str) -> list[dict]:
    """Every chunk of the local index as a Pinecone record. Removing tracking parameters must not make two chunks look like one:
    the hybrid search knows a chunk by (url, chunk_index)."""
    from indexer import store  # here only: the worker has no chromadb

    found = store.client().get_collection(store.collection_name(strategy)).get(include=["documents", "metadatas", "embeddings"])
    records = [document(*row) for row in zip(found["ids"], found["documents"], found["embeddings"], found["metadatas"])]
    records.sort(key=lambda r: r["_id"])
    if len({(r["url"], r["chunk_index"]) for r in records}) != len(records):
        raise SystemExit("two chunks have the same url and chunk_index after cleaning the urls; nothing was sent")
    return records


def cosine(a, b) -> float:
    return sum(x * y for x, y in zip(a, b)) / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


def verify(index: PineconeStore, records: list[dict], wait: float = 10.0, timeout: float = 420.0, sample: int = 40) -> bool:
    """The count, every record's stored fields, the vectors of a sample, and one dense and one BM25 search."""
    by_id = {r["_id"]: r for r in records}
    deadline, count = time.monotonic() + timeout, index.count()
    while count < len(records) and time.monotonic() < deadline:  # writes are indexed after the answer, and counts lag
        time.sleep(wait)
        count = index.count()
    ids, wrong, missing = list(by_id), [], []
    for start in range(0, len(ids), 200):
        part = ids[start:start + 200]
        got = index.fetch(part, STORED_FIELDS)
        for chunk_id in part:
            if chunk_id not in got:
                missing.append(chunk_id)
            elif any(got[chunk_id].get(field) != by_id[chunk_id].get(field) for field in STORED_FIELDS):
                wrong.append(chunk_id)
    picked = random.Random(0).sample(ids, min(sample, len(ids)))
    vectors = index.fetch(picked, ["embedding"])
    low = [i for i in picked if not vectors.get(i, {}).get("embedding") or cosine(vectors[i]["embedding"], by_id[i]["embedding"]) < 0.9999]
    probe = max((by_id[i] for i in picked), key=lambda r: len(r.get("search_text", "").split()))
    dense = index.search({"type": "dense_vector", "fields": ["embedding"], "values": probe["embedding"]}, 5, ["url"])
    words = " ".join(probe.get("search_text", "").split()[:20])
    keyword = index.search({"type": "text", "fields": ["search_text"], "query": words}, 5, ["url"])
    dense_ok = bool(dense) and dense[0]["_id"] == probe["_id"]
    keyword_ok = probe["_id"] in [m["_id"] for m in keyword]
    print(f"records in Pinecone: {count} (local {len(records)}) | missing {len(missing)} | with different fields {len(wrong)} | "
          f"sampled vectors that differ {len(low)}/{len(picked)}\nsmoke search: dense finds the chunk first: {dense_ok}; "
          f"BM25 finds it in the top 5: {keyword_ok}")
    return count == len(records) and not (missing or wrong or low) and dense_ok and keyword_ok


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["migrate", "verify"])
    parser.add_argument("--tenant", required=True, help="the tenant id whose namespace gets the local index")
    parser.add_argument("--strategy", default="B", choices=STRATEGIES)
    parser.add_argument("--dry-run", action="store_true", help="count what would be sent, call nothing")
    args = parser.parse_args()
    if not tenants.exists(args.tenant):
        raise SystemExit(f"unknown tenant {args.tenant}: create one with `python -m indexer.tenants create`")
    records = load_records(args.strategy)
    parts = list(batches(records))
    size = sum(len(json.dumps(r).encode()) for r in records)
    print(f"{len(records)} chunks of {len({r['url'] for r in records})} pages | {size / 1e6:.0f} MB in {len(parts)} requests | "
          f"without BM25 words: {sum('search_text' not in r for r in records)}")
    if args.dry_run:
        return
    index = PineconeStore(namespace=args.tenant)
    if args.command == "migrate":
        index.ensure(len(records[0]["embedding"]))
        sent = 0
        for number, part in enumerate(parts, 1):
            sent += index.upsert(part)
            if number % 25 == 0 or number == len(parts):
                print(f"  uploaded {sent}/{len(records)}", flush=True)
        from indexer.cache import make_cache  # here: cache imports the pipeline's settings and prompts

        cache = make_cache()
        if cache and not cache.pages_changed(args.tenant):
            print("Redis did not answer: cached answers from before this upload stay until they expire", file=sys.stderr)
    sys.exit(0 if verify(index, records) else 1)


if __name__ == "__main__":
    main()
