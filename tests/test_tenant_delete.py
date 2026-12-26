"""Deleting everything a tenant has (crawler_architecture.md 11.166, 11.167)."""
import json
from datetime import datetime, timezone

import httpx
import pytest

from indexer import cache as cache_module
from indexer import ingest, jobs, urljob
from indexer.cache import ResponseCache
from indexer.config import DELETE_CONFIRMATION
from indexer.ingest_service import make_server
from indexer.pinecone_store import PineconeStore

TENANT, OTHER = "t_0123456789abcdef", "t_fedcba9876543210"


class FakeRedis:
    """Enough of Redis for the cache: strings, incr, delete and scan_iter with a glob."""

    def __init__(self, keys=None):
        self.data = dict(keys or {})

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, ex=None):
        self.data[key] = value
        return True

    def incr(self, key):
        self.data[key] = str(int(self.data.get(key, 0)) + 1)
        return int(self.data[key])

    def delete(self, key):
        return 1 if self.data.pop(key, None) is not None else 0

    def scan_iter(self, match=None, count=None):
        import fnmatch

        return iter([key for key in list(self.data) if fnmatch.fnmatchcase(key, match.replace("[", "[[]"))])


def make_cache(redis):
    return ResponseCache(lambda: redis, version="v")


def test_forgetting_a_tenant_clears_its_keys_and_nobody_elses_and_keeps_the_note():
    redis = FakeRedis({
        f"rag:{TENANT}:3:v:aaa": "answer", f"rag:{{{TENANT}}}:page:abc": "4", f"rag:{{{TENANT}}}:gone:abc": "9", "rag:pages:" + TENANT: "3",
        f"rag:{OTHER}:1:v:bbb": "other answer", f"rag:{{{OTHER}}}:page:abc": "1", "rag:pages:" + OTHER: "1"})
    cache = make_cache(redis)
    assert cache.tenant_deleted(TENANT, 1000) is True
    assert cache.forget_tenant(TENANT) == 3
    assert not [key for key in redis.data if key.startswith((f"rag:{TENANT}:", f"rag:{{{TENANT}}}:"))]
    assert redis.data["rag:pages:" + TENANT] == "4", "the page version is raised, so no old answer is found again"
    assert cache.tenant_deleted_at(TENANT) == 1000, "the note survives the sweep"
    assert redis.data[f"rag:{OTHER}:1:v:bbb"] == "other answer" and redis.data["rag:pages:" + OTHER] == "1" and f"rag:{{{OTHER}}}:page:abc" in redis.data


def test_a_cached_answer_made_before_the_deletion_is_not_found_afterwards():
    redis = FakeRedis()
    cache = make_cache(redis)
    key = cache.key(TENANT, "what is x?")
    cache.set(key, {"answer": "old", "sources": [], "pages": {"abc": "0"}})
    cache.forget_tenant(TENANT)
    assert cache.key(TENANT, "what is x?") != key
    assert cache.get_fresh(TENANT, cache.key(TENANT, "what is x?")) is None


def test_forgetting_fails_loudly_when_redis_is_down_and_a_tenant_id_must_be_valid():
    def broken():
        raise ConnectionError("down")

    with pytest.raises(RuntimeError):
        ResponseCache(broken, version="v").forget_tenant(TENANT)
    with pytest.raises(ValueError):
        make_cache(FakeRedis()).forget_tenant("../x")
    with pytest.raises(ValueError):
        make_cache(FakeRedis()).tenant_deleted("nope", 1)


class FakeStore:
    def __init__(self, left):
        self.left, self.deletes = list(left), 0  # `left`: what a count finds after each delete, in turn; 0 once it runs out

    def delete_namespace(self):
        self.deletes += 1
        return self.deletes == 1

    def count(self):
        return self.left.pop(0) if self.left else 0


class FakeIndex:
    def __init__(self, left=()):
        self.store, self.asked = FakeStore(left), []

    def for_namespace(self, namespace):
        self.asked.append(namespace)
        return self.store


class FakeChats:
    def __init__(self):
        self.tenants = []

    def delete_tenant(self, tenant):
        self.tenants.append(tenant)
        return 7


class FakeS3:
    def __init__(self, keys):
        self.keys, self.deleted, self.listing = list(keys), [], list(keys)  # a listing is a snapshot: deleting while paging does not move the pages

    def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):
        found = [key for key in self.listing if key.startswith(Prefix)]
        if ContinuationToken is None and len(found) > 2:  # two pages
            return {"Contents": [{"Key": key} for key in found[:2]], "NextContinuationToken": "more"}
        return {"Contents": [{"Key": key} for key in (found[2:] if ContinuationToken else found)]}

    def delete_objects(self, Bucket, Delete):
        self.deleted += [item["Key"] for item in Delete["Objects"]]
        self.keys = [key for key in self.keys if key not in self.deleted]


