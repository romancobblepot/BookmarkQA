"""The tenant's uploaded files for "My files" (crawler_architecture.md 11.200): the rows, the upload, the removal by the file worker, GET /files."""
import http.client
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import boto3
import moto
import pytest

from indexer import files, ingest_service, jobs, service, staging, tenants, urljob, worker
from indexer.files import FileStore, FilesLimit, Recorder, TABLE_SPEC, clean_name, name_from_header, view
from indexer.ingest import BadMessage, parse_removal

from test_indexer import (PDF, PDF_LINES, FakeCacheBumps, FakeChunker, FakePineconeIndex, FakeS3, FakeSQS, FakeStagedFiles, FakeVectors,
                          chunk_ids_of, make_pdf)

TENANT = "t_0123456789abcdef"
OTHER = "t_fedcba9876543210"
FILE = "a" * 32
FILE2 = "b" * 32
WEB = "http://localhost:3000"


@pytest.fixture
def table(monkeypatch):
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with moto.mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(TableName="bookmark-files", **TABLE_SPEC)
        ticks = iter(range(1_000, 100_000))
        yield FileStore(client, "bookmark-files", clock=lambda: next(ticks)), client


# ---- the rows ----

def test_a_row_is_registered_marked_read_and_deleted(table):
    store, _ = table
    assert store.read(TENANT) == [] and store.count(TENANT) == 0
    store.register(TENANT, FILE, "report.pdf", 5231)
    (row,) = store.read(TENANT)
    assert row == {"id": FILE, "name": "report.pdf", "size": 5231, "state": "waiting", "reason": None, "title": None, "tries": None, "uploaded_at": 1_000_000}
    assert store.mark(TENANT, FILE, "retrying", "something went wrong while processing the file", tries=2)
    assert store.read(TENANT)[0]["state"] == "retrying" and store.read(TENANT)[0]["tries"] == 2
    assert store.mark(TENANT, FILE, "indexed", title="Raft notes")
    row = store.read(TENANT)[0]
    assert row["state"] == "indexed" and row["title"] == "Raft notes" and row["reason"] is None and row["name"] == "report.pdf"
    store.delete(TENANT, FILE)
    store.delete(TENANT, FILE)  # deleting what is not there is not an error
    assert store.read(TENANT) == [] and store.count(TENANT) == 0


def test_the_row_holds_the_name_and_nothing_else_of_the_file(table):
    store, client = table
    store.register(TENANT, FILE, "secret plans.pdf", 10)
    (item,) = client.scan(TableName="bookmark-files")["Items"]
    assert set(item) == {"tenant_id", "file_id", "name", "size", "state", "uploaded_at"}
    store.mark(TENANT, FILE, "failed", "x" * 500)
    assert len(store.read(TENANT)[0]["reason"]) == 160
    with pytest.raises(ValueError):  # a worker may not set "removing" (only the ingestion API's removal does) or an unknown state
        store.mark(TENANT, FILE, "removing")
    with pytest.raises(ValueError):
        store.mark(TENANT, FILE, "gone")


@pytest.mark.parametrize("raw, shown", [
    ("report.pdf", "report.pdf"),
    ("a\x00b\nc\td.pdf", "a b c d.pdf"),  # control characters become spaces
    ("\u202etxt.fdp", "txt.fdp"),  # a right-to-left override is not kept
    ("  many   spaces  .pdf", "many spaces .pdf"),
    ("<img src=x onerror=alert(1)>.pdf", "<img src=x onerror=alert(1)>.pdf"),  # kept as text: showing it as text is the web page's job
    ("日本語のファイル.pdf", "日本語のファイル.pdf"),
    ("x" * 500, "x" * 200),
    ("", ""),
    (None, ""),
])
def test_a_name_is_plain_text_without_control_characters_and_at_most_200_characters(raw, shown):
    assert clean_name(raw) == shown


def test_the_name_header_is_percent_encoded_utf8_read_to_a_limit_and_cleaned():
    assert name_from_header(urllib.parse.quote("Prix € – été.pdf")) == "Prix € – été.pdf"
    assert name_from_header("%FF%FEbad.pdf").endswith("bad.pdf")  # not UTF-8: replaced, never an error
    assert name_from_header("%00%0A%202e.pdf") == "2e.pdf"
    assert name_from_header("a" * 100_000) == "a" * 200
    assert name_from_header(None) == "" and name_from_header("") == ""


