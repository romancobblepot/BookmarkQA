"""Removing an indexed bookmark in the web app (crawler_architecture.md 11.202): the memory of it (a `removed` row), the job the url-worker gets, the ingestion API's
new field, the outline states and the list of removed addresses that `GET /pages` gives the extension."""
import json
import threading
import urllib.error
import urllib.request

import pytest

from indexer import ingest_service, jobs, outline, service, tenants, urljob
from indexer.page_status import PageStatus, Recorder, page_key
from test_indexer import FakeCacheBumps, FakeChunker, FakePineconeIndex, FakeSQS, FakeVectors, index_page_at
from test_page_status import OTHER, TENANT, URL, table  # noqa: F401  (the fixture: a moto table with the page status schema)

UPLOAD = "upload://" + "a" * 32
PAGE2 = "https://b.example/two"


def removal(url=URL, **extra):
    return json.dumps({"job_id": "b" * 32, "tenant_id": TENANT, "sent_ms": 5000, "remove_url": url, **extra})


# ---- the rows ----

def test_removed_rows_hold_no_address_and_are_read_back_with_their_state(table):
    store, client = table
    store.removed(TENANT, [URL, PAGE2])
    rows = store.read(TENANT)
    assert rows == {page_key(URL): {"state": "removed", "reason": "removed in the web app", "tries": 0}, page_key(PAGE2): {"state": "removed", "reason": "removed in the web app", "tries": 0}}
    stored = client.scan(TableName="bookmark-page-status")["Items"]
    assert "a.example" not in json.dumps(stored) and "b.example" not in json.dumps(stored)
    assert store.read(OTHER) == {}  # another tenant has none


def test_clearing_keeps_a_removed_row_only_when_asked_to_and_always_deletes_the_others(table):
    store, _ = table
    store.removed(TENANT, [URL])
    store.clear(TENANT, URL, keep_removed=True)
    assert page_key(URL) in store.read(TENANT)
    store.retrying(TENANT, PAGE2, "could not connect to the site", 1)
    store.clear(TENANT, PAGE2, keep_removed=True)
    assert page_key(PAGE2) not in store.read(TENANT)  # a retry row goes either way
    store.clear(TENANT, "https://nothing.example/", keep_removed=True)  # no row at all: no error
    store.clear(TENANT, URL)
    assert store.read(TENANT) == {}  # the plain clear (the extension's removal) deletes it too


def test_a_job_that_finds_the_page_already_removed_does_not_erase_the_removal_but_an_indexing_does(table):
    store, _ = table
    recorder = Recorder(store, lambda **f: None)
    store.removed(TENANT, [URL])
    recorder.result(json.dumps({"tenant_id": TENANT, "url": URL}), [{"status": "removed", "reason": "the page was removed after this job was queued"}], 1)
    assert store.read(TENANT)[page_key(URL)]["state"] == "removed"
    recorder.result(json.dumps({"tenant_id": TENANT, "url": URL}), [{"status": "indexed"}], 1)  # a job sent after the removal: the page is back (bookmarked again)
    assert store.read(TENANT) == {}


# ---- the job the web app causes ----

def test_remove_with_keep_removed_writes_the_rows_first_and_flags_only_the_pages(table):
    store, _ = table
    sqs = FakeSQS()
    queue = jobs.Jobs(sqs, "urls", files_queue_url="files", status=store)
    ids = queue.remove(TENANT, [URL, UPLOAD, PAGE2, URL], keep_removed=True)
    assert len(ids) == 3
    sent = {entry_url: [json.loads(e["MessageBody"]) for e in entries] for entry_url, entries in sqs.batches}
    assert [m["remove_url"] for m in sent["urls"]] == [URL, PAGE2] and all(m["keep_removed"] is True for m in sent["urls"])
    assert [set(m) for m in sent["files"]] == [{"job_id", "tenant_id", "sent_ms", "remove_url"}]  # an upload is not a bookmark
    assert set(store.read(TENANT)) == {page_key(URL), page_key(PAGE2)}


def test_remove_without_the_flag_writes_no_row_and_sends_no_flag(table):
    store, _ = table
    sqs = FakeSQS()
    jobs.Jobs(sqs, "urls", status=store).remove(TENANT, [URL])
    assert store.read(TENANT) == {} and "keep_removed" not in sqs.messages()[0]


def test_remove_with_the_flag_but_no_status_table_is_an_error_and_sends_nothing():
    sqs = FakeSQS()
    with pytest.raises(RuntimeError):
        jobs.Jobs(sqs, "urls").remove(TENANT, [URL], keep_removed=True)
    assert sqs.batches == []