def test_deleting_a_tenant_clears_staged_files_pages_chats_and_cache_and_touches_no_other_tenant():
    redis, index, chats = FakeRedis({f"rag:{TENANT}:1:v:a": "x", f"rag:{OTHER}:1:v:a": "y"}), FakeIndex(), FakeChats()
    s3 = FakeS3([f"staging/{TENANT}/{n}.pdf" for n in "abc"] + [f"staging/{OTHER}/d.pdf"])
    result = ingest.delete_tenant_data(TENANT, index=index, cache=make_cache(redis), chats=chats, s3=s3, bucket="b", sent_ms=5000)
    assert result == {"status": "deleted", "namespace": True, "files": 3, "chat_items": 7, "cache_keys": 1}
    assert index.asked == [TENANT] and chats.tenants == [TENANT] and s3.keys == [f"staging/{OTHER}/d.pdf"]
    assert f"rag:{OTHER}:1:v:a" in redis.data and redis.data[f"rag:gone-tenant:{TENANT}"] == "5000"


def test_a_repeat_is_safe_and_a_chunk_written_late_is_deleted_again_and_a_stubborn_one_fails_the_job():
    again = ingest.delete_tenant_data(TENANT, index=FakeIndex(), cache=make_cache(FakeRedis()))
    assert again["status"] == "deleted"
    late = FakeIndex(left=[4, 0])  # 4 chunks are there after the first delete, none after the second
    assert ingest.delete_tenant_data(TENANT, index=late, cache=make_cache(FakeRedis()))["status"] == "deleted" and late.store.deletes == 2
    with pytest.raises(RuntimeError, match="still there"):
        ingest.delete_tenant_data(TENANT, index=FakeIndex(left=[3, 3, 3, 3, 3]), cache=make_cache(FakeRedis()), repairs=2)


def test_a_cache_that_cannot_be_told_stops_the_deletion_before_anything_changes():
    class Silent:
        def tenant_deleted(self, tenant, at):
            return False

    index, chats = FakeIndex(), FakeChats()
    with pytest.raises(RuntimeError, match="deletion note"):
        ingest.delete_tenant_data(TENANT, index=index, cache=Silent(), chats=chats)
    assert index.asked == [] and chats.tenants == []
    with pytest.raises(ValueError):
        ingest.delete_tenant_data("../etc", index=index)


def test_index_jobs_sent_before_the_deletion_are_dropped_and_later_ones_are_not():
    redis = FakeRedis()
    cache = make_cache(redis)
    cache.tenant_deleted(TENANT, 10_000)
    assert urljob.removed_after_sent({"tenant_id": TENANT, "url": "https://a.example/", "sent_ms": 9_999}, cache) is True
    assert urljob.removed_after_sent({"tenant_id": TENANT, "url": "https://a.example/", "sent_ms": 10_001}, cache) is False
    assert urljob.removed_after_sent({"tenant_id": OTHER, "url": "https://a.example/", "sent_ms": 9_999}, cache) is False


def test_a_staged_file_uploaded_before_the_deletion_is_dropped_not_indexed():
    deleted_at = 1_700_000_000_000
    redis = FakeRedis()
    cache = make_cache(redis)
    cache.tenant_deleted(TENANT, deleted_at)

    class S3:
        def __init__(self, when):
            self.when, self.removed = when, []

        def get_object(self, Bucket, Key):
            return {"Body": None, "LastModified": datetime.fromtimestamp(self.when / 1000, timezone.utc)}

        def delete_object(self, Bucket, Key):
            self.removed.append(Key)

    old = S3(deleted_at - 5000)
    result = ingest.run_file_job(TENANT, "a" * 32, s3=old, bucket="b", index=None, embedder=None, chunker=None, cache=cache)
    assert result["status"] == "removed" and old.removed == [f"staging/{TENANT}/{'a' * 32}.pdf"]


def test_the_job_message_is_one_of_three_kinds_and_only_one():
    body = {"job_id": "j", "tenant_id": TENANT, "sent_ms": 1}
    assert urljob.parse_job(json.dumps({**body, "delete_tenant": True}))["delete_tenant"] is True
    for bad in ({**body, "delete_tenant": True, "url": "https://a.example/"}, {**body, "delete_tenant": False}, {**body, "delete_tenant": "yes"}, body):
        with pytest.raises(urljob.BadUrlMessage):
            urljob.parse_job(json.dumps(bad))


