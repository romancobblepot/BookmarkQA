"""Ingestion of a file job (crawler_architecture.md 11.94): a PDF a user uploaded (indexer.staging) becomes chunks in their namespace.

S3 tells the queue that `staging/{tenant_id}/{file id}.pdf` exists (`parse_s3_event`); `run_file_job` then

  1. reads the file from S3 (already gone = already done: a repeated message is not an error),
  2. turns the PDF into Markdown (indexer.pdf), then into chunks, chunking B, with the local model's tokenizer deciding the sizes,
  3. looks the chunk ids up in the tenant's namespace; only the chunks that are missing are embedded and written, so a repeated job
     writes nothing (a chunk id is a hash of strategy, url, position and text),
  4. raises that page's own counter in the cache when an existing page's chunks were deleted or written again (new chunks of a new page change nothing, 11.142),
  5. deletes the staged file (also after a PDF that can never be indexed; the reason is in the result, not in the log of its text).

The page has no URL, so its address is `upload://{file id}`; its title is the PDF's own, else its first heading, else the first line of its text that reads like words (11.267), else "Uploaded PDF";
its category is `pdfs`. A permanent failure (not a PDF, no text, unreadable) is returned as a result, not raised: retrying cannot
help. Anything else (S3, Pinecone, the embedding API) is raised, so the queue delivers the job again. The tenant comes from the S3 key,
which only the service writes.

Local use, without S3, into a tenant of this machine:  PYTHONPATH=src uv run python -m indexer.ingest FILE.pdf --tenant t_...
"""

import argparse
import io
import json
import re
import sys
import time
import uuid
from collections import Counter
from typing import NamedTuple
from pathlib import Path
from urllib.parse import unquote_plus

import pypdf
from botocore.exceptions import ClientError

from indexer.build import chunk_page
from indexer.config import (PDF_MAX_PAGES, REVEAL_POLL_SECONDS, REVEAL_TRIES, STAGING_PREFIX, SWEEP_TOP_K, TOO_LARGE, UPLOAD_MAX_BYTES,
                            VERIFY_REPAIRS)
from indexer.outline import key as outline_key
from indexer.pages import Page
from indexer.pdf import pdf_markdown, pdf_page_count
from indexer.pinecone_store import batches, clean_url, document
from indexer.tenants import TENANT_ID

UPLOAD_CATEGORY = "pdfs"  # no number in front (user, 2026-12-18); the 7,198 chunks from the review set keep their old names
DEFAULT_TITLE = "Uploaded PDF"
FILE_KEY = re.compile(rf"{re.escape(STAGING_PREFIX)}/(t_[0-9a-f]{{16}})/([0-9a-f]{{32}})\.pdf")
FETCH_BATCH = 200


class BadMessage(ValueError):
    """The queue message is not an S3 event for a staged file: retrying cannot help (it belongs in the dead-letter queue)."""


class FileJobFailed(Exception):
    """The file can never be indexed. The message says why and never repeats the file's contents."""


REMOVE_ADDRESS = re.compile(r"upload://([0-9a-f]{32})")


def parse_removal(body: str) -> dict | None:
    """The removal of an uploaded file that the ingestion API queued (indexer.jobs.Jobs.remove): {"job_id", "tenant_id", "sent_ms", "remove_url": "upload://<32 hex>"}.
    None for a message that is not one (an S3 event for a new file); BadMessage for one that says it is a removal and is not a valid one (11.200)."""
    try:
        job = json.loads(body)
    except ValueError:
        return None  # parse_s3_event says what is wrong with it
    if not isinstance(job, dict) or "remove_url" not in job:
        return None
    sent = job.get("sent_ms")
    if (set(job) - {"job_id", "tenant_id", "sent_ms", "remove_url"} or not TENANT_ID.fullmatch(str(job.get("tenant_id") or ""))
            or not isinstance(job["remove_url"], str) or not REMOVE_ADDRESS.fullmatch(job["remove_url"])
            or not (sent is None or (isinstance(sent, int) and not isinstance(sent, bool)))):
        raise BadMessage("the message is not a removal of an uploaded file")
    return job