def test_a_row_that_cannot_be_written_stops_the_removal_before_anything_is_queued():
    class Down:
        def removed(self, *args):
            raise RuntimeError("dynamodb down")

    sqs = FakeSQS()
    with pytest.raises(RuntimeError):
        jobs.Jobs(sqs, "urls", status=Down()).remove(TENANT, [URL], keep_removed=True)
    assert sqs.batches == []


def test_a_queue_that_fails_takes_the_memory_back(table):
    store, _ = table
    with pytest.raises(RuntimeError):
        jobs.Jobs(FakeSQS(fail_batch=0), "urls", status=store).remove(TENANT, [URL, PAGE2], keep_removed=True)
    assert store.read(TENANT) == {}  # the list must not say "being removed" for ever, and the extension must not skip the pages


def test_the_flag_is_checked_by_the_url_worker_s_message_reader():
    assert urljob.parse_job(removal(keep_removed=True))["keep_removed"] is True
    for bad in (removal(keep_removed=False), removal(keep_removed="yes"), removal(keep_removed=1),
                json.dumps({"job_id": "x", "tenant_id": TENANT, "url": URL, "keep_removed": True}),
                json.dumps({"job_id": "x", "tenant_id": TENANT, "delete_tenant": True, "keep_removed": True})):
        with pytest.raises(urljob.BadUrlMessage):
            urljob.parse_job(bad)


def test_the_url_worker_keeps_the_removed_row_for_a_web_removal_and_deletes_it_for_the_extension_s(table, monkeypatch):
    store, _ = table
    monkeypatch.setattr(urljob, "VERIFY_SETTLE_SECONDS", 0.0)
    index, vectors = FakePineconeIndex(), FakeVectors()
    index_page_at(index, URL, vectors, tenant=TENANT)
    handle = urljob.url_handler(index=index, embedder=vectors, chunker=FakeChunker(), cache=FakeCacheBumps(), status=store)
    handle(removal(keep_removed=True))  # even if the API's row was lost, the worker writes it
    assert store.read(TENANT)[page_key(URL)]["state"] == "removed" and not [d for d in index.namespaces.get(TENANT, {}).values() if d["url"] == URL]
    handle(removal())  # the bookmark was deleted in the browser: the extension's removal, no flag
    assert store.read(TENANT) == {}


# ---- the ingestion API ----

