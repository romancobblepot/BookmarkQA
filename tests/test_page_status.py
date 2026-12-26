"""Why a bookmark is not in the knowledge (crawler_architecture.md 11.197, B1-B4): the status rows, the worker's hooks and the outline view."""
import json
import threading

import boto3
import moto
import pytest

from indexer import outline, urljob, worker
from indexer.config import JOB_MAX_RECEIVES
from indexer.page_status import TABLE_SPEC, PageStatus, Recorder, page_key, retry_reason

TENANT = "t_0123456789abcdef"
OTHER = "t_fedcba9876543210"
URL = "https://a.example/guide"


@pytest.fixture
def table(monkeypatch):
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with moto.mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(TableName="bookmark-page-status", **TABLE_SPEC)
        ticks = iter(range(1_000, 100_000))
        yield PageStatus(client, "bookmark-page-status", clock=lambda: next(ticks)), client


def test_a_row_is_written_overwritten_read_and_cleared(table):
    store, _ = table
    assert store.read(TENANT) == {}
    store.retrying(TENANT, URL, "could not connect to the site", 1)
    assert store.read(TENANT) == {page_key(URL): {"state": "retrying", "reason": "could not connect to the site", "tries": 1}}
    store.retrying(TENANT, URL, "the site took too long to answer", 2)  # a later try overwrites: the reason updates itself
    store.failed(TENANT, URL, "gave up after 3 tries: the site took too long to answer", 3)
    assert store.read(TENANT) == {page_key(URL): {"state": "failed", "reason": "gave up after 3 tries: the site took too long to answer", "tries": 3}}
    store.clear(TENANT, URL)
    store.clear(TENANT, URL)  # clearing what is not there is not an error
    assert store.read(TENANT) == {}


def test_the_key_is_a_hash_of_the_cleaned_address_and_no_address_or_text_is_stored(table):
    store, client = table
    assert len(page_key(URL)) == 32 and page_key(URL) == page_key(URL + "?utm_source=newsletter") and page_key(URL) != page_key("https://a.example/other")
    store.failed(TENANT, "https://secret.example/private/path?token=abc", "the page needs a login", 1)
    stored = json.dumps(client.scan(TableName="bookmark-page-status")["Items"])
    assert "secret.example" not in stored and "private" not in stored and "token" not in stored
    item = client.scan(TableName="bookmark-page-status")["Items"][0]
    assert set(item) == {"tenant_id", "page", "state", "reason", "tries", "at"} and int(item["at"]["N"]) >= 1_000_000  # the clock, in milliseconds


def test_a_reason_is_cut_to_its_limit_and_a_tenant_id_must_be_valid(table):
    store, _ = table
    store.failed(TENANT, URL, "x" * 500, 1)
    assert len(store.read(TENANT)[page_key(URL)]["reason"]) == 160
    for bad in ("", "nobody", "t_../x", None):
        for call in (lambda: store.failed(bad, URL, "r"), lambda: store.read(bad), lambda: store.clear(bad, URL), lambda: store.delete_tenant(bad)):
            with pytest.raises(ValueError):
                call()


def test_tenants_never_see_each_others_rows_and_deleting_one_tenant_deletes_only_its_rows(table):
    store, _ = table
    for n in range(60):  # more than one batch of 25
        store.failed(TENANT, f"https://a.example/p{n}", "the page has too little text to index", 1)
    store.failed(OTHER, URL, "the page needs a login", 1)
    assert len(store.read(TENANT)) == 60 and list(store.read(OTHER)) == [page_key(URL)]
    assert store.delete_tenant(TENANT) == 60
    assert store.read(TENANT) == {} and len(store.read(OTHER)) == 1
    assert store.delete_tenant(TENANT) == 0


@pytest.mark.parametrize("error, phrase", [
    (RuntimeError("fetch timeout: ReadTimeout: https://secret.example/x"), "the site took too long to answer"),
    (RuntimeError("fetch error: ConnectError: All connection attempts failed"), "could not connect to the site"),
    (RuntimeError("fetch error: ConnectError: [SSL: SSLV3_ALERT_HANDSHAKE_FAILURE]"), "a secure connection to the site could not be set up"),
    (RuntimeError("fetch error: "), "could not connect to the site"),
    (RuntimeError("fetch blocked: x"), "the page could not be fetched"),
    (worker.JobTooSlow("the job passed its 240 s limit"), "processing the page took too long"),
    (ValueError("Pinecone said something with a secret title"), "something went wrong while processing the page"),
])
def test_a_retry_is_given_a_fixed_phrase_and_none_of_the_error_text_is_kept(error, phrase):
    assert retry_reason(error) == phrase
    assert "secret" not in phrase