def parse_s3_event(body: str, bucket: str) -> list[tuple[str, str]]:
    """[(tenant_id, file_id)] for the files an S3 notification says were created. The set-up test message gives []."""
    try:
        event = json.loads(body)
    except ValueError:
        raise BadMessage("the message is not JSON") from None
    if isinstance(event, dict) and event.get("Event") == "s3:TestEvent":
        return []
    records = event.get("Records") if isinstance(event, dict) else None
    if not isinstance(records, list) or not records:
        raise BadMessage("the message is not an S3 event")
    found: dict[tuple[str, str], None] = {}
    for record in records:
        try:
            if not str(record["eventName"]).startswith("ObjectCreated:"):
                continue
            where, key = record["s3"]["bucket"]["name"], unquote_plus(record["s3"]["object"]["key"])
        except (KeyError, TypeError):
            raise BadMessage("a record is not an S3 object event") from None
        match = FILE_KEY.fullmatch(key)
        if where != bucket or not match:
            raise BadMessage("a record names a file this service did not stage")
        found[(match.group(1), match.group(2))] = None
    return list(found)


def pdf_title(data: bytes, markdown: str) -> str:
    try:
        title = (pypdf.PdfReader(io.BytesIO(data)).metadata or {}).title
    except Exception:  # a PDF whose metadata cannot be read still has a body
        title = None
    title = "".join(ch for ch in " ".join((title or "").split()) if ch.isprintable())[:200]
    if title:
        return title
    for line in markdown.splitlines():
        if line.startswith("#") and line.lstrip("#").strip():
            return line.lstrip("#").strip()[:200]
    return first_line_title(markdown) or DEFAULT_TITLE


def first_line_title(markdown: str) -> str:
    """A PDF with no title of its own and no heading is named by the first line of its text that reads like words (11.267): at least 4 letters, at least half of
    the line letters (so a page number, a date, a table row, a web address or a code fence is passed over), at most 100 characters. "" when there is none in the
    first 30 lines. The line is a guess: it can be a running header."""
    for line in markdown.splitlines()[:30]:
        text = " ".join(re.sub(r"^[\s>*+-]+|[*_`]+", "", line).split())
        letters = sum(ch.isalpha() for ch in text)
        if letters >= 4 and letters * 2 >= len(text) and not text.startswith(("http", "|")) and text.isprintable():
            return text[:100].rstrip()
    return ""


def now_ms() -> int:
    return time.time_ns() // 1_000_000


class Indexed(NamedTuple):
    """What `index_chunks` did: chunks written, old chunks deleted, lost chunks written again, kept chunks given the new version, and
    whether a newer version of the page was found (then this job's own chunks were deleted again and the newer ones were left alone)."""
    written: int = 0
    deleted: int = 0
    repaired: int = 0
    bumped: int = 0
    superseded: bool = False


def _present(store, ids: list[str]) -> dict[str, tuple[int, bool]]:
    """{id: (its version (0 if it has none), whether it is still hidden)} for the ids that are stored."""
    found: dict[str, tuple[int, bool]] = {}
    for start in range(0, len(ids), FETCH_BATCH):
        for chunk_id, fields in store.fetch(ids[start:start + FETCH_BATCH], ["version", "pending"]).items():
            fields = fields if isinstance(fields, dict) else {}
            found[chunk_id] = (int(fields.get("version") or 0), bool(fields.get("pending")))
    return found


def _write(store, embedder, chunks: list, version: int, pending: bool = False) -> list:
    """Embed `chunks` and write them with `version` (hidden from searches if `pending`); returns their vectors."""
    vectors = embedder.encode([chunk.text for chunk in chunks])
    records = [document(chunk.chunk_id, chunk.text, vector, {"url": chunk.url, "title": chunk.title, "category": chunk.category,
                                                             "heading_path": chunk.heading_path, "chunk_index": chunk.chunk_index,
                                                             "version": version, "pending": pending})
               for chunk, vector in zip(chunks, vectors)]
    for part in batches(records):
        store.upsert(part)
    return vectors


