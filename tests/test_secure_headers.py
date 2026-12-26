"""The security headers on every reply of both services (crawler_architecture.md 11.213): present once, with these values, whatever the reply is."""
import http.client
import json
import threading

import pytest

from indexer import ingest_service, jobs, service, tenants
from indexer.secure_headers import HEADERS
from test_chat_service import world  # noqa: F401  (the fixture: moto chat table, fake models, fake Redis)

WEB = "https://app.example"
EXPECTED = {"x-content-type-options": "nosniff", "cache-control": "no-store", "strict-transport-security": "max-age=31536000; includeSubDomains"}


def ask(server, method, path, body=None, token=None, origin=None):
    """(status, every header as a list of (lowercase name, value), body text): the list shows a header that was sent twice."""
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=20)
    headers = {**({"Authorization": f"Bearer {token}"} if token else {}), **({"Origin": origin} if origin else {}), "Content-Type": "application/json"}
    connection.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
    response = connection.getresponse()
    text = response.read().decode()
    connection.close()
    return response.status, [(name.lower(), value) for name, value in response.getheaders()], text


def check(reply, label):
    status, headers, _ = reply
    names = [name for name, _ in headers]
    for name, value in EXPECTED.items():
        assert names.count(name) == 1, f"{label}: {name} appears {names.count(name)} times"
        assert dict(headers)[name] == value, f"{label}: {name} = {dict(headers)[name]}"
    assert [value for name, value in headers if name == "server"] == ["server"], f"{label}: Server header {[v for n, v in headers if n == 'server']}"
    return status


def test_the_values_are_the_ones_decided():
    assert {name.lower(): value for name, value in HEADERS.items()} == EXPECTED


@pytest.fixture
def servers(world, tmp_path):  # noqa: F811
    path = tmp_path / "tenants.json"
    _, token = tenants.create("alice", path)
    query = service.make_server(lambda q, t: {"answer": "x", "sources": []}, port=0, tenants_file=path, cache=world.pipeline.cache, chat=world.engine, cors_origins=(WEB,))
    ingest = ingest_service.make_server(enqueue=lambda tenant_id, bookmarks: ["id"] if isinstance(bookmarks, list) else (_ for _ in ()).throw(jobs.JobsRefused("send a list")), port=0, tenants_file=path, cors_origins=(WEB,))
    for item in (query, ingest):
        threading.Thread(target=item.serve_forever, daemon=True).start()
    yield query, ingest, token
    for item in (query, ingest):
        item.shutdown()
        item.server_close()


def test_every_kind_of_reply_of_the_query_service_carries_them(servers):
    query, _, token = servers
    replies = {
        "health": ask(query, "GET", "/health"),
        "no token": ask(query, "POST", "/query", {"question": "q"}),
        "wrong path": ask(query, "POST", "/nope", {}, token=token),
        "bad body": ask(query, "POST", "/query", {"nope": 1}, token=token),
        "answer": ask(query, "POST", "/query", {"question": "q"}, token=token),
        "preflight": ask(query, "OPTIONS", "/chat", origin=WEB),
        "preflight of a stranger": ask(query, "OPTIONS", "/chat", origin="https://evil.example"),
        "list of chats": ask(query, "GET", "/chat/sessions", token=token),
        "chat stream": ask(query, "POST", "/chat", {"message": "What is one?"}, token=token),
    }
    statuses = {label: check(reply, label) for label, reply in replies.items()}
    assert statuses["health"] == 200 and statuses["no token"] == 401 and statuses["wrong path"] == 404 and statuses["bad body"] == 400
    assert statuses["answer"] == 200 and statuses["preflight"] == 204 and statuses["chat stream"] == 200
    assert "text/event-stream" in dict(replies["chat stream"][1])["content-type"] and "event: done" in replies["chat stream"][2]


def test_every_kind_of_reply_of_the_ingestion_api_carries_them(servers):
    _, ingest, token = servers
    mark = {"bookmarks": [{"url": "https://a.example/", "title": "t", "folder": "f"}]}
    replies = {
        "health": ask(ingest, "GET", "/health"),
        "no token": ask(ingest, "POST", "/bookmarks", mark),
        "wrong path": ask(ingest, "POST", "/nope", {}, token=token),
        "bad body": ask(ingest, "POST", "/bookmarks", {"nope": 1}, token=token),
        "queued": ask(ingest, "POST", "/bookmarks", mark, token=token),
        "preflight": ask(ingest, "OPTIONS", "/bookmarks", origin=WEB),
        "wrong method": ask(ingest, "GET", "/bookmarks", token=token),
    }
    statuses = {label: check(reply, label) for label, reply in replies.items()}
    assert statuses["health"] == 200 and statuses["no token"] == 401 and statuses["bad body"] == 400 and statuses["queued"] == 202 and statuses["preflight"] == 204