def serve(make, **kw):
    server = make(port=0, **kw)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def post(base, token, body):
    request = urllib.request.Request(base + "/bookmarks/remove", data=json.dumps(body).encode(), method="POST", headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def test_post_bookmarks_remove_takes_keep_removed_only_as_true_and_nothing_else(tmp_path, table):
    store, _ = table
    path = tmp_path / "tenants.json"
    tenant, token = tenants.create("alice", path)
    sqs = FakeSQS()
    queue = jobs.Jobs(sqs, "urls", status=store)
    server, base = serve(ingest_service.make_server, enqueue=queue, remove=queue.remove, tenants_file=path)
    try:
        status, reply = post(base, token, {"urls": [URL], "keep_removed": True})
        assert status == 202 and reply["queued"] == 1 and sqs.messages()[0]["keep_removed"] is True and set(store.read(tenant)) == {page_key(URL)}
        sqs.batches.clear()
        status, _ = post(base, token, {"urls": [PAGE2]})  # the extension's request: as before
        assert status == 202 and "keep_removed" not in sqs.messages()[0] and page_key(PAGE2) not in store.read(tenant)
        sqs.batches.clear()
        for bad in ({"urls": [URL], "keep_removed": False}, {"urls": [URL], "keep_removed": "yes"}, {"urls": [URL], "keep_removed": 1}, {"urls": [URL], "keep_removed": True, "x": 1},
                    {"keep_removed": True}):
            assert post(base, token, bad)[0] == 400, bad
        assert sqs.batches == [] and post(base, "wrong", {"urls": [URL], "keep_removed": True})[0] == 401
    finally:
        server.shutdown()


def test_post_bookmarks_remove_with_keep_removed_and_no_status_table_is_a_500_that_says_nothing(tmp_path):
    path = tmp_path / "tenants.json"
    _, token = tenants.create("alice", path)
    queue = jobs.Jobs(FakeSQS(), "urls")
    server, base = serve(ingest_service.make_server, enqueue=queue, remove=queue.remove, tenants_file=path)
    try:
        assert post(base, token, {"urls": [URL], "keep_removed": True}) == (500, {"error": "internal error"})
    finally:
        server.shutdown()


# ---- what the web app and the extension read ----

STORED = {"updated": "2026-12-26T10:00:00Z", "folders": [{"name": "Reading", "folders": [{"name": "Deep", "folders": [], "bookmarks": [{"title": "Two", "url": PAGE2 + "?utm_source=x"}]}],
                                                         "bookmarks": [{"title": "One", "url": URL}, {"title": "Other", "url": "https://c.example/other"}]}]}


def test_the_outline_view_shows_removed_and_removing(table):
    rows = {page_key(URL): {"state": "removed", "reason": "removed in the web app", "tries": 0}, page_key(PAGE2): {"state": "removed", "reason": "removed in the web app", "tries": 0}}
    listing = {"urls": [PAGE2, "https://c.example/other"], "truncated": False}  # PAGE2 is still in the index: the worker has not run yet
    shown = outline.view(STORED, listing, rows)
    got = {b["url"]: (b["ready"], b["state"]) for node in shown["folders"] for b in node["bookmarks"] + [x for f in node["folders"] for x in f["bookmarks"]]}
    assert got[URL] == (False, "removed") and got[PAGE2 + "?utm_source=x"] == (True, "removing") and got["https://c.example/other"] == (True, "indexed")


def test_the_removed_addresses_are_the_outline_s_bookmarks_with_a_removed_row_cleaned_and_nothing_else(table):
    store, _ = table

    class Outlines:
        def get(self, tenant_id):
            return STORED if tenant_id == TENANT else None

    read = outline.removed_reader(Outlines(), store.read)
    assert read(TENANT) == []
    store.removed(TENANT, [URL, PAGE2, "https://not-in-the-outline.example/"])
    store.retrying(TENANT, "https://c.example/other", "could not connect to the site", 1)
    assert read(TENANT) == [URL, PAGE2]  # PAGE2 as the index stores it (utm_ removed); the retry row and the address that is not in the outline are not listed
    assert read(OTHER) == []
    assert outline.removed_reader(None, store.read) is None and outline.removed_reader(Outlines(), None) is None


def test_the_removed_list_fails_instead_of_hiding_a_removal(table):
    store, _ = table
    store.removed(TENANT, [URL])

    class Broken:
        def get(self, tenant_id):
            raise RuntimeError("s3 down")

    with pytest.raises(RuntimeError):
        outline.removed_reader(Broken(), store.read)(TENANT)
    with pytest.raises(RuntimeError):
        outline.removed_reader(type("O", (), {"get": lambda self, t: STORED})(), lambda t: (_ for _ in ()).throw(RuntimeError("down")))(TENANT)


def test_get_pages_passes_the_removed_list_through(tmp_path):
    path = tmp_path / "tenants.json"
    _, token = tenants.create("alice", path)
    server, base = serve(service.make_server, answer=lambda question, tenant: {}, tenants_file=path,
                         pages=lambda tenant: {"urls": ["https://c.example/other"], "truncated": False, "removed": [URL]})
    try:
        request = urllib.request.Request(base + "/pages", headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(request, timeout=10) as response:
            assert json.load(response) == {"urls": ["https://c.example/other"], "truncated": False, "removed": [URL]}
    finally:
        server.shutdown()


# ---- the ingestion API's image has no httpx (found live 2026-12-26: the first removal with keep_removed gave a 500) ----

def test_a_removal_with_keep_removed_needs_no_httpx(table):
    """The same steps as the ingestion API, in a process where `httpx` cannot be imported, as in its image. A table of the real kind (moto) is built here and used there
    through a small stand-in client, so that the page key and the write are the real code."""
    import subprocess
    import sys
    from pathlib import Path

    code = """
import sys
sys.modules["httpx"] = None  # `import httpx` now raises ImportError, as in the ingest-api image
from indexer import ingest_service, jobs, outline, page_status, staging, files  # noqa: F401
class Client:
    def __init__(self): self.items = []
    def put_item(self, **kw): self.items.append(kw)
class Queue:
    def send_message_batch(self, **kw): return {}
    def send_message(self, **kw): return {}
client = Client()
queue = jobs.Jobs(Queue(), "urls", status=page_status.PageStatus(client, "bookmark-page-status"))
ids = queue.remove("t_0123456789abcdef", ["https://news.example/a?utm_source=x&id=7"], keep_removed=True)
assert len(ids) == 1 and len(client.items) == 1 and client.items[0]["Item"]["page"]["S"] == page_status.page_key("https://news.example/a?id=7")
assert "httpx" not in {name for name, module in sys.modules.items() if module is not None}
print("ok")
"""
    src = Path(__file__).resolve().parent.parent / "src"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, env={"PYTHONPATH": str(src), "PATH": "/usr/bin:/bin"})
    assert done.returncode == 0 and done.stdout.strip() == "ok", done.stderr[-800:]