class Spy:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def __getattr__(self, name):
        def call(*args, **kwargs):
            if self.fail:
                raise RuntimeError("DynamoDB is down")
            self.calls.append((name, *args, kwargs) if kwargs else (name, *args))
        return call


def body(**extra):
    return json.dumps({"tenant_id": TENANT, "url": URL, **extra})


def test_the_recorder_writes_failed_for_a_final_failure_and_clears_for_every_way_of_being_in_the_knowledge():
    spy, lines = Spy(), []
    recorder = Recorder(spy, lambda **f: lines.append(f))
    recorder.result(body(), [{"status": "failed", "reason": "the page has too little text to index"}], 1)
    recorder.result(body(), [{"status": "failed", "reason": "the page needs a login"}], 3)
    for status in ("indexed", "already indexed", "superseded", "removed"):
        recorder.result(body(), [{"status": status}], 1)  # "removed" keeps a `removed` row (the person's removal in the web app, 11.202); the others clear it
    recorder.result(body(), [{"status": "something else"}], 1)
    assert spy.calls == [("failed", TENANT, URL, "the page has too little text to index", 1), ("failed", TENANT, URL, "the page needs a login", 3)] + [("clear", TENANT, URL, {"keep_removed": False})] * 3 + [("clear", TENANT, URL, {"keep_removed": True})]
    assert lines == []


def test_the_recorder_shows_a_repeat_as_retrying_and_the_last_receive_as_gave_up():
    assert JOB_MAX_RECEIVES == 3  # user, 2026-12-26
    spy = Spy()
    recorder = Recorder(spy, lambda **f: None)
    error = RuntimeError("fetch error: ConnectError: All connection attempts failed")
    for receives in range(1, JOB_MAX_RECEIVES + 1):
        recorder.retry(body(), error, receives)
    assert spy.calls[:2] == [("retrying", TENANT, URL, "could not connect to the site", n) for n in (1, 2)]
    assert spy.calls[2] == ("failed", TENANT, URL, "gave up after 3 tries: could not connect to the site", 3)


def test_the_recorder_ignores_removals_tenant_deletions_and_messages_it_cannot_read_and_never_raises():
    spy, lines = Spy(), []
    recorder = Recorder(spy, lambda **f: lines.append(f))
    for text in (json.dumps({"tenant_id": TENANT, "remove_url": URL}), json.dumps({"tenant_id": TENANT, "delete_tenant": True}), "not json", "[]",
                 json.dumps({"tenant_id": TENANT}), json.dumps({"url": URL})):
        recorder.result(text, [{"status": "failed", "reason": "r"}], 1)
        recorder.retry(text, RuntimeError("x"), 1)
    assert spy.calls == [] and lines == []
    broken = Spy(fail=True)
    failing = Recorder(broken, lambda **f: lines.append(f))
    failing.result(body(), [{"status": "failed", "reason": "r"}], 1)
    failing.retry(body(), RuntimeError("x"), 1)
    failing.result(body(), [{"status": "indexed"}], 1)
    assert [line["event"] for line in lines] == ["page status not recorded"] * 3 and "a.example" not in repr(lines)


class Queue:
    """One message, brought back after each failed try (its visibility timeout passing), moved aside after the url queue's limit of receives."""

    def __init__(self, body_text, stop):
        self.message, self.stop, self.deleted, self.receives = {"MessageId": "1", "ReceiptHandle": "h1", "Body": body_text}, stop, [], 0

    def receive_message(self, **kwargs):
        if self.deleted or self.receives >= JOB_MAX_RECEIVES:
            self.stop.set()
            return {}
        self.receives += 1
        return {"Messages": [{**self.message, "Attributes": {"ApproximateReceiveCount": str(self.receives)}}]}

    def delete_message(self, QueueUrl, ReceiptHandle):
        self.deleted.append(ReceiptHandle)


def run_worker(handle, store, text=None):
    stop = threading.Event()
    queue = Queue(text or body(), stop)
    lines = []
    recorder = Recorder(store, lambda **f: lines.append(f))
    worker.run(queue, "q", handle, stop, pause=0, log=lambda **f: lines.append(f), on_result=recorder.result, on_retry=recorder.retry)
    return queue, lines


