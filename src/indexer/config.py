"""The settings in one place."""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MARKDOWN_DIR = ROOT / "data" / "format_review_md"
# Two indexes. `build` writes the chunks, embedded with the local model, to SOURCE_INDEX_DIR; `python -m indexer.reembed` copies them
# into INDEX_DIR with the search embedding model (EMBEDDING_MODEL below). Searches and evals read INDEX_DIR. To search the local-model
# index instead: INDEXER_EMBEDDING_MODEL=all-mpnet-base-v2 INDEXER_INDEX_NAME=index. INDEXER_INDEX_NAME names a folder under data/.
SOURCE_INDEX_DIR = ROOT / "data" / "index"  # the chunks as `build` writes them (embedded with the local model); BM25 and `reembed` read them
INDEX_DIR = ROOT / "data" / os.environ.get("INDEXER_INDEX_NAME", "index_cohere-embed-v5.0-pro")  # the index searches use

# The search embedding model; another one is tried by setting INDEXER_EMBEDDING_MODEL, with no code change (it overrides everything below).
# "all-mpnet-base-v2" style names run on this machine; "cohere:<model>" calls the hosted API: only the chunk and query texts are sent
# (key COHERE_API_KEY). "openrouter:<model>" (for example "openrouter:cohere/embed-5-pro") goes through the OpenRouter gateway
# (key OPENROUTER_API_KEY); OPENROUTER_PROVIDER is sent with every OpenRouter request: "deny" lets only providers that do not collect user
# data serve it (the request errors if none does).
OPENROUTER_PROVIDER = {"data_collection": "deny"}
# The hosted vector store (user, 2026-12-16; key PINECONE_API_KEY): one serverless index with a dense vector field and a BM25 text field per
# chunk (indexer.pinecone_store). Uploaded, with the user's approval: chunk text, vector, url (tracking parameters removed), title, category,
# heading path and chunk index; nothing else. The free plan allows only AWS us-east-1.
# Each tenant's records are in a namespace named by its tenant id (indexer.tenants); there is no shared or default namespace in the code.
PINECONE_INDEX = os.environ.get("INDEXER_PINECONE_INDEX", "webpage-chunks")
PINECONE_CLOUD, PINECONE_REGION = "aws", "us-east-1"
PINECONE_API_VERSION = "2026-10"
TRACKING_PARAMS = ("ck_subscriber_id", "utm_")  # url query parameters not uploaded: a name, or every "utm_..." name
TENANTS_FILE = ROOT / "data" / "tenants.json"  # tenant ids and token hashes (indexer.tenants): local use only
# Login (11.110, indexer.auth): the Amazon Cognito user pool and app client. Placeholders until the pool exists; with neither set the
# servers use TENANTS_FILE.
COGNITO_POOL_ID = os.environ.get("INDEXER_COGNITO_POOL_ID", "")  # like "us-east-1_AbCdEfGhI"; the region is its first part
COGNITO_CLIENT_ID = os.environ.get("INDEXER_COGNITO_CLIENT_ID", "")
# The chat side (11.134, 11.135; user, 2026-12-23): sessions and their turns in one DynamoDB table. Without the table name there is no chat store.
CHAT_TABLE = os.environ.get("INDEXER_CHAT_TABLE", "")
CHAT_REGION = "us-east-1"
CHAT_MAX_ACTIVE_SESSIONS = 10  # per tenant; archived sessions do not count (user)
CHAT_TURN_DAYS = 30  # a turn is kept this long after it was written ...
CHAT_KEEP_NEWEST_TURNS = 20  # ... unless it is one of the newest of its session: those stay until the session is deleted. N is not decided yet (user): 20 is a placeholder
CHAT_SESSION_IDLE_DAYS = 180  # a session nobody has written to for this long is deleted whole, its newest turns too (user, 2026-12-23)
CHAT_LEASE_SECONDS = 120  # a task answering a chat holds it this long at most (11.152); the model call times out at 180 s but an answer takes about 10 s
CHAT_MESSAGE_ID_SECONDS = 24 * 3600  # how long a message id is remembered for a resend to be recognised (user, 2026-12-23, 11.149)
CHAT_CONTEXT_TURNS = 6  # how many recent turns the next answer is given
CHAT_HISTORY_CHARS = 12000  # and the oldest of them are dropped until the earlier questions and answers fit in this many characters (about 3,000 tokens), 11.139
CHAT_CARRY_CHUNKS = 5  # at most this many chunks of the last answer are held for the next turn (11.139)
# Response cache (user, 2026-12-16; indexer.cache): a tenant's repeated question is answered from Redis (AWS ElastiCache for Redis
# OSS, address in REDIS_URL; without it there is no cache).
CACHE_TTL_SECONDS = 24 * 3600
CACHE_TIMEOUT_SECONDS = 0.5  # a slower Redis counts as down
CACHE_COOLOFF_SECONDS = 30.0  # after a failure the cache is left alone this long
CACHE_VERSION = "6"  # (6: pages are numbered with their title in the chunk headers and the answer carries [n] links, 11.266; 2: an abstaining answer lists no sources; 3: the cached value holds `confidence`; 4: abstentions are not cached, 2026-12-23; 5: sources carry `title`, the value holds `chunk_ids`, 11.141) raise it when a code change alters answers in a way the settings in `cache.pipeline_version` do not show
# Ingestion, step A (user, 2026-12-18; indexer.staging): a PDF with no public URL waits in a private S3 bucket for a worker. Without
# INDEXER_STAGING_BUCKET the service has no /upload. 25 MB is the user's limit (the largest crawled PDF is 6.8 MB).
STAGING_BUCKET = os.environ.get("INDEXER_STAGING_BUCKET", "")
STAGING_PREFIX = "staging"
STAGING_REGION = "us-east-1"
OUTLINE_PREFIX = "outline"  # `outline/{tenant_id}.json` in the same bucket: the folders and bookmark names the web app shows (indexer.outline, 11.194)
UPLOAD_MAX_BYTES = 25 * 1024 * 1024
PDF_MAX_PAGES = 300  # a PDF with more pages is refused (user, 2026-12-18)
PDF_MAX_BYTES = 100 * 1024 * 1024  # the largest PDF fetched from a URL (user, 2026-12-18); other responses stay under the crawler's 30 MB
HTML_MAX_BYTES = 10 * 1024 * 1024  # the largest response other than a PDF that the worker fetches (user, 2026-12-18; the crawler's own limit stays 30 MB)
MARKDOWN_MAX_CHARS = 2 * 1024 * 1024  # the largest Markdown a page that is not a PDF may convert to; checked before chunking (user, 2026-12-18)
VERIFY_SETTLE_SECONDS = 3.0  # after deleting a page's old chunks, wait this long before checking that the new ones are still there (a delete by another job may land late)
SWEEP_TOP_K = 10_000  # the most matches one search returns (Pinecone's documented maximum top_k); a page's old and new chunks together must fit
REVEAL_POLL_SECONDS = 0.5  # while a page's new chunks are hidden: how often the job checks that they have become visible
REVEAL_TRIES = 20  # ... and how many times (10 s) before it fails and the queue retries; the old chunks are not deleted until then
VERIFY_REPAIRS = 2  # how many times a page's missing chunks are written again before the job fails and the queue retries it
PAGE_MAX_CHUNKS = 500  # a page that is not a PDF and gives more chunks than this is refused (user, 2026-12-18)
EMBED_RETRY_SECONDS = 90  # the most one embedding call may spend waiting and retrying a 429 or 5xx before giving up (user, 2026-12-18; worker only)
PINECONE_RETRY_SECONDS = 90  # the same for one Pinecone request (worker only)
PROBE_NAMESPACE = "worker_probe"  # where a paused worker writes, reads and deletes one made-up record to see whether Pinecone accepts it
JOB_DEADLINE_SECONDS = 240  # one job (fetch, convert, embed, write) gets 4 minutes, a minute under the queue's 5 minute visibility timeout (user, 2026-12-18)
PROVIDER_PROBE_SECONDS = 60.0  # how often a worker whose embedding provider refused it (402, 401, 403) tries again with a made-up sentence
FETCH_SECONDS = 120  # the most a URL job spends fetching one address, a PDF or any other page (user, 2026-12-18); the batch crawler keeps 15 and 60
TOO_LARGE = "the page is too large to index"  # the reason the user sees for every one of these limits
# Ingestion, URL jobs (user, 2026-12-18; indexer.jobs): one SQS message per bookmark. Without INDEXER_JOBS_QUEUE_URL the service has
# no /bookmarks. 100 bookmarks per request is my choice, not measured.
JOBS_QUEUE_URL = os.environ.get("INDEXER_JOBS_QUEUE_URL", "")
JOBS_REGION = "us-east-1"
JOBS_MAX_PER_REQUEST = 100
DELETE_CONFIRMATION = "delete my account and all my data"  # the only body POST /account/delete accepts (11.166, 11.167; the login too, 11.176)
REMOVAL_MARK_SECONDS = 5 * 24 * 3600  # how long the Redis note "this page was removed at ..." lives: longer than the URL queue keeps a message (4 days by default), 11.144
# Ingestion worker (user, 2026-12-18; indexer.worker, 11.95): a second queue for the files S3 reports, read by the file worker. The
# queue's own settings (visibility timeout 5 minutes, dead-letter queue after 5 receives) are set in AWS, not here.
FILES_QUEUE_URL = os.environ.get("INDEXER_FILES_QUEUE_URL", "")
# "My files" (11.200): one row per uploaded file in the DynamoDB table `bookmark-files` (indexer.files); without INDEXER_FILES_TABLE none is kept and there is no GET /files.
FILES_TABLE = os.environ.get("INDEXER_FILES_TABLE", "")
FILES_REGION = "us-east-1"
FILES_MAX_PER_TENANT = 200  # files a tenant may have at once (user, 2026-12-26: "yes to all", F4)
FILE_MAX_RECEIVES = 5  # the file-jobs queue's own setting (dead-letter queue after 5 receives); the url-worker's queue is separate (JOB_MAX_RECEIVES)
JOB_MAX_RECEIVES = 3  # the url queue's own setting (`maxReceiveCount`, dead-letter queue after 3 receives; user, 2026-12-26: 3 instead of 5, 11.201), repeated here: the try that is the last one is shown as "gave up" (11.197)
# Why a bookmark is not in the knowledge (11.197, indexer.page_status): one DynamoDB row per page that failed or waits for a retry. Without the table name nothing is kept.
STATUS_TABLE = os.environ.get("INDEXER_STATUS_TABLE", "")
STATUS_REGION = "us-east-1"
# Per-account budgets (11.211, indexer.limits): fixed windows that start at the account's first charge (an hour and a day), kept in the DynamoDB table
# `bookmark-limits`. Without INDEXER_LIMITS_TABLE nothing is limited. My defaults, not measured; the user can change every number (the WAF limits bursts, 11.210 H3).
LIMITS_TABLE = os.environ.get("INDEXER_LIMITS_TABLE", "")
LIMITS_REGION = "us-east-1"
LIMITS = {"tokens": {"hour": 100_000, "day": 600_000},  # chat and /query share this pool: router + generator tokens, input and output (a turn is about 3,500)
          "jobs": {"hour": 1_000, "day": 5_000},  # one unit per address sent to /bookmarks or /bookmarks/remove
          "uploads": {"hour": 100, "day": None}}  # one unit per file: 100 is one full selection (the web app's limit); the 200 stored files cap stays; None = no day limit
