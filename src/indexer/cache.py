"""Exact response cache in Redis (AWS ElastiCache for Redis OSS): a tenant's question asked again is answered without the pipeline.

Key: rag:{tenant id}:{page version}:{pipeline version}:{SHA-256 of the question}. The question is compared ignoring case, extra
spaces and sentence punctuation (`normalise`), nothing else: a different wording is a miss. The page version is a counter per tenant, raised when their pages change
(`pages_changed`: a flush of all of the tenant's answers, for a pipeline fix). Each page also has its own counter (`page_changed`, raised when that
page's chunks change or go); an entry records the counters of the pages its answer used and is served only while they are unchanged (`get_fresh`, 11.142). The pipeline version changes with the models, the prompt or the
retrieval settings. Every entry expires after CACHE_TTL_SECONDS. The value is {"answer", "sources"} and, when the pipeline gives them, "confidence" and "chunk_ids" (ids only, never text: a chat that
gets a hit still knows which chunks the answer used, 11.141).

The address is REDIS_URL (environment or `.env`; `rediss://` for TLS), never printed. Without it there is no cache. Redis being slow or
down never fails a request: the error is reported, and the cache is left alone for CACHE_COOLOFF_SECONDS. A serverless or cluster-mode
ElastiCache endpoint (its host name says so) gets the cluster client.
"""

import hashlib
import json
import re
import sys
import time
import unicodedata
import urllib.parse
from collections.abc import Callable

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from indexer import tenants
from indexer.config import (REMOVAL_MARK_SECONDS, CACHE_COOLOFF_SECONDS, CACHE_TIMEOUT_SECONDS, CACHE_TTL_SECONDS, CACHE_VERSION, CONFIDENCE_TIERS, CONTEXT_FORMAT, CONTEXT_ORDER, MIN_RERANK_SCORE,
                            EMBEDDING_MODEL, GENERATE_MODEL, GENERATE_PROVIDER, GENERATE_REASONING, PINECONE_INDEX, RERANK_MODEL,
                            RERANK_TIE_GAP, RRF_C, RRF_K_BM25, RRF_K_FINAL, RRF_K_VECTOR, RRF_WEIGHT_BM25, RRF_WEIGHT_VECTOR)
from indexer.generate import LABELLED_PROMPT, LOW_CONFIDENCE_PROMPT, SYSTEM_PROMPT
from indexer.pinecone_store import clean_url
from indexer.rerank import read_key


def page_id(url: str) -> str:
    """A short id of a page for the page counters: 16 hex characters of SHA-1 over the cleaned address (no address is kept in Redis)."""
    return hashlib.sha1(clean_url(url).encode()).hexdigest()[:16]


def redis_url() -> str | None:
    try:
        return read_key("REDIS_URL")
    except SystemExit:  # not set
        return None


def connect(url: str):
    """A client for the server at `url`: a cluster client for ElastiCache serverless and cluster-mode endpoints."""
    host = urllib.parse.urlsplit(url).hostname or ""
    kind = redis.RedisCluster if ".serverless." in host or host.startswith("clustercfg.") else redis.Redis
    return kind.from_url(url, decode_responses=True, socket_timeout=CACHE_TIMEOUT_SECONDS,
                         socket_connect_timeout=CACHE_TIMEOUT_SECONDS, retry=Retry(NoBackoff(), 0))  # a miss is better than a wait


SENTENCE_PUNCTUATION = (
    (re.compile(r"(?<=[^\W\d_])['’](?=[^\W\d_])"), ""),  # an apostrophe inside a word: don't, Luu's
    (re.compile(r"(?<=\w)[,;.](?=\s)"), ""),  # a comma, semicolon or full stop right after a word
    (re.compile(r"(?<=[\w)\]\"'])[?.]+$"), ""),  # the question mark or full stop that ends the question
)


def normalise(question: str) -> str:
    """The question without what does not change its answer: case, extra spaces and sentence punctuation. Punctuation that can be part
    of code is kept: `!`, a mark that stands alone or starts a word (`??`, `.env`) and a `?` inside the question (`empty?`)."""
    text = " ".join(unicodedata.normalize("NFKC", question).casefold().split())
    for pattern, replacement in SENTENCE_PUNCTUATION:
        text = pattern.sub(replacement, text)
    return text


def pipeline_version() -> str:
    """A short hash of what shapes an answer besides the question and the pages."""
    parts = [CACHE_VERSION, EMBEDDING_MODEL, RERANK_MODEL, GENERATE_MODEL, GENERATE_PROVIDER, GENERATE_REASONING, SYSTEM_PROMPT,
             LABELLED_PROMPT, CONTEXT_FORMAT, CONTEXT_ORDER, RERANK_TIE_GAP, PINECONE_INDEX, RRF_C, RRF_K_VECTOR, RRF_K_BM25,
             RRF_K_FINAL, RRF_WEIGHT_VECTOR, RRF_WEIGHT_BM25, MIN_RERANK_SCORE, CONFIDENCE_TIERS, LOW_CONFIDENCE_PROMPT]
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:12]