def test_the_url_handler_runs_the_delete_job_and_logs_only_counts():
    redis, index, chats = FakeRedis(), FakeIndex(), FakeChats()
    handle = urljob.url_handler(index=index, embedder=None, chunker=None, cache=make_cache(redis), chats=chats, s3=FakeS3([]), bucket="b")
    log = handle(json.dumps({"job_id": "j" * 8, "tenant_id": TENANT, "sent_ms": 123, "delete_tenant": True}))
    assert log[0]["status"] == "deleted" and log[0]["chat_items"] == 7 and log[0]["tenant"] == TENANT
    assert set(log[0]) <= {"tenant", "job", "seconds", "status", "namespace", "files", "chat_items", "cache_keys"}
    assert redis.data[f"rag:gone-tenant:{TENANT}"] == "123"


class FakeSqs:
    def __init__(self):
        self.sent = []

    def send_message_batch(self, QueueUrl, Entries):
        self.sent += [json.loads(entry["MessageBody"]) for entry in Entries]
        return {}


def test_the_api_queues_one_delete_job_with_the_tenant_from_the_token():
    sqs = FakeSqs()
    queue = jobs.Jobs(sqs, "q")
    job_id = queue.delete_tenant(TENANT)
    assert sqs.sent == [{"job_id": job_id, "tenant_id": TENANT, "sent_ms": sqs.sent[0]["sent_ms"], "delete_tenant": True}]
    with pytest.raises(ValueError):
        queue.delete_tenant("../x")


def serve(delete_account):
    import threading

    server = make_server(None, lambda *_: [], port=0, authenticate=lambda token: TENANT if token == "good" else None, delete_account=delete_account, cors_origins=())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def post(server, body, token="good", path="/account/delete"):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return httpx.post(f"http://127.0.0.1:{server.server_address[1]}{path}", content=body if isinstance(body, bytes) else json.dumps(body), headers=headers)


def test_the_delete_route_needs_the_exact_confirmation_a_token_and_queues_for_that_tenant_only():
    calls = []
    server = serve(lambda tenant, login_deleted=False: calls.append((tenant, login_deleted)) or "jobid")
    try:
        assert post(server, {"confirm": DELETE_CONFIRMATION}, token=None).status_code == 401
        assert post(server, {"confirm": DELETE_CONFIRMATION}, token="bad").status_code == 401
        for wrong in ({}, {"confirm": "yes"}, {"confirm": DELETE_CONFIRMATION, "tenant_id": OTHER}, {"confirm": DELETE_CONFIRMATION.upper()}, [DELETE_CONFIRMATION]):
            assert post(server, wrong).status_code == 400
        assert post(server, b"not json").status_code == 400
        assert post(server, b"x" * 2000).status_code == 413
        assert calls == []
        ok = post(server, {"confirm": DELETE_CONFIRMATION})
        assert ok.status_code == 202 and ok.json() == {"status": "queued", "id": "jobid", "login": "none"} and calls == [(TENANT, False)]  # no login deleter: a local-token tenant
    finally:
        server.shutdown()


def test_without_a_queue_there_is_no_delete_route_and_a_failing_queue_is_a_plain_500():
    server = serve(None)
    try:
        assert post(server, {"confirm": DELETE_CONFIRMATION}).status_code == 404
    finally:
        server.shutdown()

    def broken(tenant, login_deleted=False):
        raise RuntimeError("secret detail")

    server = serve(broken)
    try:
        reply = post(server, {"confirm": DELETE_CONFIRMATION})
        assert reply.status_code == 500 and "secret" not in reply.text
    finally:
        server.shutdown()


def test_the_namespace_delete_is_a_delete_call_that_a_repeat_survives(monkeypatch):
    monkeypatch.setenv("PINECONE_API_KEY", "k")
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        return httpx.Response(404 if len(seen) > 1 else 200, json={})

    store = PineconeStore(client=httpx.Client(transport=httpx.MockTransport(handler))).for_namespace(TENANT)
    store._cache["host"] = "index.example"
    assert store.delete_namespace() is True and store.delete_namespace() is False
    assert seen == [("DELETE", f"/namespaces/{TENANT}")] * 2
    with pytest.raises(ValueError):
        PineconeStore(client=httpx.Client()).delete_namespace()