def _query_vector(embedder, chunks: list) -> list:
    """Any vector will do for a search that is filtered on the url. The first vector this embedder computes is kept and reused, so a
    page that is already indexed costs no embedding; a worker that has computed none yet embeds one chunk, once."""
    if getattr(embedder, "query_vector", None) is None:
        embedder.query_vector = embedder.encode([chunks[0].text])[0]
    return embedder.query_vector


def index_chunks(tenant_id: str, chunks: list, *, index, embedder, cache=None, replace_url: bool = False, settle_s: float = 0.0,
                 repairs: int = VERIFY_REPAIRS, version: int | None = None) -> Indexed:
    """Write the chunks that the tenant's namespace does not have yet, each stamped with `version` (when the page was fetched, epoch
    milliseconds; now if not given).

    Chunk ids are a hash of the chunk's text and place (chunk.chunk_id), so a chunk that is already there is the same chunk and is not
    embedded again. A page that can change (`replace_url`, a URL job) is replaced like this; the page's other chunks are found by the
    `url` stored on every chunk, not by id, and the `version` decides who wins. The steps run even when every chunk was already there
    (a job that stopped part way must finish when it is tried again):
    1. **search** all records of the url, hidden ones too (one search, top_k 10,000);
    2. **a newer version exists** (a chunk of the url has a higher version: a job that fetched the page later has written): this job is
       out of date. It writes nothing, deletes the chunks that carry its own version, and reports `superseded`;
    3. **write:** the missing chunks. If the url already has other chunks (an older version is being served) the new ones are written
       **hidden** (`pending`): the old version stays complete in every search until all the new chunks exist;
    4. **reveal:** one update makes the hidden chunks visible and gives the older chunks that this version keeps its version (no
       vectors, no embedding). The job waits until the update has landed, so there is never a moment with neither version visible;
    5. **sweep:** the url's older chunks that are not this job's are deleted by id (Pinecone applies the delete a moment later);
    6. **verify and repair:** after `settle_s` seconds (only if something was deleted) the job's chunk ids are fetched again. A chunk
       that is gone, because a delete by another job landed late, is embedded and written again, visible, at most `repairs` times;
       if chunks are still missing the job fails, and the queue delivers it again.
    A page with no chunks yet is written visible at once. A job that fails in the middle leaves hidden chunks; when it is tried again it
    finds them, reveals them and goes on. A chunk of a page's old version that nothing deleted can stay beside the new one after a race;
    the next job for the url sweeps it."""
    version = now_ms() if version is None else version
    store = index.for_namespace(tenant_id)
    ids = [chunk.chunk_id for chunk in chunks]
    mine = set(ids)
    present = _present(store, ids)
    missing = [chunk for chunk in chunks if chunk.chunk_id not in present]
    if not replace_url:
        if not missing:
            return Indexed()
        _write(store, embedder, missing, version)
        return Indexed(len(missing))
    score_by = {"type": "dense_vector", "fields": ["embedding"], "values": [float(x) for x in _query_vector(embedder, chunks)]}
    url_filter = {"url": {"$eq": clean_url(chunks[0].url)}}

    def bump() -> None:  # this page changed: answers that used it stop being served, others stay (11.142). A cache that cannot be told fails the job, which the queue runs again
        if cache is not None and not cache.page_changed(tenant_id, chunks[0].url):
            raise RuntimeError("could not raise the page's counter in the cache")

    def stored() -> dict[str, tuple[int, bool]]:  # every record of the page, hidden ones too
        found = store.search(score_by, SWEEP_TOP_K, ["url", "version", "pending"], filter=url_filter, include_pending=True)
        return {match["_id"]: (int(match.get("version") or 0), bool(match.get("pending"))) for match in found if match.get("_id")}

    seen = stored()
    if any(stamp > version for stamp, _ in seen.values()):
        own = [chunk_id for chunk_id, (stamp, _) in seen.items() if stamp == version]
        if own:
            store.delete(own)
            bump()
        return Indexed(0, len(own), 0, 0, True)
    serving_old = any(chunk_id not in mine for chunk_id in seen)
    if missing:
        _write(store, embedder, missing, version, pending=serving_old)
    hidden = {chunk_id for chunk_id in ids if present.get(chunk_id, (0, False))[1] or (serving_old and chunk_id not in present)}
    kept = [chunk_id for chunk_id in ids if chunk_id in present and present[chunk_id][0] < version] if serving_old else []
    updates = [chunk_id for chunk_id in ids if chunk_id in hidden or chunk_id in kept]
    if updates:
        store.stamp(updates, version, unhide=hidden)
        for _ in range(REVEAL_TRIES):
            if not any(still for _, still in _present(store, sorted(hidden)).values()):
                break
            time.sleep(REVEAL_POLL_SECONDS)
        else:
            raise RuntimeError(f"{len(hidden)} new chunks are still hidden after {REVEAL_TRIES} checks; the old chunks were not deleted")
    after = stored() if missing or updates else seen  # nothing was written or changed: the first search still holds
    old = [chunk_id for chunk_id, (stamp, _) in after.items() if chunk_id not in mine and stamp <= version]
    deleted = repaired = 0
    if old:
        bump()  # before the delete too: if the cache cannot be told nothing has changed yet and the job is run again; the bump after the checks covers answers made in between
        store.delete(old)
        deleted = len(old)
        if settle_s:
            time.sleep(settle_s)
    for attempt in range(repairs + 1):
        gone = [chunk for chunk in chunks if chunk.chunk_id not in _present(store, ids)]
        if not gone:
            break
        if attempt == repairs:
            raise RuntimeError(f"{len(gone)} of {len(ids)} chunks are still missing after {repairs} repairs")
        _write(store, embedder, gone, version)
        repaired += len(gone)
    if deleted or repaired:
        bump()
    return Indexed(len(missing), deleted, repaired, len(kept))