LIMIT_TURN_RESERVE = 6_000  # tokens held when a chat turn or query starts, replaced by the real count when it ends
LIMIT_SEARCH_EXTRA = 1_000  # added to the real count of a turn that searched: the embedding and rerank calls are not priced in tokens
WORKER_WAIT_SECONDS = 20  # how long one request to the queue waits for a message (SQS long polling; 20 is its longest)
WORKER_PAUSE_SECONDS = 5.0  # the pause after an error, before the next message
LOCAL_EMBEDDING_MODEL = "all-mpnet-base-v2"  # runs on this machine: `build` chunks with its tokenizer; judged cases saved before 2026-12-14 used it

# Which model embeds the questions: each question is assigned to one of these at random, by weight (crawler_architecture.md 11.52). Chunks are
# always embedded by the first one, so the first must be the model the index was built with (the Pro-built index data/index_cohere-embed-v5.0-pro;
# `cohere/embed-5-pro` through OpenRouter gives the same vectors as `embed-v5.0-pro` direct, 11.50). All models must share one vector space.
# Weights 70 / 30 chosen 2026-12-15 (user). For one model only, set INDEXER_EMBEDDING_MODEL to that model's name.
EMBEDDING_QUERY_MIX = [("openrouter:cohere/embed-5-pro", 0.7), ("openrouter:cohere/embed-5-fast", 0.3)]
EMBEDDING_MODEL = os.environ.get("INDEXER_EMBEDDING_MODEL") or "mix:" + ";".join(f"{spec}*{weight:g}" for spec, weight in EMBEDDING_QUERY_MIX)