def test_a_worker_update_never_brings_back_a_deleted_row_or_undoes_a_removal(table):
    store, _ = table
    assert store.mark(TENANT, FILE, "indexed") is False and store.read(TENANT) == []  # a late update after the row was deleted
    store.register(TENANT, FILE, "a.pdf", 1)
    assert store.removing(TENANT, [FILE, FILE2]) == 1  # the second one has no row: not an error, and no row is made
    assert store.read(TENANT)[0]["state"] == "removing" and len(store.read(TENANT)) == 1
    assert store.mark(TENANT, FILE, "indexed", title="T") is False and store.read(TENANT)[0]["state"] == "removing"
    assert store.mark(TENANT, FILE, "failed", "r") is False and store.read(TENANT)[0]["state"] == "removing"


def test_tenants_never_see_each_others_rows_and_deleting_a_tenant_deletes_only_its_rows(table):
    store, _ = table
    for n in range(60):  # more than one batch of 25
        store.register(TENANT, f"{n:032x}", f"f{n}.pdf", n)
    store.register(OTHER, FILE, "other.pdf", 1)
    assert len(store.read(TENANT)) == 60 and [r["name"] for r in store.read(OTHER)] == ["other.pdf"]
    assert store.mark(OTHER, f"{3:032x}", "indexed") is False  # the same id under another tenant is another row, and there is none
    assert store.delete_tenant(TENANT) == 60
    assert store.read(TENANT) == [] and len(store.read(OTHER)) == 1 and store.delete_tenant(TENANT) == 0


def test_a_tenant_id_must_be_valid_everywhere(table):
    store, _ = table
    for bad in ("", "nobody", "t_../x", None):
        for call in (lambda: store.register(bad, FILE, "a", 1), lambda: store.read(bad), lambda: store.count(bad), lambda: store.delete(bad, FILE),
                     lambda: store.delete_tenant(bad), lambda: store.mark(bad, FILE, "indexed"), lambda: store.removing(bad, [FILE])):
            with pytest.raises(ValueError):
                call()


def test_a_tenant_may_have_at_most_200_files_and_can_add_again_after_deleting(table):
    store, client = table
    small = FileStore(client, "bookmark-files", max_files=3)
    for n in range(3):
        small.register(TENANT, f"{n:032x}", f"f{n}.pdf", 1)
    with pytest.raises(FilesLimit) as limit:
        small.register(TENANT, FILE, "one too many.pdf", 1)
    assert "3 files" in str(limit.value) and small.count(TENANT) == 3
    small.register(OTHER, FILE, "other tenant has its own room.pdf", 1)
    small.delete(TENANT, f"{0:032x}")
    small.register(TENANT, FILE, "now it fits.pdf", 1)
    assert small.count(TENANT) == 3
    assert files.FILES_MAX_PER_TENANT == 200 and store.max_files == 200


# ---- the upload ----

class RowCheckingS3(FakeS3):
    """Records which rows existed when the file was put in S3: a worker must always find the file's row."""

    def __init__(self, store, **kw):
        super().__init__(**kw)
        self.store, self.rows_then = store, []

    def put_object(self, **kwargs):
        self.rows_then.append([row["id"] for row in self.store.read(TENANT)])
        super().put_object(**kwargs)


def test_staging_writes_the_row_before_the_file_and_the_name_never_reaches_the_key(table):
    store, _ = table
    s3 = RowCheckingS3(store)
    file_id = staging.Staging(s3, "bucket", files=store)(TENANT, PDF, "quarterly report.pdf")
    assert s3.rows_then == [[file_id]]
    (key,) = s3.objects
    assert key == f"staging/{TENANT}/{file_id}.pdf" and "quarterly" not in json.dumps({k: {x: y for x, y in v.items() if x != "Body"} for k, v in s3.objects.items()})
    assert store.read(TENANT)[0]["name"] == "quarterly report.pdf" and store.read(TENANT)[0]["size"] == len(PDF)


def test_a_file_that_could_not_be_stored_leaves_no_row_and_a_refused_one_makes_none(table):
    store, _ = table
    with pytest.raises(RuntimeError):
        staging.Staging(FakeS3(fail=True), "bucket", files=store)(TENANT, PDF, "a.pdf")
    assert store.read(TENANT) == []
    ok = staging.Staging(FakeS3(), "bucket", max_bytes=1000, files=store)
    for data in (b"not a pdf", b"%PDF-" + b"x" * 1000):
        with pytest.raises(staging.UploadRefused):
            ok(TENANT, data, "bad.pdf")
    assert store.read(TENANT) == []