def ingest_pdf(tenant_id: str, file_id: str, data: bytes, *, index, embedder, chunker, cache=None) -> dict:
    """Index one PDF into the tenant's namespace. `index` is a PineconeStore (it is scoped to the tenant here), `embedder` embeds
    chunks, `chunker` has `count_tokens` and `max_tokens` (the local model). Returns {"status": "indexed" | "already indexed", ...}."""
    if not data.startswith(b"%PDF-"):
        raise FileJobFailed("not a PDF")
    try:
        pages = pdf_page_count(data)
    except Exception:
        raise FileJobFailed("the PDF could not be read") from None
    if pages > PDF_MAX_PAGES:
        raise FileJobFailed(TOO_LARGE)
    try:
        markdown = pdf_markdown(data, Counter(), PDF_MAX_PAGES)
    except Exception:
        raise FileJobFailed("the PDF could not be read") from None
    if not markdown.strip():
        raise FileJobFailed("the PDF has no text (a scan?)")
    page = Page(url=f"upload://{file_id}", title=pdf_title(data, markdown), category=UPLOAD_CATEGORY, body=markdown,
                path=Path(f"{file_id}.pdf"))
    chunks = chunk_page("B", page, chunker, Counter())
    if not chunks:
        raise FileJobFailed("the PDF gave no chunks")
    written = index_chunks(tenant_id, chunks, index=index, embedder=embedder, cache=cache).written
    return {"status": "indexed" if written else "already indexed", "chunks": len(chunks), "written": written, "title": page.title}