def test_a_page_that_fails_every_try_goes_retrying_twice_then_failed_and_the_row_is_the_only_trace(table):
    store, _ = table
    seen = []

    def handle(text):
        row = store.read(TENANT).get(page_key(URL))  # the row as it was before this try
        seen.append(row and (row["state"], row["tries"]))
        raise RuntimeError("fetch error: ConnectError: All connection attempts failed")

    queue, lines = run_worker(handle, store)
    assert queue.receives == 3 and queue.deleted == []
    assert seen == [None, ("retrying", 1), ("retrying", 2)]
    assert store.read(TENANT)[page_key(URL)] == {"state": "failed", "reason": "gave up after 3 tries: could not connect to the site", "tries": 3}
    assert "a.example" not in repr(lines)


def test_a_retry_that_succeeds_removes_the_row_and_a_final_failure_keeps_its_reason(table):
    store, _ = table
    tries = []

    def flaky(text):
        tries.append(1)
        if len(tries) < 3:
            raise RuntimeError("fetch timeout: ReadTimeout")
        return [{"status": "indexed", "chunks": 3}]

    queue, _ = run_worker(flaky, store)
    assert queue.deleted == ["h1"] and store.read(TENANT) == {}  # tries 1 and 2 wrote rows, the third cleared it
    other = "https://a.example/thin"
    run_worker(lambda text: [{"status": "failed", "reason": "the page has too little text to index"}], store, body().replace(URL, other))
    assert store.read(TENANT) == {page_key(other): {"state": "failed", "reason": "the page has too little text to index", "tries": 1}}


def test_a_page_removed_after_the_job_was_sent_has_no_row(table):
    store, _ = table
    store.retrying(TENANT, URL, "could not connect to the site", 1)
    run_worker(lambda text: [{"status": "removed", "reason": "the page was removed after this job was queued"}], store)
    assert store.read(TENANT) == {}


def test_a_provider_that_refuses_leaves_no_row(table):
    from indexer.embed import ProviderRefused

    store, _ = table
    stop = threading.Event()

    def refused(text):
        stop.set()
        raise ProviderRefused("no credits")

    recorder = Recorder(store, lambda **f: None)
    worker.run(Queue(body(), stop), "q", refused, stop, pause=0, log=lambda **f: None, probe=None, probe_every=0,
               on_result=recorder.result, on_retry=recorder.retry)
    assert store.read(TENANT) == {}


def test_the_url_handler_deletes_the_row_of_a_removed_page_and_all_rows_of_a_deleted_tenant(monkeypatch):
    from test_indexer import FakeCacheBumps, FakeChunker, FakePineconeIndex, FakeVectors, index_page_at

    monkeypatch.setattr(urljob, "VERIFY_SETTLE_SECONDS", 0.0)
    spy, index, vectors = Spy(), FakePineconeIndex(), FakeVectors()
    index_page_at(index, URL, vectors, tenant=TENANT)
    handle = urljob.url_handler(index=index, embedder=vectors, chunker=FakeChunker(), cache=FakeCacheBumps(), status=spy)
    handle(json.dumps({"job_id": "b" * 32, "tenant_id": TENANT, "sent_ms": 5000, "remove_url": URL}))
    assert spy.calls == [("clear", TENANT, URL)]
    monkeypatch.setattr(urljob, "delete_tenant_data", lambda *a, **k: {"status": "deleted"})
    spy.calls.clear()
    spy.delete_tenant = lambda tenant: spy.calls.append(("delete_tenant", tenant)) or 7
    result = handle(json.dumps({"job_id": "c" * 32, "tenant_id": TENANT, "sent_ms": 6000, "delete_tenant": True}))
    assert spy.calls == [("delete_tenant", TENANT)] and result[0]["status_rows"] == 7
    failing = urljob.url_handler(index=index, embedder=vectors, chunker=FakeChunker(), cache=FakeCacheBumps(), status=Spy(fail=True))
    with pytest.raises(RuntimeError):  # a row that cannot be deleted fails the job, so the queue runs it again
        failing(json.dumps({"job_id": "d" * 32, "tenant_id": TENANT, "sent_ms": 7000, "remove_url": URL}))


STORED = {"updated": "2026-12-25T10:00:00Z", "folders": [{"name": "Reading", "folders": [], "bookmarks": [
    {"title": "In", "url": "https://a.example/in"}, {"title": "New", "url": "https://a.example/new"}, {"title": "Retry", "url": "https://a.example/retry"},
    {"title": "Thin", "url": "https://a.example/thin"}]}]}