# The generator writes the answer from the retrieved chunks (indexer.generate). "openrouter:<model>" calls the gateway: only the question and
# the chunk texts are sent, with OPENROUTER_PROVIDER above. Chosen 2026-12-15 (user). Override with INDEXER_GENERATE_MODEL. The model can
# think before it answers (billed as output tokens); off by default, a grounded answer from given text does not need it.
GENERATE_MODEL = os.environ.get("INDEXER_GENERATE_MODEL", "openrouter:qwen/qwen3.8-27b")
# The generator is always served by one OpenRouter provider, ModelRun (endpoint tag "modelrun/fp4", 4-bit weights), with no fallback to others
# (user, 2026-12-15): prompt caching works per provider, so the system prompt at the start of every call is cached only if every call goes to the
# same one (cached input is billed at about a quarter of the normal price). If ModelRun is down the call errors. A different generator model
# needs INDEXER_GENERATE_PROVIDER set to a provider that serves it, or to an empty string for OpenRouter's own choice (only OPENROUTER_PROVIDER).
GENERATE_PROVIDER_ORDER = os.environ.get("INDEXER_GENERATE_PROVIDER", "modelrun/fp4")
GENERATE_PROVIDER = {**OPENROUTER_PROVIDER, **({"order": [GENERATE_PROVIDER_ORDER], "allow_fallbacks": False} if GENERATE_PROVIDER_ORDER else {})}
GENERATE_REASONING = False
# The chat router (indexer.chat) decides for each follow-up message whether to search again and rewrites it as a standalone question. Same model
# and provider as the generator by default (11.92: measured median 0.31 s). Override with INDEXER_ROUTER_MODEL.
ROUTER_MODEL = os.environ.get("INDEXER_ROUTER_MODEL", GENERATE_MODEL)
ROUTER_MAX_TOKENS = 300  # the reply is one small JSON object
ROUTER_MESSAGE_CHARS = 2000  # a longer message is cut here before it goes to the router (the full message still goes to the pipeline)
# The chat title (11.271, user 2026-12-27 T1-T5): after the first answer of a chat a small model call (the router's model and provider, so the same
# OpenRouter data_collection "deny") writes a short title from the first message and the first TITLE_ANSWER_CHARS of the answer. Not counted against the
# token limits (it always follows a counted turn). The reply is cut to TITLE_WORDS words and TITLE_MAX_CHARS characters in code, whatever the model says.
TITLE_MAX_TOKENS = 40
TITLE_MESSAGE_CHARS = 500
TITLE_ANSWER_CHARS = 300
TITLE_WORDS = 6
TITLE_MAX_CHARS = 60
# The order the generator reads the chunks in: "rank" = by reranker score, best first (the default, user 2026-12-15, 11.64); "page" = the
# best-ranked page first, and within a page its chunks in page order (11.60); "ties" = rank order with near-ties in page order (11.61).
# Override with INDEXER_CONTEXT_ORDER. The three scored the same within noise (11.60 to 11.63).
CONTEXT_ORDER = os.environ.get("INDEXER_CONTEXT_ORDER", "rank")
# "ties" (user idea, 2026-12-15): keep the rank order, but chunks whose reranker scores are within RERANK_TIE_GAP of the one before are in a
# near-tie and are put in page order among themselves.
RERANK_TIE_GAP = 0.1
# How the chunks are written into the generator's prompt: "labelled" (the default, user 2026-12-15, 11.64) = each chunk behind a header line
# '[Chunk 2 of 5 | page 2 "Title", part 3]' (page number from the url, the page's title, part = chunk position on its page; no url, id, rank or score), and the
# system prompt explains the headers; "plain" = the chunk texts only. Override with INDEXER_CONTEXT_FORMAT.
CONTEXT_FORMAT = os.environ.get("INDEXER_CONTEXT_FORMAT", "labelled")