def remove_page(tenant_id: str, url: str, *, index, embedder, cache=None, sent_ms: int | None = None, settle_s: float = 0.0,
                repairs: int = VERIFY_REPAIRS) -> dict:
    """Remove a page: every chunk of `url` in the tenant's namespace, hidden ones included (11.143, 11.144). Safe to run again.

    1. **leave the note** in the cache that the page was removed at `sent_ms` (when the removal was sent), so that an index job sent before then
       is dropped (one that was waiting in the queue, was retried, or is running now); a cache that cannot be told fails the job here, before
       anything has changed, and the queue runs it again;
    2. **list** the page's chunk ids (one search filtered on the url, any vector will do);
    3. **raise the page's counter**: cached answers that used it are not served again (a cache that cannot be told fails the job);
    4. **delete** the ids, wait `settle_s` (Pinecone applies a delete a moment later), look again and delete what is left (a chunk an index job
       wrote late), at most `repairs` times, then fail the job rather than leave the page there;
    5. **raise the counter again**, for answers made in between."""
    if not TENANT_ID.fullmatch(tenant_id or ""):
        raise ValueError("a valid tenant id is required")
    store, page_url = index.for_namespace(tenant_id), clean_url(url)
    if cache is not None and not cache.page_removed(tenant_id, page_url, sent_ms if sent_ms is not None else now_ms()):
        raise RuntimeError("could not leave the removal note in the cache")
    if getattr(embedder, "query_vector", None) is None:
        embedder.query_vector = embedder.encode(["a page is being removed"])[0]
    score_by = {"type": "dense_vector", "fields": ["embedding"], "values": [float(x) for x in embedder.query_vector]}

    def stored() -> list[str]:
        found = store.search(score_by, SWEEP_TOP_K, ["url"], filter={"url": {"$eq": page_url}}, include_pending=True)
        return [match["_id"] for match in found if match.get("_id")]

    def bump() -> None:
        if cache is not None and not cache.page_changed(tenant_id, page_url):
            raise RuntimeError("could not raise the page's counter in the cache")

    ids = stored()
    bump()  # also for a page with no chunks left: a retry after a job that stopped before its last bump covers it
    deleted = 0
    for attempt in range(repairs + 1):
        if not ids:
            break
        if attempt == repairs:
            raise RuntimeError(f"{len(ids)} chunks of the page are still there after {repairs} repairs")
        store.delete(ids)
        deleted += len(ids)
        if settle_s:
            time.sleep(settle_s)
        ids = stored()
    if deleted:
        bump()
    return {"status": "removed" if deleted else "already removed", "deleted": deleted}


def delete_staged_files(s3, bucket: str, tenant_id: str) -> int:
    """Delete every staged file of the tenant (`staging/{tenant}/`); returns how many."""
    prefix, total, token = f"{STAGING_PREFIX}/{tenant_id}/", 0, None
    while True:
        page = s3.list_objects_v2(Bucket=bucket, Prefix=prefix, **({"ContinuationToken": token} if token else {}))
        keys = [{"Key": item["Key"]} for item in page.get("Contents", [])]
        if keys:
            s3.delete_objects(Bucket=bucket, Delete={"Objects": keys, "Quiet": True})
            total += len(keys)
        token = page.get("NextContinuationToken")
        if not token:
            return total


def delete_tenant_data(tenant_id: str, *, index, cache=None, chats=None, s3=None, bucket: str = "", sent_ms: int | None = None, settle_s: float = 0.0,
                       repairs: int = VERIFY_REPAIRS, login_deleted: bool = False) -> dict:
    """Delete everything a tenant has (11.167). Safe to run again; the order is what makes a half-done run harmless.

    1. **leave the note** that the tenant was deleted at `sent_ms` (when the request was sent): index jobs sent before then are dropped, whether they
       wait in the queue, are retried or run now; a cache that cannot be told fails the job here, before anything has changed;
    2. **clear the cache**: raise the tenant's page version (cached answers are never served again), delete the tenant's cache keys;
    3. **delete the staged files** in S3 (a file still waiting for the file worker is gone, and a message for it finds nothing), and the tenant's outline
       file (`outline/{tenant}.json`, the folder and bookmark names for the web app, 11.194);
    4. **delete the namespace** in Pinecone, wait `settle_s`, count what is left, and delete again (a chunk an index job wrote late), at most
       `repairs` times, then fail the job rather than report success;
    5. **delete the chat sessions** (sessions, turns, locks), then clear the cache once more for answers made in between.
    The login (Cognito) is deleted by the ingestion API, not here (11.176); `login_deleted` says it was (or is being) deleted: a second note then makes
    every later index job of the tenant be dropped, because a token issued before still works for up to an hour."""
    if not TENANT_ID.fullmatch(tenant_id or ""):
        raise ValueError("a valid tenant id is required")
    if cache is not None and not cache.tenant_deleted(tenant_id, sent_ms if sent_ms is not None else now_ms()):
        raise RuntimeError("could not leave the deletion note in the cache")
    if login_deleted and cache is not None and not cache.login_deleted(tenant_id):
        raise RuntimeError("could not leave the login-deleted note in the cache")
    keys = cache.forget_tenant(tenant_id) if cache is not None else 0
    files = delete_staged_files(s3, bucket, tenant_id) if s3 is not None and bucket else 0
    if s3 is not None and bucket:  # the outline file (folder and bookmark names, indexer.outline); deleting a file that is not there is not an error
        s3.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": outline_key(tenant_id)}], "Quiet": True})
    store, existed = index.for_namespace(tenant_id), False
    for attempt in range(repairs + 1):
        existed = store.delete_namespace() or existed
        if settle_s:
            time.sleep(settle_s)
        left = store.count()
        if not left:
            break
        if attempt == repairs:
            raise RuntimeError(f"{left} chunks of the tenant are still there after {repairs} repairs")
    items = chats.delete_tenant(tenant_id) if chats is not None else 0
    keys += cache.forget_tenant(tenant_id) if cache is not None else 0
    return {"status": "deleted", "namespace": existed, "files": files, "chat_items": items, "cache_keys": keys}