ROWS = {page_key("https://a.example/retry"): {"state": "retrying", "reason": "could not connect to the site", "tries": 2},
        page_key("https://a.example/thin"): {"state": "failed", "reason": "the page has too little text to index", "tries": 1},
        page_key("https://a.example/in"): {"state": "failed", "reason": "left over", "tries": 3}}  # in the index: the row is ignored


def states(shown):
    return [(b["title"], b["ready"], b["state"], b["reason"], b["tries"]) for b in shown["folders"][0]["bookmarks"]]


def test_the_outline_marks_each_bookmark_indexed_pending_retrying_or_failed_with_its_reason():
    listing = {"urls": ["https://a.example/in"], "truncated": False}
    shown = outline.view(STORED, listing, ROWS)
    assert shown["max_tries"] == 3
    assert states(shown) == [("In", True, "indexed", None, None), ("New", False, "pending", None, None),
                             ("Retry", False, "retrying", "could not connect to the site", 2), ("Thin", False, "failed", "the page has too little text to index", 1)]


def test_a_state_that_cannot_be_told_is_null_and_never_a_guess():
    listing = {"urls": ["https://a.example/in"], "truncated": False}
    assert [s[2] for s in states(outline.view(STORED, listing, None))] == ["indexed", None, None, None]  # the rows could not be read
    assert [s[1:3] for s in states(outline.view(STORED, None, ROWS))] == [(None, None)] * 4  # the index could not be listed
    cut = outline.view(STORED, {"urls": ["https://a.example/in"], "truncated": True}, ROWS)
    assert [s[1:3] for s in states(cut)] == [(True, "indexed"), (None, None), (None, None), (None, None)]  # a cut-short list: only what is in it is known


def test_the_reader_reads_the_rows_and_survives_a_failing_status_table():
    class Store:
        def get(self, tenant):
            return STORED

    pages = lambda tenant: {"urls": ["https://a.example/in"], "truncated": False}  # noqa: E731
    asked = []

    def rows(tenant):
        asked.append(tenant)
        return ROWS

    shown = outline.reader(Store(), pages, rows)(TENANT)
    assert asked == [TENANT] and states(shown)[2][2] == "retrying"

    def down(tenant):
        raise RuntimeError("DynamoDB is down")

    assert [s[2] for s in states(outline.reader(Store(), pages, down)(TENANT))] == ["indexed", None, None, None]
    assert [s[2] for s in states(outline.reader(Store(), pages)(TENANT))] == ["indexed", None, None, None]
    assert outline.reader(None, pages, rows) is None


def test_the_deployment_files_match_what_the_code_uses():
    from pathlib import Path

    deploy = Path(__file__).parent.parent / "deploy"
    table = json.loads((deploy / "dynamodb" / "page-status-table.json").read_text())["Resources"]["PageStatusTable"]["Properties"]
    assert table["TableName"] == "bookmark-page-status"
    for key in ("AttributeDefinitions", "KeySchema", "BillingMode"):
        assert table[key] == TABLE_SPEC[key]
    arn = "arn:aws:dynamodb:us-east-1:579432667635:table/bookmark-page-status"
    worker_rule = next(rule for rule in json.loads((deploy / "iam" / "url-worker-policy.json").read_text())["Statement"] if rule["Sid"] == "WritePageStatusOfAllTenants")
    assert worker_rule["Resource"] == [arn] and set(worker_rule["Action"]) == {"dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:Query", "dynamodb:BatchWriteItem"}
    (query_rule,) = json.loads((deploy / "iam" / "query-service-status-policy.json").read_text())["Statement"]
    assert query_rule["Resource"] == [arn] and query_rule["Action"] == ["dynamodb:Query"]  # the query service only reads
    for name in ("url-worker", "query-service"):
        env = {e["name"]: e["value"] for e in json.loads((deploy / f"{name}.json").read_text())["containerDefinitions"][0]["environment"]}
        assert env["INDEXER_STATUS_TABLE"] == "bookmark-page-status"
    ingest = {e["name"] for e in json.loads((deploy / "ingest-api.json").read_text())["containerDefinitions"][0]["environment"]}
    assert "INDEXER_STATUS_TABLE" in ingest  # since 11.202 the ingestion API remembers the bookmarks removed in the web app, and only writes and deletes them
    remember = next(rule for rule in json.loads((deploy / "iam" / "ingest-api-policy.json").read_text())["Statement"] if rule["Sid"] == "RememberTheBookmarksRemovedInTheWebApp")
    assert remember["Resource"] == [arn] and set(remember["Action"]) == {"dynamodb:PutItem", "dynamodb:DeleteItem"}