class ResponseCache:
    def __init__(self, client: Callable[[], object], ttl: int = CACHE_TTL_SECONDS, cooloff: float = CACHE_COOLOFF_SECONDS,
                 version: str | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        """`client()` makes the Redis client; it is called on first use, so an unreachable server does not stop the start."""
        self._make, self._client, self.ttl, self.cooloff, self.clock = client, None, ttl, cooloff, clock
        self.version = version or pipeline_version()
        self._down_until = 0.0

    def _run(self, action: Callable):
        """`action(client)`, or None when Redis fails or failed less than `cooloff` seconds ago."""
        if self.clock() < self._down_until:
            return None
        try:
            if self._client is None:
                self._client = self._make()
            return action(self._client)
        except Exception as error:  # the cache must never break a query, whatever the client raises
            print(f"response cache unavailable: {type(error).__name__}", file=sys.stderr, flush=True)
            self._down_until = self.clock() + self.cooloff
            return None

    def ping(self) -> bool:
        return bool(self._run(lambda client: client.ping()))

    def key(self, tenant_id: str, question: str) -> str | None:
        """The key of this tenant's question with their pages as they are now; None when Redis cannot be read. Take it before
        answering: an answer made while the pages changed is then stored under the old version and not found again."""
        if not tenants.TENANT_ID.fullmatch(tenant_id or ""):
            raise ValueError("a valid tenant id is required")
        pages = self.pages(tenant_id)
        if pages is None:
            return None
        return f"rag:{tenant_id}:{pages}:{self.version}:{hashlib.sha256(normalise(question).encode()).hexdigest()}"

    def pages(self, tenant_id: str) -> str | None:
        """The tenant's page counter now ("0" if it was never raised); None when Redis cannot be read. A chat stores it on each turn and searches
        again when it has changed since (11.141)."""
        if not tenants.TENANT_ID.fullmatch(tenant_id or ""):
            raise ValueError("a valid tenant id is required")
        return self._run(lambda client: client.get(f"rag:pages:{tenant_id}") or "0")

    @staticmethod
    def _page_key(tenant_id: str, page: str) -> str:
        return f"rag:{{{tenant_id}}}:page:{page}"  # the tenant id in braces keeps one tenant's page counters in one cluster slot: they are read in one call

    def page_changed(self, tenant_id: str, url: str) -> bool:
        """Raise this page's counter: only the answers that used the page stop being served. False when Redis could not be told."""
        if not tenants.TENANT_ID.fullmatch(tenant_id or ""):
            raise ValueError("a valid tenant id is required")
        return self._run(lambda client: client.incr(self._page_key(tenant_id, page_id(url)))) is not None

    def page_removed(self, tenant_id: str, url: str, at_ms: int) -> bool:
        """Leave a note that this page was removed at `at_ms` (the time the removal was sent): an index job sent before then is dropped (11.144).
        The note lives REMOVAL_MARK_SECONDS. False when Redis could not be told."""
        if not tenants.TENANT_ID.fullmatch(tenant_id or ""):
            raise ValueError("a valid tenant id is required")
        key = f"rag:{{{tenant_id}}}:gone:{page_id(url)}"
        return self._run(lambda client: client.set(key, str(int(at_ms)), ex=REMOVAL_MARK_SECONDS) or True) is not None

    def removed_at(self, tenant_id: str, url: str) -> int | None:
        """When the page's latest removal was sent (epoch ms), None if there is no note or Redis cannot be read: an index job then goes ahead."""
        if not tenants.TENANT_ID.fullmatch(tenant_id or ""):
            raise ValueError("a valid tenant id is required")
        value = self._run(lambda client: client.get(f"rag:{{{tenant_id}}}:gone:{page_id(url)}"))
        return int(value) if value and str(value).isdigit() else None

    def tenant_deleted(self, tenant_id: str, at_ms: int) -> bool:
        """Leave a note that this tenant's data was deleted at `at_ms` (the time the request was sent): an index job sent before then is dropped (11.167).
        Not under a key `forget_tenant` sweeps. The note lives REMOVAL_MARK_SECONDS. False when Redis could not be told."""
        if not tenants.TENANT_ID.fullmatch(tenant_id or ""):
            raise ValueError("a valid tenant id is required")
        return self._run(lambda client: client.set(f"rag:gone-tenant:{tenant_id}", str(int(at_ms)), ex=REMOVAL_MARK_SECONDS) or True) is not None

    def tenant_deleted_at(self, tenant_id: str) -> int | None:
        """When the tenant's latest deletion was sent (epoch ms); None if there is no note or Redis cannot be read: an index job then goes ahead."""
        if not tenants.TENANT_ID.fullmatch(tenant_id or ""):
            raise ValueError("a valid tenant id is required")
        value = self._run(lambda client: client.get(f"rag:gone-tenant:{tenant_id}"))
        return int(value) if value and str(value).isdigit() else None

    def login_deleted(self, tenant_id: str) -> bool:
        """Leave a note that this tenant's login (Cognito user) was deleted (11.176): every index job of the tenant is then dropped, whatever time it was sent,
        because a token issued before the deletion still passes the signature check until it expires. Lives REMOVAL_MARK_SECONDS, far longer than a token.
        Not under a key `forget_tenant` sweeps. False when Redis could not be told."""
        if not tenants.TENANT_ID.fullmatch(tenant_id or ""):
            raise ValueError("a valid tenant id is required")
        return self._run(lambda client: client.set(f"rag:gone-login:{tenant_id}", "1", ex=REMOVAL_MARK_SECONDS) or True) is not None

    def login_is_deleted(self, tenant_id: str) -> bool:
        """True when the tenant's login was deleted; False if there is no note or Redis cannot be read (an index job then goes ahead)."""
        if not tenants.TENANT_ID.fullmatch(tenant_id or ""):
            raise ValueError("a valid tenant id is required")
        return bool(self._run(lambda client: client.get(f"rag:gone-login:{tenant_id}")))

    def forget_tenant(self, tenant_id: str) -> int:
        """Everything this tenant has in the cache: first raise the tenant's page version (answers cached before are never found again), then delete
        every key of the tenant (cached answers, page counters, removal notes) on every node; returns how many were deleted. The page version and
        the deletion note stay. Raises RuntimeError when Redis cannot be reached, so the job is tried again (11.167)."""
        if not tenants.TENANT_ID.fullmatch(tenant_id or ""):
            raise ValueError("a valid tenant id is required")

        def sweep(client) -> int:
            client.incr(f"rag:pages:{tenant_id}")
            removed = 0
            for pattern in (f"rag:{tenant_id}:*", f"rag:{{{tenant_id}}}:*"):  # answers (any slot); page counters and notes (one slot)
                for key in client.scan_iter(match=pattern, count=500):
                    removed += int(client.delete(key) or 0)
            return removed

        removed = self._run(sweep)
        if removed is None:
            raise RuntimeError("could not clear the tenant's cache")
        return removed

    def versions_by_id(self, tenant_id: str, pages: list[str]) -> dict[str, str] | None:
        """{page id: counter as text, "0" if never raised}; None when Redis cannot be read."""
        if not tenants.TENANT_ID.fullmatch(tenant_id or ""):
            raise ValueError("a valid tenant id is required")
        if not pages:
            return {}
        values = self._run(lambda client: client.mget([self._page_key(tenant_id, page) for page in pages]))
        return None if values is None else {page: str(value or "0") for page, value in zip(pages, values)}

    def page_versions(self, tenant_id: str, urls: list[str]) -> dict[str, str] | None:
        """The counters of these pages (by address), as `versions_by_id`."""
        return self.versions_by_id(tenant_id, sorted({page_id(url) for url in urls}))

    def get_fresh(self, tenant_id: str, key: str) -> dict | None:
        """The entry, only if every page it used still has the counter it was made with. An entry that recorded no pages cannot be checked: a miss."""
        entry = self.get(key)
        pages = entry.get("pages") if entry else None
        if not isinstance(pages, dict) or not pages:
            return None
        current = self.versions_by_id(tenant_id, list(pages))
        if current is None or any(current.get(page) != str(version) for page, version in pages.items()):
            return None
        return entry

    def get(self, key: str) -> dict | None:
        stored = self._run(lambda client: client.get(key))
        return json.loads(stored) if stored else None

    def set(self, key: str, result: dict) -> None:
        stored = {field: result[field] for field in ("answer", "sources", "confidence") if field in result}  # nothing else: not the context
        pages = result.get("pages")
        if isinstance(pages, dict) and pages:  # the counters of the pages the answer used, read before it was written (11.142)
            stored["pages"] = {str(page): str(version) for page, version in pages.items()}
        ids = result.get("chunk_ids")
        if ids and all(isinstance(i, str) and i for i in ids):  # ids of the chunks the answer used; left out if any hit had none (the local evals)
            stored["chunk_ids"] = list(ids)
        value = json.dumps(stored)
        self._run(lambda client: client.set(key, value, ex=self.ttl))

    def pages_changed(self, tenant_id: str) -> bool:
        """Raise the tenant's page version: answers cached before are not used again. False when Redis could not be told."""
        return self._run(lambda client: client.incr(f"rag:pages:{tenant_id}")) is not None


def make_cache() -> ResponseCache | None:
    url = redis_url()
    return ResponseCache(lambda: connect(url)) if url else None