def run_file_job(tenant_id: str, file_id: str, *, s3, bucket: str, index, embedder, chunker, cache=None) -> dict:
    """The whole job for one staged file: read, index, delete the file. Raises on anything that a second try might fix."""
    key = f"{STAGING_PREFIX}/{tenant_id}/{file_id}.pdf"
    if cache is not None and cache.removed_at(tenant_id, f"upload://{file_id}") is not None:  # removed before it was indexed (an upload id is used once)
        s3.delete_object(Bucket=bucket, Key=key)
        return {"status": "removed", "reason": "the upload was removed before it was indexed"}
    try:
        found = s3.get_object(Bucket=bucket, Key=key)
        body = found["Body"]
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return {"status": "already done"}  # a repeated message: the file was indexed and deleted the first time
        raise
    stored, deleted = found.get("LastModified"), cache.tenant_deleted_at(tenant_id) if cache is not None else None
    if cache is not None and cache.login_is_deleted(tenant_id):  # the login is gone (11.176): nothing of this tenant is indexed any more
        s3.delete_object(Bucket=bucket, Key=key)
        return {"status": "removed", "reason": "the account's login was deleted"}
    if deleted is not None and stored is not None and stored.timestamp() * 1000 < deleted:  # uploaded before the tenant's data was deleted (11.167)
        s3.delete_object(Bucket=bucket, Key=key)
        return {"status": "removed", "reason": "the upload came before the account's data was deleted"}
    data = body.read(UPLOAD_MAX_BYTES + 1)
    try:
        if len(data) > UPLOAD_MAX_BYTES:
            raise FileJobFailed("the file is larger than the upload limit")
        result = ingest_pdf(tenant_id, file_id, data, index=index, embedder=embedder, chunker=chunker, cache=cache)
    except FileJobFailed as failure:
        result = {"status": "failed", "reason": str(failure)}
    s3.delete_object(Bucket=bucket, Key=key)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("file", type=Path)
    parser.add_argument("--tenant", required=True, help="the tenant id whose namespace gets the PDF")
    args = parser.parse_args()
    from indexer import tenants
    from indexer.cache import make_cache
    from indexer.config import LOCAL_EMBEDDING_MODEL
    from indexer.embed import TokenCounter, make_embedder
    from indexer.pinecone_store import PineconeStore

    if not tenants.exists(args.tenant):
        raise SystemExit(f"unknown tenant {args.tenant}: create one with `python -m indexer.tenants create`")
    data = args.file.read_bytes()
    if len(data) > UPLOAD_MAX_BYTES:
        raise SystemExit("the file is larger than the upload limit")
    try:
        result = ingest_pdf(args.tenant, uuid.uuid4().hex, data, index=PineconeStore(), embedder=make_embedder(),
                            chunker=TokenCounter(LOCAL_EMBEDDING_MODEL), cache=make_cache())
    except FileJobFailed as failure:
        raise SystemExit(f"cannot be indexed: {failure}") from None
    print(json.dumps(result), file=sys.stdout)


if __name__ == "__main__":
    main()
