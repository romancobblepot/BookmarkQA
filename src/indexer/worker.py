"""The ingestion worker (crawler_architecture.md 11.95): one process reads one queue, one message at a time.

    PYTHONPATH=src uv run python -m indexer.worker files      # the file-jobs queue (INDEXER_FILES_QUEUE_URL): uploaded PDFs
    PYTHONPATH=src uv run python -m indexer.worker urls       # the URL-jobs queue (INDEXER_JOBS_QUEUE_URL): bookmarks

The two kinds of job have their own queue and their own worker processes, so a slow URL job never holds up a PDF. More jobs at once
come from running more processes (ECS tasks), not from threads in one.

What happens to a message:
  - the job is done, or the file can never be indexed (a result "failed"): the message is deleted;
  - the message is not a job we can read (`BadMessage`): it is left alone and logged; after its receives (5, set on the queue) it goes
    to the dead-letter queue, where it can be looked at;
  - the job passes its deadline (`JOB_DEADLINE_SECONDS`, 4 minutes: under the queue's 5 minute visibility timeout, so that two workers
    never run one message): it is stopped, left alone and logged; the queue delivers it again, up to 5 receives, then the dead-letter queue;
  - anything else goes wrong (S3, Pinecone, the embedding API, the queue): it is left alone, logged, and the worker pauses a few
    seconds; the queue delivers it again once its visibility timeout (5 minutes, set on the queue) has passed. A job is safe to run
    again: chunks that are already in the index are not written twice (indexer.ingest).
On SIGTERM or Ctrl-C the worker finishes the job it has, takes no new message and exits.

The log is one JSON line per event with the job kind, tenant id, file id, status, counts and seconds. It never carries page text,
titles or URLs.
"""

import contextlib
import json
import signal
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable

from indexer.config import (EMBED_RETRY_SECONDS, FILES_QUEUE_URL, JOB_DEADLINE_SECONDS, JOBS_QUEUE_URL, JOBS_REGION,
                            PINECONE_RETRY_SECONDS, PROBE_NAMESPACE, PROVIDER_PROBE_SECONDS, STAGING_BUCKET, STAGING_PREFIX, STAGING_REGION,
                            VERIFY_SETTLE_SECONDS, WORKER_PAUSE_SECONDS, WORKER_WAIT_SECONDS)
from indexer.files import Recorder
from indexer import telemetry
from indexer.embed import EmbeddingUnavailable, ProviderRefused
from indexer.pinecone_store import PineconeUnavailable, document

WAIT_FOR = (ProviderRefused, EmbeddingUnavailable, PineconeUnavailable)  # a key, a plan or a server that does not work: take no more jobs until a test request does
from indexer.ingest import BadMessage, parse_removal, parse_s3_event, remove_page, run_file_job

LOG_FIELDS = ("status", "reason", "chunks", "written", "deleted")  # what a result may put in the log: no title, no text


def log_line(**fields) -> None:
    print(json.dumps(fields), flush=True)


def file_handler(*, s3, bucket: str, index, embedder, chunker, cache=None, files=None, log: Callable[..., None] = log_line) -> Callable[[str], list[dict]]:
    """The function that takes the body of a file-jobs message and returns what to log for each file in it. The message is an S3 notification (a new file to index)
    or the removal of an uploaded file (user, 2026-12-26: the file worker removes uploads, 11.200). `files` (indexer.files.FileStore) is where each file's row is
    updated after its job (best effort) and deleted after its removal (not best effort: a row that cannot be deleted fails the job, so that the queue runs it again)."""
    recorder = Recorder(files, log, bucket) if files is not None else None

    def handle(body: str) -> list[dict]:
        removal = parse_removal(body)
        if removal is not None:
            started = time.monotonic()
            file_id = removal["remove_url"][len("upload://"):]
            result = remove_page(removal["tenant_id"], removal["remove_url"], index=index, embedder=embedder, cache=cache, sent_ms=removal.get("sent_ms"),
                                 settle_s=VERIFY_SETTLE_SECONDS)
            try:  # a file removed before it was indexed may still be staged: delete it now, the job that finds it would only delete it too
                s3.delete_object(Bucket=bucket, Key=f"{STAGING_PREFIX}/{removal['tenant_id']}/{file_id}.pdf")
            except Exception as error:
                log(event="staged file not deleted", error=type(error).__name__)
            if files is not None:
                files.delete(removal["tenant_id"], file_id)
            return [{"tenant": removal["tenant_id"], "job": str(removal.get("job_id", ""))[:32], "seconds": round(time.monotonic() - started, 2),
                     **{k: v for k, v in result.items() if k in LOG_FIELDS}}]
        done = []
        for tenant_id, file_id in parse_s3_event(body, bucket):
            started = time.monotonic()
            result = run_file_job(tenant_id, file_id, s3=s3, bucket=bucket, index=index, embedder=embedder, chunker=chunker, cache=cache)
            if recorder is not None:
                recorder.result(tenant_id, file_id, result)
            done.append({"tenant": tenant_id, "file": file_id, "seconds": round(time.monotonic() - started, 2),
                         **{k: v for k, v in result.items() if k in LOG_FIELDS}})
        return done

    return handle


