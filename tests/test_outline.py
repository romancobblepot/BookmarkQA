"""The outline (crawler_architecture.md 11.194): PUT /bookmarks/outline stores folders and bookmark names, GET /outline marks each as ready or not."""
import json
import threading

import httpx
import pytest

from indexer import ingest, ingest_service, outline, service

TENANT = "t_0123456789abcdef"
OTHER = "t_fedcba9876543210"
TOKENS = {"good": TENANT, "other": OTHER}


def mark(name="Reading", folders=(), bookmarks=()):
    return {"name": name, "folders": list(folders), "bookmarks": [{"title": t, "url": u} for t, u in bookmarks]}


GOOD = {"folders": [mark("Bookmarks bar", [mark("Wiki", bookmarks=[("Bloom filter", "https://en.wikipedia.org/wiki/Bloom_filter")])], [("Home", "https://a.example/")])]}


class FakeClient:
    """S3 as the code uses it: put_object, get_object, delete_objects."""

    def __init__(self):
        self.files, self.puts = {}, []

    def put_object(self, Bucket, Key, Body, ContentType, ServerSideEncryption):
        self.puts.append({"Bucket": Bucket, "Key": Key, "ContentType": ContentType, "sse": ServerSideEncryption})
        self.files[Key] = Body

    def get_object(self, Bucket, Key):
        if Key not in self.files:
            error = Exception("NoSuchKey")
            error.response = {"Error": {"Code": "NoSuchKey"}}
            raise error
        data = self.files[Key]
        return {"Body": type("Body", (), {"read": lambda self: data})()}

    def delete_objects(self, Bucket, Delete):
        for item in Delete["Objects"]:
            self.files.pop(item["Key"], None)


def serve(server):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}"


@pytest.fixture
def ingest_api():
    client = FakeClient()
    server = ingest_service.make_server(port=0, authenticate=TOKENS.get, outline=outline.Outlines(client, "bucket").put, cors_origins=())
    base = serve(server)
    yield base, client
    server.shutdown()


