"""The URL job path of the ingestion pipeline (crawler_architecture.md 11.94): a bookmark becomes one message in an SQS queue.

The crawler worker fetches the page itself, so no page content is sent and S3 is not involved. The message body is JSON:

    {"job_id": "<32 hex, made here>", "tenant_id": "t_...", "sent_ms": <epoch ms, made here>, "url", "title", "folder", "date_added", "date_last_used"}

The deletion of everything a tenant has (`Jobs.delete_tenant`, POST /account/delete, 11.167) is a message with `"delete_tenant": true` and no url: the
URL worker does it (it has the cache, the index and the chat table), and index jobs sent before it are dropped.

A removal (`Jobs.remove`, POST /bookmarks/remove) is the same kind of message with `remove_url` in place of `url` and no other bookmark field: a worker
that does not know removals cannot take it for a page to index (11.143, 11.144). The removal of an uploaded file (`upload://<32 hex>`) goes to the FILE-jobs queue and
is done by the file worker (user, 2026-12-26, 11.200); the removal of a bookmarked page goes to this queue and is done by the URL worker. When the tenant's file rows are
kept (indexer.files), the removed files' rows show "removing" until the worker deletes them.

The tenant comes from the caller's token (indexer.ingest_service), never from the bookmarks: a bookmark that carries any field besides the
five below, a `tenant_id` included, is refused. A request is checked as a whole before anything is sent. The queue delivers at least
once, so a failure part-way through leaves the earlier messages queued and a resend queues them again: the worker must treat a job
for a URL it already has as a repeat, not as news.

Run nothing here directly; `indexer.ingest_service` calls `make_jobs()` and serves it at POST /bookmarks.
"""

import json
import re
import sys
import time
import uuid
from collections.abc import Callable
from urllib.parse import urlsplit

from indexer.config import FILES_QUEUE_URL, JOBS_MAX_PER_REQUEST, JOBS_QUEUE_URL, JOBS_REGION
from indexer.tenants import TENANT_ID

FIELD_LIMITS = {"url": 2048, "title": 500, "folder": 1000, "date_added": 40, "date_last_used": 40}
SQS_BATCH = 10  # messages one send_message_batch call accepts
UNSAFE = re.compile(r"[\s\x00-\x1f\x7f]")
UPLOAD_ADDRESS = re.compile(r"upload://[0-9a-f]{32}")  # how an uploaded PDF is named in the index (indexer.ingest)


class JobsRefused(ValueError):
    """The bookmarks are not acceptable; the message is meant for the person who sent them and never repeats their content."""


def clean(bookmark: object, number: int) -> dict:
    where = f"bookmark {number}"
    if not isinstance(bookmark, dict) or "url" not in bookmark:
        raise JobsRefused(f"{where}: send an object with a url")
    if set(bookmark) - set(FIELD_LIMITS):
        raise JobsRefused(f"{where}: only {', '.join(FIELD_LIMITS)} are accepted")
    job = {}
    for field, limit in FIELD_LIMITS.items():
        value = bookmark.get(field, "" if field in ("title", "folder") else None)
        if value is not None and (not isinstance(value, str) or len(value) > limit):
            raise JobsRefused(f"{where}: {field} must be text of at most {limit} characters")
        job[field] = value
    url = job["url"]
    if not url or UNSAFE.search(url):
        raise JobsRefused(f"{where}: the url is empty or has spaces or control characters")
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError:
        raise JobsRefused(f"{where}: the url is not valid") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise JobsRefused(f"{where}: the url must start with http:// or https://")
    if parts.username or parts.password:
        raise JobsRefused(f"{where}: the url must not contain a user name or password")
    return job


