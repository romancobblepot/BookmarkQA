"""Deleting the Cognito login with the account (crawler_architecture.md 11.176)."""
import json
import threading
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from indexer import ingest, jobs, urljob
from indexer.auth import CognitoVerifier, tenant_id_of
from indexer.cache import ResponseCache
from indexer.config import DELETE_CONFIRMATION
from indexer.ingest_service import make_server
from test_tenant_delete import FakeChats, FakeIndex, FakeRedis, FakeS3, make_cache  # the fakes of the data deletion

CLIENT = "test-client-id"
SUB = "11111111-2222-3333-4444-555555555555"
TENANT = tenant_id_of(SUB)


class FakeKeys:
    def __init__(self, public_key):
        self.public_key = public_key

    def get_signing_key_from_jwt(self, token):
        return type("Key", (), {"key": self.public_key})()


PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def token_for(pool_id, username=SUB, sub=SUB, **changes):
    claims = {"sub": sub, "username": username, "iss": f"https://cognito-idp.us-east-1.amazonaws.com/{pool_id}", "client_id": CLIENT, "token_use": "access",
              "exp": int(time.time()) + 600, **changes}
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, PRIVATE, algorithm="RS256", headers={"kid": "k1"})


POOL_ID = "us-east-1_TestPool1"


class UserNotFoundException(Exception):
    """The class boto3's cognito-idp client raises (client.exceptions.UserNotFoundException)."""


class FakeCognito:
    """A user pool with a list of usernames: AdminDeleteUser as the real client answers it (checked live with the second user, 11.176)."""
    exceptions = type("Exceptions", (), {"UserNotFoundException": UserNotFoundException})

    def __init__(self, usernames):
        self.usernames = list(usernames)
        self.asked = []

    def admin_delete_user(self, UserPoolId, Username):
        self.asked.append((UserPoolId, Username))
        if UserPoolId != POOL_ID or Username not in self.usernames:
            raise UserNotFoundException("User does not exist.")
        self.usernames.remove(Username)


@pytest.fixture
def pool():
    """A user pool with one user, and a verifier for it."""
    cognito = FakeCognito([SUB])
    return type("Pool", (), {"id": POOL_ID, "client": cognito, "verifier": CognitoVerifier(POOL_ID, CLIENT, keys=FakeKeys(PRIVATE.public_key()), cognito=cognito)})


def users(pool):
    return list(pool.client.usernames)


def test_the_login_is_deleted_by_the_username_of_a_valid_token_and_a_repeat_counts_as_done(pool):
    assert users(pool) == [SUB]
    assert pool.verifier.delete_login(token_for(pool.id)) == "deleted"
    assert users(pool) == []
    assert pool.verifier.delete_login(token_for(pool.id)) == "gone"  # already gone: done


def test_only_the_tokens_own_user_is_deleted_and_a_bad_token_deletes_nothing(pool):
    pool.client.usernames.append("someone-else")
    with pytest.raises(PermissionError):
        pool.verifier.delete_login(token_for(pool.id, token_use="id"))
    with pytest.raises(PermissionError):
        pool.verifier.delete_login("not a token")
    assert sorted(users(pool)) == sorted([SUB, "someone-else"])
    assert pool.verifier.delete_login(token_for(pool.id)) == "deleted"
    assert users(pool) == ["someone-else"]


def test_without_a_username_claim_the_sub_names_the_user(pool):
    assert pool.verifier.delete_login(token_for(pool.id, username=None)) == "deleted"
    assert users(pool) == []


class Queue:
    """The data-job queue: records what was asked, can fail."""

    def __init__(self, fails=False):
        self.calls, self.fails = [], fails

    def __call__(self, tenant_id, login_deleted=False):
        if self.fails:
            raise RuntimeError("queue down: secret detail")
        self.calls.append((tenant_id, login_deleted))
        return "jobid"


def serve(pool, queue, delete_login="real"):
    deleter = pool.verifier.delete_login if delete_login == "real" else delete_login
    server = make_server(None, lambda *_: [], port=0, authenticate=pool.verifier.tenant_of, delete_account=queue, delete_login=deleter, cors_origins=())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def post(server, token, body=None):
    return httpx.post(f"http://127.0.0.1:{server.server_address[1]}/account/delete", content=json.dumps({"confirm": DELETE_CONFIRMATION} if body is None else body),
                      headers={"Authorization": f"Bearer {token}"})


def test_the_route_queues_the_data_job_then_deletes_the_login_and_says_so(pool):
    queue = Queue()
    server = serve(pool, queue)
    try:
        reply = post(server, token_for(pool.id))
        assert reply.status_code == 202 and reply.json() == {"status": "queued", "id": "jobid", "login": "deleted"}
        assert queue.calls == [(TENANT, True)] and users(pool) == []
    finally:
        server.shutdown()


def test_the_old_confirmation_text_is_refused_and_nothing_changes(pool):
    queue = Queue()
    server = serve(pool, queue)
    try:
        reply = post(server, token_for(pool.id), {"confirm": "delete all my data"})
        assert reply.status_code == 400 and DELETE_CONFIRMATION in reply.text
        assert queue.calls == [] and users(pool) == [SUB]
    finally:
        server.shutdown()