class JobTooSlow(BaseException):
    """A job ran past its deadline. A BaseException on purpose: the crawler and the job code catch `Exception` (to record a failed
    fetch, to turn an error into a reason), and this must get past all of them."""


@contextlib.contextmanager
def time_limit(seconds: float | None):
    """Raise `JobTooSlow` in the main thread when `seconds` have passed (an operating-system timer, so a download or a call that is
    stuck is interrupted too). Python code and sockets are interrupted at once; a single call inside a C library (parsing one huge
    page) only when it returns. Main thread only; without `seconds` nothing is set."""
    if not seconds:
        yield
        return

    def expired(signum, frame):
        raise JobTooSlow(f"the job passed its {seconds:g} s limit")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def wait_for_provider(probe: Callable[[], None] | None, stop: threading.Event, log: Callable[..., None], every: float) -> None:
    """A provider the worker depends on (the embedding service or Pinecone) refused a request (a missing key, no credits, a plan limit)
    or could not be used (server errors, no answer): take no more messages, so that they stay on the queue and do not use up their
    receives, and try `probe` (made-up data, no page text) every `every` seconds until it works."""
    while not stop.wait(every):
        if probe is None:
            return
        try:
            probe()
        except ProviderRefused:
            log(event="the provider still refuses requests")
        except Exception as error:
            log(event="the provider did not answer", error=type(error).__name__)
        else:
            log(event="the provider accepts requests again")
            return


def make_probe(embedder, index) -> Callable[[], None]:
    """A test request for a paused worker: embed a made-up sentence, then write that vector as one record to a throwaway namespace,
    read it back and delete it. It checks the embedding key and credits, and Pinecone's key, plan (a write allowance used up fails here)
    and servers. No page text and no tenant's namespace are involved."""

    def probe() -> None:
        vector = embedder.encode(["A made-up sentence that checks the embedding service accepts requests."])[0]
        store = index.for_namespace(PROBE_NAMESPACE)
        store.upsert([document("probe", "made-up probe text", vector, {"url": "https://probe.invalid/", "title": "probe", "category": "probe",
                                                                        "heading_path": "", "chunk_index": 0})])
        try:
            store.fetch(["probe"], ["url"])
        finally:
            store.delete(["probe"])

    return probe


def run(sqs, queue_url: str, handle: Callable[[str], list[dict]], stop: threading.Event, *, wait: int = WORKER_WAIT_SECONDS,
        pause: float = WORKER_PAUSE_SECONDS, log: Callable[..., None] = log_line, probe: Callable[[], None] | None = None,
        probe_every: float = PROVIDER_PROBE_SECONDS, deadline: float | None = None, service: str = "worker",
        on_result: Callable[[str, list[dict], int], None] | None = None, on_retry: Callable[[str, BaseException, int], None] | None = None) -> Counter:
    """Take messages from the queue until `stop` is set. Returns how many ended each way. `on_result(body, results, receives)` is called after a job ended and
    `on_retry(body, error, receives)` after a try that will be repeated (a time limit, or any error but a refusing provider and a bad message); the URL worker
    uses them to record why a bookmark is not indexed (indexer.page_status, 11.197). Both must not raise."""
    count: Counter = Counter()
    while not stop.is_set():
        try:
            messages = sqs.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=1, WaitTimeSeconds=wait,
                                           MessageSystemAttributeNames=["ApproximateReceiveCount"]).get("Messages", [])
        except Exception as error:
            log(event="the queue did not answer", error=type(error).__name__)
            count["queue error"] += 1
            telemetry.job(service, "queue error")
            stop.wait(pause)
            continue
        for message in messages:
            receives = int(message.get("Attributes", {}).get("ApproximateReceiveCount", 1))
            began = time.monotonic()
            try:
                with time_limit(deadline):
                    results = handle(message["Body"])
            except JobTooSlow as error:  # the message stays; the queue delivers it again, up to its 5 receives, then the dead-letter queue
                log(event="job passed its time limit, left on the queue", reason=str(error), receives=receives)
                if on_retry is not None:
                    on_retry(message["Body"], error, receives)
                count["too slow"] += 1
                telemetry.job(service, "too slow")
                continue
            except BadMessage as error:
                log(event="message left for the dead-letter queue", reason=str(error), receives=receives)
                count["bad message"] += 1
                telemetry.job(service, "bad message")
                continue
            except WAIT_FOR as error:  # the message stays; nothing more is taken until a test request works
                log(event="a provider refused or did not answer: no more jobs are taken until a test request works", error=type(error).__name__,
                    reason=str(error), receives=receives)
                count["provider refused"] += 1
                telemetry.job(service, "provider paused")
                wait_for_provider(probe, stop, log, probe_every)
                continue
            except Exception as error:
                log(event="job failed, will be tried again", error=type(error).__name__, detail=str(error)[:200], receives=receives)
                if on_retry is not None:
                    on_retry(message["Body"], error, receives)
                count["retry"] += 1
                telemetry.job(service, "retry")
                stop.wait(pause)
                continue
            if on_result is not None:
                on_result(message["Body"], results, receives)
            for result in results:
                log(event="job done", receives=receives, **result)
                count[result.get("status", "done")] += 1
                if result.get("status") == "deleted":  # a tenant's data was deleted (11.167): its own metric, for an alarm
                    telemetry.job(service, "tenant deleted")
                if result.get("status") == "failed":  # a page or file that can never be indexed: the message is deleted
                    telemetry.job(service, "failed")
                else:
                    telemetry.job(service, "done", (time.monotonic() - began) * 1000)
            try:
                sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=message["ReceiptHandle"])
            except Exception as error:  # the job is done; the repeat will find the file gone
                log(event="message not deleted", error=type(error).__name__)
                count["delete error"] += 1
    return count