def test_a_tenant_at_its_limit_is_refused_before_anything_is_stored(table):
    store, client = table
    s3 = FakeS3()
    full = staging.Staging(s3, "bucket", files=FileStore(client, "bookmark-files", max_files=1))
    full(TENANT, PDF, "one.pdf")
    with pytest.raises(FilesLimit):
        full(TENANT, PDF, "two.pdf")
    assert len(s3.objects) == 1 and len(store.read(TENANT)) == 1
    full(OTHER, PDF, "elsewhere.pdf")  # another tenant has its own room


def test_a_failing_table_fails_the_upload_and_stores_nothing():
    class Broken:
        def register(self, *args):
            raise RuntimeError("dynamodb down")

    s3 = FakeS3()
    with pytest.raises(RuntimeError):
        staging.Staging(s3, "bucket", files=Broken())(TENANT, PDF, "a.pdf")
    assert s3.objects == {}


def serve(make, **kw):
    server = make(port=0, **kw)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def call(base, path, data=None, token=None, method=None, headers=None):
    request = urllib.request.Request(base + path, data=data, method=method, headers={**({"Authorization": f"Bearer {token}"} if token else {}), **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def test_post_upload_keeps_the_name_from_the_header_and_answers_409_at_the_limit(tmp_path, table):
    store, client = table
    path = tmp_path / "tenants.json"
    alice_id, alice = tenants.create("alice", path)
    bob_id, bob = tenants.create("bob", path)
    s3 = FakeS3()
    server, base = serve(ingest_service.make_server, stage=staging.Staging(s3, "bucket", files=FileStore(client, "bookmark-files", max_files=2)), tenants_file=path)
    try:
        encoded = {"X-File-Name": urllib.parse.quote("Résumé \u202e<b>.pdf")}
        status, body = call(base, "/upload", PDF, alice, headers=encoded)
        assert status == 201 and store.read(alice_id)[0]["id"] == body["id"] and store.read(alice_id)[0]["name"] == "Résumé <b>.pdf"
        assert call(base, "/upload", PDF, alice)[0] == 201 and sorted(r["name"] for r in store.read(alice_id))[0] == ""  # no header: no name
        status, body = call(base, "/upload", PDF, alice, headers={"X-File-Name": "third.pdf"})
        assert status == 409 and "2 files" in body["error"] and len(s3.objects) == 2 and len(store.read(alice_id)) == 2
        assert call(base, "/upload", PDF, bob, headers={"X-File-Name": "bobs.pdf"})[0] == 201 and [r["name"] for r in store.read(bob_id)] == ["bobs.pdf"]
        assert call(base, "/upload", PDF, "wrong")[0] == 401 and call(base, "/upload", b"not a pdf", alice)[0] == 400
        assert len(store.read(alice_id)) == 2  # a refused upload leaves no row
    finally:
        server.shutdown()
        server.server_close()


def test_the_ingestion_api_lets_the_web_page_send_the_name_header_from_its_own_origin_only(tmp_path):
    path = tmp_path / "tenants.json"
    tenants.create("alice", path)
    server, base = serve(ingest_service.make_server, stage=staging.Staging(FakeS3(), "bucket"), tenants_file=path, cors_origins=(WEB,))
    port = server.server_address[1]
    try:
        def preflight(origin):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            connection.request("OPTIONS", "/upload", headers={"Origin": origin, "Access-Control-Request-Method": "POST",
                                                              "Access-Control-Request-Headers": "authorization,content-type,x-file-name"})
            answer = connection.getresponse()
            answer.read()
            return answer.status, dict(answer.getheaders())

        status, headers = preflight(WEB)
        assert status == 204 and headers["Access-Control-Allow-Origin"] == WEB and "X-File-Name" in headers["Access-Control-Allow-Headers"]
        assert "POST" in headers["Access-Control-Allow-Methods"]
        assert preflight("https://evil.example.com")[0] == 404
    finally:
        server.shutdown()
        server.server_close()


# ---- the removal: the file worker does it ----

def test_removing_uploads_goes_to_the_file_queue_marks_the_rows_and_never_to_the_url_queue(table):
    store, _ = table
    store.register(TENANT, FILE, "a.pdf", 1)
    store.register(TENANT, FILE2, "b.pdf", 1)
    sqs = FakeSQS()
    queue = jobs.Jobs(sqs, "urls", files_queue_url="files", files=store)
    ids = queue.remove(TENANT, ["https://example.com/page", f"upload://{FILE}", f"upload://{FILE2}", f"upload://{FILE}"])
    where = {}
    for url, entries in sqs.batches:
        where.setdefault(url, []).extend(json.loads(e["MessageBody"])["remove_url"] for e in entries)
    assert where == {"urls": ["https://example.com/page"], "files": [f"upload://{FILE}", f"upload://{FILE2}"]} and len(ids) == 3
    assert {r["id"]: r["state"] for r in store.read(TENANT)} == {FILE: "removing", FILE2: "removing"}
    for _, entries in sqs.batches:
        for entry in entries:
            assert set(json.loads(entry["MessageBody"])) == {"job_id", "tenant_id", "sent_ms", "remove_url"}


def test_a_removal_of_uploads_without_a_file_queue_is_an_error_and_sends_nothing(table):
    store, _ = table
    sqs = FakeSQS()
    queue = jobs.Jobs(sqs, "urls", files=store)
    with pytest.raises(RuntimeError):
        queue.remove(TENANT, ["https://example.com/page", f"upload://{FILE}"])
    assert sqs.batches == []  # not even the page's removal: the request is not half done
    assert queue.remove(TENANT, ["https://example.com/page"]) and len(sqs.batches) == 1  # pages need no file queue


def test_a_row_that_cannot_be_marked_does_not_fail_a_removal_that_is_queued():
    class Broken:
        def removing(self, *args):
            raise RuntimeError("dynamodb down")

    sqs = FakeSQS()
    ids = jobs.Jobs(sqs, "urls", files_queue_url="files", files=Broken()).remove(TENANT, [f"upload://{FILE}"])
    assert len(ids) == 1 and sqs.batches[0][0] == "files"


def test_post_bookmarks_remove_for_an_upload_without_a_file_queue_is_a_500_that_says_nothing(tmp_path):
    path = tmp_path / "tenants.json"
    _, token = tenants.create("alice", path)
    queue = jobs.Jobs(FakeSQS(), "urls")
    server, base = serve(ingest_service.make_server, enqueue=queue, remove=queue.remove, tenants_file=path)
    try:
        status, body = call(base, "/bookmarks/remove", json.dumps({"urls": [f"upload://{FILE}"]}).encode(), token)
        assert status == 500 and body == {"error": "internal error"}
    finally:
        server.shutdown()
        server.server_close()


def event(key, bucket="b"):
    return json.dumps({"Records": [{"eventName": "ObjectCreated:Put", "s3": {"bucket": {"name": bucket}, "object": {"key": key}}}]})


def removal(file_id=FILE, tenant=TENANT, sent=5_000, url=None, **extra):
    return json.dumps({"job_id": "c" * 32, "tenant_id": tenant, "sent_ms": sent, "remove_url": url or f"upload://{file_id}", **extra})


def key_of(file_id=FILE, tenant=TENANT):
    return f"staging/{tenant}/{file_id}.pdf"


class Lines(list):
    def __call__(self, **fields):
        self.append(fields)


def make_handler(store, s3, index=None, cache=None, lines=None):
    index = index if index is not None else FakePineconeIndex()
    cache = cache if cache is not None else FakeCacheBumps()
    return worker.file_handler(s3=s3, bucket="b", index=index, embedder=FakeVectors(), chunker=FakeChunker(), cache=cache, files=store,
                               log=lines if lines is not None else Lines()), index, cache


def test_the_file_worker_records_indexed_with_the_pdfs_title_and_leaves_a_repeat_alone(table):
    store, _ = table
    store.register(TENANT, FILE, "raft.pdf", 100)
    s3 = FakeStagedFiles({key_of(): make_pdf(PDF_LINES, title="Raft notes")})
    handle, index, _ = make_handler(store, s3)
    (done,) = handle(event(key_of()))
    assert done["status"] == "indexed" and "title" not in done  # the title goes into the row, never into the log line
    (row,) = store.read(TENANT)
    assert row["state"] == "indexed" and row["title"] == "Raft notes" and row["name"] == "raft.pdf" and row["reason"] is None
    store.mark(TENANT, FILE, "indexed", title="Renamed by nobody")
    assert handle(event(key_of()))[0]["status"] == "already done" and store.read(TENANT)[0]["title"] == "Renamed by nobody"  # the repeat changes nothing


def test_the_file_worker_records_a_file_that_can_never_be_indexed_with_its_reason(table):
    store, _ = table
    store.register(TENANT, FILE, "scan.pdf", 100)
    store.register(TENANT, FILE2, "notes.pdf", 100)
    s3 = FakeStagedFiles({key_of(): b"%PDF-1.4 secret words that are not a pdf", key_of(FILE2): make_pdf([])})
    handle, index, _ = make_handler(store, s3)
    assert handle(event(key_of()))[0]["status"] == "failed" and handle(event(key_of(FILE2)))[0]["status"] == "failed"
    rows = {r["id"]: r for r in store.read(TENANT)}
    assert rows[FILE]["state"] == "failed" and rows[FILE]["reason"] and "secret" not in rows[FILE]["reason"]
    assert rows[FILE2]["state"] == "failed" and "no text" in rows[FILE2]["reason"]
    assert index.namespaces == {}


def test_a_failing_table_never_fails_the_indexing_job_and_is_logged_without_text():
    class Down:
        def mark(self, *args, **kwargs):
            raise RuntimeError("dynamodb down: secret name.pdf")

    lines = Lines()
    s3 = FakeStagedFiles({key_of(): make_pdf(PDF_LINES)})
    handle, index, _ = make_handler(Down(), s3, lines=lines)
    assert handle(event(key_of()))[0]["status"] == "indexed" and chunk_ids_of(index, TENANT, f"upload://{FILE}")
    assert lines == [{"event": "file status not recorded", "error": "RuntimeError"}] and "secret" not in json.dumps(lines)


def test_without_a_table_the_file_worker_works_as_before():
    s3 = FakeStagedFiles({key_of(): make_pdf(PDF_LINES)})
    handle = worker.file_handler(s3=s3, bucket="b", index=FakePineconeIndex(), embedder=FakeVectors(), chunker=FakeChunker(), cache=FakeCacheBumps())
    assert handle(event(key_of()))[0]["status"] == "indexed"


def test_the_file_worker_removes_an_indexed_upload_its_chunks_and_its_row_and_nothing_of_another_tenant(table, monkeypatch):
    store, _ = table
    monkeypatch.setattr(worker, "VERIFY_SETTLE_SECONDS", 0.0)
    for tenant in (TENANT, OTHER):
        store.register(tenant, FILE, "same id.pdf", 1)
    s3 = FakeStagedFiles({key_of(): make_pdf(PDF_LINES), key_of(tenant=OTHER): make_pdf(PDF_LINES)})
    handle, index, cache = make_handler(store, s3)
    handle(event(key_of()))
    handle(event(key_of(tenant=OTHER)))
    store.removing(TENANT, [FILE])
    (done,) = handle(removal())
    assert done["status"] == "removed" and done["deleted"] == 2 and done["tenant"] == TENANT and set(done) <= {"tenant", "job", "seconds", *worker.LOG_FIELDS}
    assert chunk_ids_of(index, TENANT, f"upload://{FILE}") == set() and len(chunk_ids_of(index, OTHER, f"upload://{FILE}")) == 2
    assert store.read(TENANT) == [] and [r["id"] for r in store.read(OTHER)] == [FILE]
    assert handle(removal())[0]["status"] == "already removed" and store.read(TENANT) == []  # safe to repeat
    assert (TENANT, f"upload://{FILE}") in cache.pages  # the cached answers that used the file are not served again


def test_a_removal_before_the_file_was_indexed_deletes_the_staged_file_and_its_row(table, monkeypatch):
    store, _ = table
    monkeypatch.setattr(worker, "VERIFY_SETTLE_SECONDS", 0.0)
    store.register(TENANT, FILE, "late.pdf", 1)
    s3 = FakeStagedFiles({key_of(): make_pdf(PDF_LINES)})
    handle, index, _ = make_handler(store, s3)
    assert handle(removal())[0]["status"] == "already removed"  # nothing in the index yet
    assert s3.deleted == [key_of()] and store.read(TENANT) == [] and index.namespaces == {}


def test_a_notification_that_arrives_after_a_removal_indexes_nothing(table, monkeypatch):
    store, _ = table
    monkeypatch.setattr(worker, "VERIFY_SETTLE_SECONDS", 0.0)
    store.register(TENANT, FILE, "late.pdf", 1)
    s3 = FakeStagedFiles({key_of(): make_pdf(PDF_LINES)})
    handle, index, _ = make_handler(store, s3)
    handle(removal(sent=9_000_000_000_000))
    s3.files[key_of()] = make_pdf(PDF_LINES)  # the file is there again when the notification of its upload is handled
    assert handle(event(key_of()))[0]["status"] == "removed" and index.namespaces == {} and store.read(TENANT) == []


def test_a_row_that_cannot_be_deleted_fails_the_removal_so_the_queue_runs_it_again(monkeypatch):
    monkeypatch.setattr(worker, "VERIFY_SETTLE_SECONDS", 0.0)

    class Stuck:
        def delete(self, *args):
            raise RuntimeError("dynamodb down")

    handle, _, _ = make_handler(Stuck(), FakeStagedFiles({}))
    with pytest.raises(RuntimeError):
        handle(removal())


@pytest.mark.parametrize("bad", [
    removal(tenant="nobody"), removal(url="https://example.com/page"), removal(url="upload://short"), removal(url="upload://" + "A" * 32),
    removal(extra="field"), removal(sent="soon"), removal(sent=True), json.dumps({"tenant_id": TENANT, "remove_url": 5}),
])
def test_a_removal_message_that_is_not_exactly_one_is_a_bad_message(bad):
    with pytest.raises(BadMessage):
        parse_removal(bad)
    handle, _, _ = make_handler(None, FakeStagedFiles({}))
    with pytest.raises(BadMessage):
        handle(bad)  # the worker leaves it for the dead-letter queue and removes nothing


def test_an_s3_notification_is_not_a_removal_and_a_removal_is_not_an_s3_notification():
    assert parse_removal(event(key_of())) is None and parse_removal("not json") is None and parse_removal("[]") is None
    assert parse_removal(removal())["remove_url"] == f"upload://{FILE}"
    with pytest.raises(BadMessage):
        worker.parse_s3_event(removal(), "b")


# ---- the retries of the file worker ----

class Queue:
    """One message, brought back after each failed try, moved aside after 5 receives."""

    def __init__(self, body_text, stop):
        self.message, self.stop, self.deleted, self.receives = {"MessageId": "1", "ReceiptHandle": "h1", "Body": body_text}, stop, [], 0

    def receive_message(self, **kwargs):
        if self.deleted or self.receives >= 5:
            self.stop.set()
            return {}
        self.receives += 1
        return {"Messages": [{**self.message, "Attributes": {"ApproximateReceiveCount": str(self.receives)}}]}

    def delete_message(self, QueueUrl, ReceiptHandle):
        self.deleted.append(ReceiptHandle)


def test_a_file_that_fails_every_try_shows_retrying_then_failed_with_a_fixed_reason_and_the_row_survives(table):
    store, _ = table
    store.register(TENANT, FILE, "a.pdf", 1)
    stop, lines, seen = threading.Event(), Lines(), []
    handle, _, _ = make_handler(store, FakeStagedFiles({key_of(): make_pdf(PDF_LINES)}), index=FakePineconeIndex(fail_upsert=True), lines=lines)
    queue = Queue(event(key_of()), stop)
    recorder = Recorder(store, lines, "b")

    def retry(body, error, receives):
        recorder.retry(body, error, receives)
        seen.append(dict(store.read(TENANT)[0]))

    worker.run(queue, "q", handle, stop, pause=0, log=lines, on_retry=retry)
    assert [(r["state"], r["tries"]) for r in seen] == [("retrying", 1), ("retrying", 2), ("retrying", 3), ("retrying", 4), ("failed", 5)]
    assert seen[0]["reason"] == "something went wrong while processing the file" and seen[-1]["reason"] == "gave up after 5 tries: something went wrong while processing the file"
    assert "pinecone" not in json.dumps(seen).lower() and queue.deleted == []  # none of the error's text was kept; the queue moves the message aside itself
    assert store.read(TENANT)[0]["name"] == "a.pdf"


def test_a_try_that_works_after_a_failure_ends_indexed(table):
    store, _ = table
    store.register(TENANT, FILE, "a.pdf", 1)
    stop, lines = threading.Event(), Lines()
    index = FakePineconeIndex(fail_upsert=True)
    handle, _, _ = make_handler(store, FakeStagedFiles({key_of(): make_pdf(PDF_LINES)}), index=index, lines=lines)
    queue = Queue(event(key_of()), stop)
    recorder = Recorder(store, lines, "b")

    def retry(body, error, receives):
        recorder.retry(body, error, receives)
        assert store.read(TENANT)[0]["state"] == "retrying"
        index.fail_upsert = False  # the second try works

    worker.run(queue, "q", handle, stop, pause=0, log=lines, on_retry=retry)
    assert store.read(TENANT)[0]["state"] == "indexed" and queue.deleted == ["h1"]


def test_the_recorder_ignores_removals_and_messages_it_cannot_read_and_never_raises(table):
    store, _ = table
    store.register(TENANT, FILE, "a.pdf", 1)
    recorder = Recorder(store, Lines(), "b")
    for body in (removal(), "not json", "[]", event("staging/other/x.txt"), event(key_of(), bucket="other")):
        recorder.retry(body, RuntimeError("x"), 5)
    assert store.read(TENANT)[0]["state"] == "waiting"

    class Down:
        def mark(self, *args, **kwargs):
            raise RuntimeError("down")

    lines = Lines()
    Recorder(Down(), lines, "b").retry(event(key_of()), RuntimeError("x"), 1)
    Recorder(Down(), lines, "b").result(TENANT, FILE, {"status": "indexed"})
    assert [line["event"] for line in lines] == ["file status not recorded"] * 2


# ---- the url worker's part ----

def test_the_url_worker_deletes_all_rows_of_a_deleted_tenant_and_the_row_of_an_old_upload_removal_only(table, monkeypatch):
    store, _ = table
    monkeypatch.setattr(urljob, "VERIFY_SETTLE_SECONDS", 0.0)
    for tenant in (TENANT, OTHER):
        store.register(tenant, FILE, "a.pdf", 1)
    store.register(TENANT, FILE2, "b.pdf", 1)
    handle = urljob.url_handler(index=FakePineconeIndex(), embedder=FakeVectors(), chunker=FakeChunker(), cache=FakeCacheBumps(), files=store)
    handle(json.dumps({"job_id": "d" * 32, "tenant_id": TENANT, "sent_ms": 5000, "remove_url": "https://example.com/page"}))
    assert len(store.read(TENANT)) == 2  # a page removal leaves the files alone
    handle(json.dumps({"job_id": "d" * 32, "tenant_id": TENANT, "sent_ms": 5000, "remove_url": f"upload://{FILE}"}))  # queued before removals moved to the file worker
    assert [r["id"] for r in store.read(TENANT)] == [FILE2] and len(store.read(OTHER)) == 1
    monkeypatch.setattr(urljob, "delete_tenant_data", lambda *a, **k: {"status": "deleted"})
    result = handle(json.dumps({"job_id": "e" * 32, "tenant_id": TENANT, "sent_ms": 6000, "delete_tenant": True}))
    assert result[0]["file_rows"] == 1 and store.read(TENANT) == [] and len(store.read(OTHER)) == 1


# ---- GET /files ----

def row(file_id, state="indexed", at=1000, **extra):
    return {"id": file_id, "name": f"{file_id[:2]}.pdf", "size": 10, "state": state, "reason": None, "title": None, "tries": None, "uploaded_at": at, **extra}


def test_the_list_is_newest_first_with_counts_and_a_reason_only_where_it_means_something():
    rows = [row("1" * 32, at=1000), row("2" * 32, "failed", at=3000, reason="not a PDF"), row("3" * 32, "retrying", at=2000, reason="something went wrong while processing the file"),
            row("4" * 32, "removing", at=4000, reason="stale"), row("5" * 32, "waiting", at=5000)]
    shown = view(rows, {"urls": [], "truncated": False})
    assert [f["id"][0] for f in shown["files"]] == ["5", "4", "2", "3", "1"]
    assert shown["counts"] == {"total": 5, "waiting": 1, "retrying": 1, "indexed": 1, "failed": 1, "removing": 1}
    assert {f["id"][0]: f["reason"] for f in shown["files"]} == {"5": None, "4": None, "2": "not a PDF", "3": "something went wrong while processing the file", "1": None}
    assert shown["max_files"] == 200 and shown["max_tries"] == 5 and shown["truncated"] is False and all(f["named"] for f in shown["files"])


def test_a_file_in_the_index_is_indexed_even_if_its_row_was_not_updated_and_a_file_with_no_row_is_listed_unnamed():
    rows = [row(FILE, "waiting", at=2000), row(FILE2, "retrying", at=1000, reason="x"), row("c" * 32, "failed", at=500, reason="not a PDF")]
    listing = {"urls": [f"upload://{FILE}", f"upload://{FILE2}", f"upload://{'c' * 32}", f"upload://{'d' * 32}", "https://example.com/a", "upload://short"], "truncated": True}
    shown = view(rows, listing)
    states = {f["id"][0]: f["state"] for f in shown["files"]}
    assert states == {"a": "indexed", "b": "indexed", "c": "failed", "d": "indexed"}  # a failed row stays failed; a bookmark and a malformed address are not files
    old = next(f for f in shown["files"] if f["id"] == "d" * 32)
    assert old == {"id": "d" * 32, "name": "", "size": None, "state": "indexed", "reason": None, "title": None, "tries": None, "uploaded_at": None, "named": False}
    assert shown["files"][-1]["id"] == "d" * 32 and shown["truncated"] is True  # no date: last
    assert view(rows, None)["counts"]["indexed"] == 0 and view([], None)["files"] == []  # the index could not be listed: the rows alone


def test_the_reader_reads_the_rows_survives_an_index_that_fails_and_fails_when_the_rows_cannot_be_read(table):
    store, client = table
    store.register(TENANT, FILE, "a.pdf", 1)
    store.register(OTHER, FILE2, "b.pdf", 1)

    def pages(tenant):
        return {"urls": [f"upload://{FILE}"], "truncated": False}

    shown = files.reader(store, pages)(TENANT)
    assert [f["name"] for f in shown["files"]] == ["a.pdf"] and shown["files"][0]["state"] == "indexed"

    def broken(tenant):
        raise RuntimeError("pinecone down")

    assert files.reader(store, broken)(TENANT)["files"][0]["state"] == "waiting"
    assert files.reader(None, pages) is None
    client.delete_table(TableName="bookmark-files")
    with pytest.raises(Exception):
        files.reader(store, pages)(TENANT)


def test_get_files_needs_a_login_shows_only_the_callers_files_and_hides_failures(tmp_path, table):
    store, client = table
    path = tmp_path / "tenants.json"
    alice_id, alice = tenants.create("alice", path)
    bob_id, bob = tenants.create("bob", path)
    store.register(alice_id, FILE, "alice's.pdf", 1)
    store.register(bob_id, FILE2, "bob's.pdf", 1)
    server, base = serve(service.make_server, answer=lambda q, t: {}, tenants_file=path, files=files.reader(store, None), cors_origins=(WEB,))
    off, base_off = serve(service.make_server, answer=lambda q, t: {}, tenants_file=path)
    try:
        status, body = call(base, "/files", token=alice)
        assert status == 200 and [f["name"] for f in body["files"]] == ["alice's.pdf"] and body["counts"]["total"] == 1
        assert [f["name"] for f in call(base, "/files", token=bob)[1]["files"]] == ["bob's.pdf"]
        assert call(base, "/files")[0] == 401 and call(base, "/files", token="wrong")[0] == 401
        assert call(base_off, "/files", token=alice) == (404, {"error": "not found"})  # no table: no route
        client.delete_table(TableName="bookmark-files")
        assert call(base, "/files", token=alice) == (500, {"error": "internal error"})
    finally:
        for each in (server, off):
            each.shutdown()
            each.server_close()


# ---- what is deployed ----

def test_the_deployment_files_match_what_the_code_uses():
    deploy = Path(__file__).parent.parent / "deploy"
    table = json.loads((deploy / "dynamodb" / "files-table.json").read_text())["Resources"]["FilesTable"]["Properties"]
    assert table["TableName"] == "bookmark-files" and table["DeletionProtectionEnabled"] is True
    for key in ("AttributeDefinitions", "KeySchema", "BillingMode"):
        assert table[key] == TABLE_SPEC[key]
    arn = "arn:aws:dynamodb:us-east-1:579432667635:table/bookmark-files"

    def rule(policy, sid):
        return next(s for s in json.loads((deploy / "iam" / policy).read_text())["Statement"] if s["Sid"] == sid)

    assert rule("ingest-api-policy.json", "KeepTheRowsOfUploadedFiles")["Resource"] == [arn]
    assert set(rule("ingest-api-policy.json", "KeepTheRowsOfUploadedFiles")["Action"]) == {"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:Query"}
    assert rule("ingest-api-policy.json", "QueueTheRemovalOfUploadedFiles")["Resource"] == "arn:aws:sqs:us-east-1:579432667635:bookmark-file-jobs"
    assert rule("file-worker-policy.json", "UpdateTheRowsOfUploadedFiles")["Resource"] == [arn]
    assert set(rule("file-worker-policy.json", "UpdateTheRowsOfUploadedFiles")["Action"]) == {"dynamodb:UpdateItem", "dynamodb:DeleteItem"}  # it cannot read or create rows
    assert set(rule("url-worker-policy.json", "DeleteTheRowsOfUploadedFilesOfADeletedTenant")["Action"]) == {"dynamodb:DeleteItem", "dynamodb:Query", "dynamodb:BatchWriteItem"}
    (read,) = json.loads((deploy / "iam" / "query-service-files-policy.json").read_text())["Statement"]
    assert read["Resource"] == [arn] and read["Action"] == ["dynamodb:Query"]  # the query service only reads

    def env(name):
        return {e["name"]: e["value"] for e in json.loads((deploy / f"{name}.json").read_text())["containerDefinitions"][0]["environment"]}

    for name in ("ingest-api", "file-worker", "url-worker", "query-service"):
        assert env(name)["INDEXER_FILES_TABLE"] == "bookmark-files"
    assert env("ingest-api")["INDEXER_FILES_QUEUE_URL"].endswith("/bookmark-file-jobs") and env("ingest-api")["INDEXER_CORS_ORIGINS"].split(",") == [WEB, "https://www.bookmarkqa.com"]  # this Mac and the public site (11.283)