class Jobs:
    def __init__(self, client, queue_url: str, max_per_request: int = JOBS_MAX_PER_REQUEST, files_queue_url: str = "", files=None, status=None) -> None:
        self.client, self.queue_url, self.max_per_request = client, queue_url, max_per_request
        self.status = status  # an indexer.page_status.PageStatus: where a removal in the web app is remembered (11.202), or none
        self.files_queue_url, self.files = files_queue_url, files  # the file-jobs queue (removals of uploaded files) and an indexer.files.FileStore, or none

    def __call__(self, tenant_id: str, bookmarks: object) -> list[str]:
        """Queue one job per distinct url and return the job ids."""
        if not TENANT_ID.fullmatch(tenant_id):
            raise ValueError("not a tenant id")
        if not isinstance(bookmarks, list) or not 1 <= len(bookmarks) <= self.max_per_request:
            raise JobsRefused(f'send {{"bookmarks": [...]}} with 1 to {self.max_per_request} bookmarks')
        distinct = {job["url"]: job for job in (clean(b, n) for n, b in enumerate(bookmarks, 1))}  # a url sent twice is one job
        ids = [uuid.uuid4().hex for _ in distinct]
        sent = int(time.time() * 1000)
        bodies = [json.dumps({"job_id": job_id, "tenant_id": tenant_id, "sent_ms": sent, **job}) for job_id, job in zip(ids, distinct.values())]
        self._send(bodies)
        return ids

    def remove(self, tenant_id: str, urls: object, keep_removed: bool = False) -> list[str]:
        """Queue one removal per distinct address (a bookmarked http or https address, or `upload://<32 hex>` for an uploaded PDF); returns the job ids. A removal of
        an uploaded file goes to the file-jobs queue (the file worker removes it), the others to this queue (the URL worker). With `keep_removed` (the web app, 11.202) the
        bookmarked pages are first remembered as removed in the page status table (so the extension does not send them again), and the job says so."""
        if not TENANT_ID.fullmatch(tenant_id):
            raise ValueError("not a tenant id")
        if not isinstance(urls, list) or not 1 <= len(urls) <= self.max_per_request:
            raise JobsRefused(f'send {{"urls": [...]}} with 1 to {self.max_per_request} addresses')
        checked = []
        for number, url in enumerate(urls, 1):
            if not isinstance(url, str):
                raise JobsRefused(f"address {number}: send text")
            checked.append(url if UPLOAD_ADDRESS.fullmatch(url) else clean({"url": url}, number)["url"])
        distinct = list(dict.fromkeys(checked))
        ids = [uuid.uuid4().hex for _ in distinct]
        sent = int(time.time() * 1000)
        uploads = [n for n, url in enumerate(distinct) if UPLOAD_ADDRESS.fullmatch(url)]
        pages = [url for n, url in enumerate(distinct) if n not in uploads]
        bodies = [json.dumps({"job_id": job_id, "tenant_id": tenant_id, "sent_ms": sent, "remove_url": url,
                              **({"keep_removed": True} if keep_removed and not UPLOAD_ADDRESS.fullmatch(url) else {})}) for job_id, url in zip(ids, distinct)]
        if uploads and not self.files_queue_url:
            raise RuntimeError("INDEXER_FILES_QUEUE_URL is not set: the removal of an uploaded file has nowhere to go")  # not the caller's fault: a 500, logged
        if keep_removed and pages:
            if self.status is None:
                raise RuntimeError("INDEXER_STATUS_TABLE is not set: a removal in the web app cannot be remembered")  # a 500, logged; nothing was queued
            self.status.removed(tenant_id, pages)  # first, and strictly: a removal that is not remembered would come back
        try:
            self._send([bodies[n] for n in range(len(bodies)) if n not in uploads])
        except BaseException:
            if keep_removed and pages:  # nothing was queued: take the memory back, so that the list does not say "being removed" for ever
                for url in pages:
                    try:
                        self.status.clear(tenant_id, url)
                    except Exception:
                        pass
            raise
        self._send([bodies[n] for n in uploads], self.files_queue_url)
        if uploads and self.files is not None:
            try:
                self.files.removing(tenant_id, [distinct[n][len("upload://"):] for n in uploads])
            except Exception as error:  # the list then shows the old state until the worker has deleted the row; the removal itself is queued
                print(f"file rows not marked as removing for {tenant_id}: {type(error).__name__}", file=sys.stderr, flush=True)
        return ids

    def delete_tenant(self, tenant_id: str, login_deleted: bool = False) -> str:
        """Queue the job that deletes everything the tenant has (pages, chats, cache, staged files); returns its id. `login_deleted` (11.176) tells the worker
        that the tenant's login is being deleted too, so every later index job of the tenant is dropped."""
        if not TENANT_ID.fullmatch(tenant_id):
            raise ValueError("not a tenant id")
        job_id = uuid.uuid4().hex
        job = {"job_id": job_id, "tenant_id": tenant_id, "sent_ms": int(time.time() * 1000), "delete_tenant": True}
        if login_deleted:
            job["login_deleted"] = True
        self._send([json.dumps(job)])
        return job_id

    def _send(self, bodies: list[str], queue_url: str = "") -> None:
        for start in range(0, len(bodies), SQS_BATCH):
            entries = [{"Id": str(n), "MessageBody": body} for n, body in enumerate(bodies[start:start + SQS_BATCH])]
            if self.client.send_message_batch(QueueUrl=queue_url or self.queue_url, Entries=entries).get("Failed"):
                raise RuntimeError("the queue did not accept every message")


def make_jobs(files=None, status=None) -> "Jobs | None":
    """The job sender for the queue named in INDEXER_JOBS_QUEUE_URL (and, for the removal of uploaded files, INDEXER_FILES_QUEUE_URL); None without the first (the
    service then has no /bookmarks). `files` is the FileStore, if any."""
    if not JOBS_QUEUE_URL:
        return None
    import boto3
    from botocore.config import Config

    client = boto3.client("sqs", region_name=JOBS_REGION,
                          config=Config(connect_timeout=5, read_timeout=20, retries={"max_attempts": 3, "mode": "standard"}))
    return Jobs(client, JOBS_QUEUE_URL, files_queue_url=FILES_QUEUE_URL, files=files, status=status)