def main(argv: list[str] | None = None) -> None:
    mode = ((argv if argv is not None else sys.argv[1:]) or [""])[0]
    if mode not in ("files", "urls"):
        raise SystemExit("usage: python -m indexer.worker files|urls")
    if mode == "files" and not (FILES_QUEUE_URL and STAGING_BUCKET):
        raise SystemExit("set INDEXER_FILES_QUEUE_URL and INDEXER_STAGING_BUCKET")
    if mode == "urls" and not JOBS_QUEUE_URL:
        raise SystemExit("set INDEXER_JOBS_QUEUE_URL")
    import boto3
    from botocore.config import Config

    from indexer.cache import make_cache
    from indexer.config import LOCAL_EMBEDDING_MODEL
    from indexer.embed import TokenCounter, make_embedder
    from indexer.pinecone_store import PineconeStore

    options = Config(connect_timeout=5, read_timeout=max(60, WORKER_WAIT_SECONDS + 10), retries={"max_attempts": 3, "mode": "standard"})
    hooks: dict = {}
    shared = {"index": PineconeStore(retry_budget_s=PINECONE_RETRY_SECONDS), "embedder": make_embedder(retry_budget_s=EMBED_RETRY_SECONDS), "chunker": TokenCounter(LOCAL_EMBEDDING_MODEL), "cache": make_cache()}
    if mode == "files":
        from indexer.files import make_files

        queue_url, region = FILES_QUEUE_URL, STAGING_REGION
        kept = make_files()  # the rows of "My files" (11.200); None without INDEXER_FILES_TABLE
        handle = file_handler(s3=boto3.client("s3", region_name=STAGING_REGION, config=options), bucket=STAGING_BUCKET, files=kept, **shared)
        if kept is not None:
            hooks = {"on_retry": Recorder(kept, log_line, STAGING_BUCKET).retry}
    else:
        from indexer.chat_store import make_chat_store
        from indexer.files import make_files
        from indexer.page_status import Recorder as StatusRecorder, make_page_status
        from indexer.urljob import url_handler

        queue_url, region = JOBS_QUEUE_URL, JOBS_REGION
        status = make_page_status()  # why a bookmark is not indexed (11.197); None without INDEXER_STATUS_TABLE
        handle = url_handler(**shared, chats=make_chat_store(),  # for the job that deletes a tenant's data (11.167): the chat table and the staged files, when set
                             s3=boto3.client("s3", region_name=STAGING_REGION, config=options) if STAGING_BUCKET else None, bucket=STAGING_BUCKET,
                             status=status, files=make_files())
        if status is not None:
            recorder = StatusRecorder(status, log_line)
            hooks = {"on_result": recorder.result, "on_retry": recorder.retry}
    sqs = boto3.client("sqs", region_name=region, config=options)
    stop = threading.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda *_: stop.set())
    log_line(event=f"{mode} worker started")
    count = run(sqs, queue_url, handle, stop, probe=make_probe(shared["embedder"], shared["index"]), deadline=JOB_DEADLINE_SECONDS,
                   service="file-worker" if mode == "files" else "url-worker", **hooks)
    log_line(event=f"{mode} worker stopped", **count)


if __name__ == "__main__":
    main()