# Strategy A: the reference project's values, in characters.
CHUNK_SIZE = 1000
CHUNK_OVERLAP = 150

STRATEGIES = ("A", "B")

# BM25 keyword index (indexer.bm25): one JSON file per strategy. k1 and b are the usual Lucene defaults.
BM25_DIR = ROOT / "data" / "bm25"
BM25_K1 = 1.2
BM25_B = 0.75

# Hybrid search (indexer.hybrid): the RRF constant, how many hits each retriever contributes, and how many are returned.
RRF_C = 60
RRF_K_VECTOR = 5  # chosen 2026-12-14: 5 + 5 with plain RRF (was 20 + 20, 11.30 to 11.32): about the same judged quality (11.45 to 11.48),
RRF_K_BM25 = 5    # and the reranker reads at most 10 chunks instead of 20 (less latency and fewer tokens sent to it)
RRF_K_FINAL = 20  # a cap on the fused list; with 5 + 5 there are at most 10 chunks, so all of them go to the reranker
RRF_WEIGHT_VECTOR = 1.0  # a ranking's weight in the fusion; 1.0 and 1.0 is plain RRF
RRF_WEIGHT_BM25 = 1.0

# The reranker reads the query and one chunk together and scores how well the chunk answers it. "cohere:<model>", "voyage:<model>" and
# "openrouter:<model>" call a hosted API (the query and chunk texts are sent; keys COHERE_API_KEY, VOYAGE_API_KEY and OPENROUTER_API_KEY come
# from the environment or .env); any other value is a Hugging Face cross-encoder run on this machine (its weights are downloaded).
# Override with INDEXER_RERANK_MODEL. Default `openrouter:cohere/rerank-5-fast` chosen 2026-12-15 (user); was `cohere:rerank-v5.0-pro` (11.37, 11.38).
# The pro model is `openrouter:cohere/rerank-5-pro` (same scores as direct `cohere:rerank-v5.0-pro`, 11.50).
RERANK_MODEL = os.environ.get("INDEXER_RERANK_MODEL", "openrouter:cohere/rerank-5-fast")
# A reranked chunk that scores below this is not given to the generator (user, 2026-12-23); when none is left it is not called at all and the answer is
# the abstention. 0.02 is below every chunk that holds a golden's evidence quote in the 266 goldens (lowest 0.064; 0 of 282 evidence chunks and 0 answers
# lost at 0.02, experiment B, 11.127) and below the best score of every answerable question (lowest 0.041, 11.126); a question unrelated to every page
# scored 0.0009. Measured with the reranker below on 2026-12-23: measure again before changing RERANK_MODEL or when the corpus differs.
# 0 turns it off (the evals never use it).
MIN_RERANK_SCORE = float(os.environ.get("INDEXER_MIN_RERANK_SCORE", "0.02"))
# How well the best chunk given to the generator matches (user, 2026-12-23): the lower bound of each tier; a label only, it never turns an answer into an
# abstention. 0.3 is the user's choice; experiment A (1,064 judged answers, 11.127) could not separate 0.2 from 0.3 (below 0.2: 31 percent pass; below 0.3:
# 68 percent; 0.2 to 0.6 about 89 percent; 0.6 and up 98 percent), so it is a policy choice: more answers carry the warning, fewer shaky ones do not.
CONFIDENCE_TIERS = (("low", 0.0), ("medium", 0.3), ("high", 0.6))