def test_a_queue_that_fails_leaves_the_login_alone(pool):
    server = serve(pool, Queue(fails=True))
    try:
        reply = post(server, token_for(pool.id))
        assert reply.status_code == 500 and "secret" not in reply.text
        assert users(pool) == [SUB]
    finally:
        server.shutdown()


def test_a_login_that_cannot_be_deleted_is_a_502_with_the_data_job_already_queued(pool):
    def refused(token):
        raise RuntimeError("AccessDenied: secret detail")

    queue = Queue()
    server = serve(pool, queue, delete_login=refused)
    try:
        reply = post(server, token_for(pool.id))
        assert reply.status_code == 502 and reply.json()["id"] == "jobid" and "secret" not in reply.text and "try again" in reply.text
        assert queue.calls == [(TENANT, True)]
    finally:
        server.shutdown()


def test_a_tenant_without_a_login_deleter_gets_only_its_data_deleted(pool):
    queue = Queue()
    server = serve(pool, queue, delete_login=None)
    try:
        reply = post(server, token_for(pool.id))
        assert reply.status_code == 202 and reply.json()["login"] == "none"
        assert queue.calls == [(TENANT, False)] and users(pool) == [SUB]
    finally:
        server.shutdown()


class Sqs:
    def __init__(self):
        self.sent = []

    def send_message_batch(self, QueueUrl, Entries):
        self.sent += [json.loads(entry["MessageBody"]) for entry in Entries]
        return {}


def test_the_message_carries_login_deleted_only_when_asked_and_only_with_a_delete_job():
    sqs = Sqs()
    queue = jobs.Jobs(sqs, "q")
    queue.delete_tenant(TENANT)
    queue.delete_tenant(TENANT, login_deleted=True)
    assert "login_deleted" not in sqs.sent[0] and sqs.sent[1]["login_deleted"] is True
    assert urljob.parse_job(json.dumps(sqs.sent[1]))["login_deleted"] is True
    for bad in ({**sqs.sent[1], "login_deleted": "yes"}, {**sqs.sent[1], "login_deleted": False},
                {"tenant_id": TENANT, "url": "https://a.example/", "login_deleted": True}):
        with pytest.raises(urljob.BadUrlMessage):
            urljob.parse_job(json.dumps(bad))


def test_the_worker_leaves_the_login_note_only_when_told_and_late_index_jobs_are_then_dropped_whatever_their_time():
    redis = FakeRedis()
    cache = make_cache(redis)
    ingest.delete_tenant_data(TENANT, index=FakeIndex(), cache=cache, sent_ms=10_000)  # a data-only delete
    assert cache.login_is_deleted(TENANT) is False
    later = {"tenant_id": TENANT, "url": "https://a.example/", "sent_ms": 10_001}
    assert urljob.removed_after_sent(later, cache) is False  # the user may index again

    ingest.delete_tenant_data(TENANT, index=FakeIndex(), cache=cache, sent_ms=10_000, login_deleted=True)
    assert cache.login_is_deleted(TENANT) is True
    assert urljob.removed_after_sent(later, cache) is True  # sent after the delete, still dropped
    assert urljob.removed_after_sent({**later, "sent_ms": None}, cache) is True
    other = "t_fedcba9876543210"
    assert urljob.removed_after_sent({"tenant_id": other, "url": "https://a.example/", "sent_ms": 10_001}, cache) is False
    assert cache.forget_tenant(TENANT) is not None and cache.login_is_deleted(TENANT) is True  # a later sweep keeps the note


def test_a_cache_that_cannot_take_the_login_note_fails_the_job_before_anything_changes():
    class Half:
        def tenant_deleted(self, tenant, at):
            return True

        def login_deleted(self, tenant):
            return False

    index = FakeIndex()
    with pytest.raises(RuntimeError, match="login-deleted note"):
        ingest.delete_tenant_data(TENANT, index=index, cache=Half(), login_deleted=True)
    assert index.asked == []


def test_a_staged_file_of_a_login_deleted_tenant_is_dropped_even_when_it_was_uploaded_after_the_deletion():
    from datetime import datetime, timezone

    cache = make_cache(FakeRedis())
    cache.tenant_deleted(TENANT, 1_700_000_000_000)
    cache.login_deleted(TENANT)

    class S3:
        removed = []

        def get_object(self, Bucket, Key):
            return {"Body": None, "LastModified": datetime.fromtimestamp(1_700_000_100, timezone.utc)}  # after the deletion: a data-only delete would index it

        def delete_object(self, Bucket, Key):
            self.removed.append(Key)

    s3 = S3()
    result = ingest.run_file_job(TENANT, "a" * 32, s3=s3, bucket="b", index=None, embedder=None, chunker=None, cache=cache)
    assert result["status"] == "removed" and "login" in result["reason"] and s3.removed == [f"staging/{TENANT}/{'a' * 32}.pdf"]