def put(base, body, token="good", raw=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return httpx.put(base + "/bookmarks/outline", headers=headers, content=raw if raw is not None else json.dumps(body))


def test_a_good_outline_is_stored_under_the_tokens_tenant_only_and_the_reply_has_counts_only(ingest_api):
    base, client = ingest_api
    reply = put(base, GOOD)
    assert reply.status_code == 200 and reply.json() == {"bookmarks": 2, "folders": 2}
    assert list(client.files) == [f"outline/{TENANT}.json"] and client.puts[0]["sse"] == "AES256"
    stored = json.loads(client.files[f"outline/{TENANT}.json"])
    assert stored["folders"] == GOOD["folders"] and stored["updated"].endswith("Z")
    put(base, {"folders": []}, token="other")
    assert sorted(client.files) == sorted([f"outline/{OTHER}.json", f"outline/{TENANT}.json"])


def test_it_needs_a_token_and_a_known_path(ingest_api):
    base, client = ingest_api
    assert put(base, GOOD, token=None).status_code == 401 and put(base, GOOD, token="nope").status_code == 401
    assert httpx.put(base + "/bookmarks", headers={"Authorization": "Bearer good"}, content="{}").status_code == 404
    assert httpx.post(base + "/bookmarks/outline", headers={"Authorization": "Bearer good"}, content="{}").status_code == 404
    assert client.files == {}


def test_a_refused_outline_says_why_without_repeating_the_text_and_stores_nothing(ingest_api):
    base, client = ingest_api
    secret = "very-private-title"
    extra = mark(bookmarks=[(secret, "https://a.example/")])
    extra["bookmarks"][0]["extra"] = 1
    cases = {
        "not json": {"raw": "{"},
        "extra key": {"body": {"folders": [], "x": 1}},
        "folder with extra key": {"body": {"folders": [{"name": "a", "oops": 1}]}},
        "bookmark with extra key": {"body": {"folders": [extra]}},
        "bad address": {"body": {"folders": [mark(bookmarks=[(secret, "javascript:alert(1)")])]}},
        "address with credentials": {"body": {"folders": [mark(bookmarks=[(secret, "https://u:p@a.example/")])]}},
        "title too long": {"body": {"folders": [mark(bookmarks=[(secret * 100, "https://a.example/")])]}},
        "name not text": {"body": {"folders": [{"name": 5}]}},
        "too deep": {"body": {"folders": [json.loads('{"name":"x","folders":[' * 21 + "{}" + "]}" * 21)]}},
    }
    for name, case in cases.items():
        reply = put(base, case.get("body"), raw=case.get("raw"))
        assert reply.status_code == 400, name
        assert secret not in reply.text, name
    assert client.files == {}


def test_counts_and_size_are_capped(monkeypatch, ingest_api):
    base, client = ingest_api
    monkeypatch.setattr(outline, "MAX_BOOKMARKS", 3)
    monkeypatch.setattr(outline, "MAX_FOLDERS", 2)
    many = {"folders": [mark(bookmarks=[(f"t{n}", f"https://a.example/{n}") for n in range(4)])]}
    assert put(base, many).status_code == 400
    assert put(base, {"folders": [mark(), mark(), mark()]}).status_code == 400
    assert httpx.put(base + "/bookmarks/outline", headers={"Authorization": "Bearer good"}, content=b"x" * (outline.MAX_BYTES + 1)).status_code == 413
    assert client.files == {}


def test_control_characters_in_names_become_spaces_and_text_is_kept_as_typed():
    client = FakeClient()
    outline.Outlines(client, "b").put(TENANT, {"folders": [mark("Re\nad\x00ing 📚 «é» <b>", bookmarks=[("a\tb **bold** [x](y)", "https://a.example/")])]})
    stored = json.loads(client.files[f"outline/{TENANT}.json"])
    assert stored["folders"][0]["name"] == "Re ad ing 📚 «é» <b>" and stored["folders"][0]["bookmarks"][0]["title"] == "a b **bold** [x](y)"


def test_a_storage_failure_is_a_plain_500():
    class Broken(FakeClient):
        def put_object(self, **_):
            raise RuntimeError("secret detail")

    server = ingest_service.make_server(port=0, authenticate=TOKENS.get, outline=outline.Outlines(Broken(), "b").put, cors_origins=())
    try:
        reply = put(serve(server), GOOD)
    finally:
        server.shutdown()
    assert reply.status_code == 500 and "secret" not in reply.text


def test_without_the_store_there_is_no_route():
    server = ingest_service.make_server(port=0, authenticate=TOKENS.get, cors_origins=())
    try:
        assert put(serve(server), GOOD).status_code == 404
    finally:
        server.shutdown()


def test_view_marks_ready_not_ready_and_unknown_with_the_same_address_cleaning_as_the_index():
    stored = {"updated": "2026-12-24T10:00:00Z", "folders": [mark("A", bookmarks=[("one", "https://a.example/x?utm_source=z"), ("two", "https://b.example/"), ("three", "https://c.example/")])]}
    listing = {"urls": ["https://a.example/x", "https://b.example/"], "truncated": False}
    marks = [item["ready"] for item in outline.view(stored, listing)["folders"][0]["bookmarks"]]
    assert marks == [True, True, False]
    assert [item["ready"] for item in outline.view(stored, {**listing, "truncated": True})["folders"][0]["bookmarks"]] == [True, True, None]
    assert [item["ready"] for item in outline.view(stored, None)["folders"][0]["bookmarks"]] == [None, None, None]
    assert outline.view(None, listing) == {"updated": None, "truncated": False, "folders": None}
    assert outline.view(stored, listing)["folders"][0]["bookmarks"][0]["url"] == "https://a.example/x?utm_source=z"  # the address is shown as bookmarked


def test_reader_survives_the_index_failing_and_reads_only_the_callers_file():
    client = FakeClient()
    outlines = outline.Outlines(client, "b")
    outlines.put(TENANT, GOOD)
    outlines.put(OTHER, {"folders": [mark("Other's folder")]})

    def broken(_tenant):
        raise SystemExit("index is down")

    shown = outline.reader(outlines, broken)(TENANT)
    assert shown["folders"][0]["name"] == "Bookmarks bar" and shown["folders"][0]["bookmarks"][0]["ready"] is None
    assert outline.reader(outlines, lambda t: {"urls": [], "truncated": False})("t_0000000000000000") == {"updated": None, "truncated": False, "folders": None}
    assert outline.reader(None, None) is None


def test_get_outline_needs_a_token_and_returns_the_view():
    client = FakeClient()
    outlines = outline.Outlines(client, "b")
    outlines.put(TENANT, GOOD)
    pages = lambda tenant: {"urls": ["https://a.example/"], "truncated": False}  # noqa: E731
    server = service.make_server(lambda question, tenant: {"answer": "", "sources": []}, port=0, authenticate=TOKENS.get, cors_origins=(),
                                 outline=outline.reader(outlines, pages))
    base = serve(server)
    try:
        assert httpx.get(base + "/outline").status_code == 401
        shown = httpx.get(base + "/outline", headers={"Authorization": "Bearer good"}).json()
        assert [item["ready"] for item in shown["folders"][0]["bookmarks"]] == [True] and shown["folders"][0]["folders"][0]["bookmarks"][0]["ready"] is False
        assert httpx.get(base + "/outline", headers={"Authorization": "Bearer other"}).json()["folders"] is None
    finally:
        server.shutdown()
    bare = service.make_server(lambda question, tenant: {}, port=0, authenticate=TOKENS.get, cors_origins=())
    try:
        assert httpx.get(serve(bare) + "/outline", headers={"Authorization": "Bearer good"}).status_code == 404
    finally:
        bare.shutdown()


def test_deleting_a_tenant_removes_its_outline_and_no_other():
    class Index:
        def for_namespace(self, namespace):
            return type("Store", (), {"delete_namespace": lambda self: True, "count": lambda self: 0})()

    class S3(FakeClient):
        def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):
            return {"Contents": []}

    s3 = S3()
    outline.Outlines(s3, "b").put(TENANT, GOOD)
    outline.Outlines(s3, "b").put(OTHER, GOOD)
    ingest.delete_tenant_data(TENANT, index=Index(), s3=s3, bucket="b")
    assert list(s3.files) == [f"outline/{OTHER}.json"]
    ingest.delete_tenant_data(TENANT, index=Index(), s3=s3, bucket="b")  # a repeat is safe
    assert list(s3.files) == [f"outline/{OTHER}.json"]


def test_a_missing_file_is_told_from_a_real_failure():
    class Denied(FakeClient):
        def get_object(self, Bucket, Key):
            error = Exception("denied")
            error.response = {"Error": {"Code": "AccessDenied"}}
            raise error

    assert outline.Outlines(FakeClient(), "b").get(TENANT) is None
    with pytest.raises(Exception, match="denied"):
        outline.Outlines(Denied(), "b").get(TENANT)
    with pytest.raises(ValueError):
        outline.key("../x")


def test_the_ingestion_api_and_the_tenant_delete_import_without_httpx_which_their_images_do_not_have():
    import subprocess
    import sys

    code = "import sys; sys.modules['httpx'] = None; import indexer.outline, indexer.ingest_service; print('ok')"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={**__import__('os').environ, "PYTHONPATH": "src"})
    assert done.stdout.strip() == "ok", done.stderr[-400:]
