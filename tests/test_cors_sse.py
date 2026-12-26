"""Browser access (indexer.cors) and the stream's keep-alive (indexer.sse), 11.147."""
import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from indexer import cors, ingest_service, service, sse, telemetry, tenants

WEB = "https://app.example.com"


def test_the_list_accepts_exact_origins_only_and_refuses_anything_it_might_misread():
    assert cors.parse("") == () and cors.parse(" , ") == ()
    assert cors.parse("https://App.Example.com, http://localhost:5173,https://app.example.com:8443,https://app.example.com") == \
        ("https://app.example.com", "http://localhost:5173", "https://app.example.com:8443")
    for bad in ("*", "https://*.example.com", "https://app.example.com/", "https://app.example.com/path", "http://app.example.com", "app.example.com",
                "http://localhost.evil.com", "https://", "null", "https://a b.com"):
        with pytest.raises(ValueError):
            cors.parse(bad)
    assert cors.parse("https://ok.example.com,") == ("https://ok.example.com",)


def test_headers_are_for_a_listed_origin_only_and_never_allow_credentials():
    allowed = (WEB,)
    assert cors.reply_headers(WEB, allowed) == {"Access-Control-Allow-Origin": WEB, "Vary": "Origin", "Access-Control-Expose-Headers": "X-Request-Id, X-Cache, Retry-After"}
    for origin in (None, "", "https://evil.example.com", "https://app.example.com.evil.com", WEB.upper(), "null"):
        assert cors.reply_headers(origin, allowed) == {} and cors.preflight_headers(origin, allowed) is None
    pre = cors.preflight_headers(WEB, allowed)
    assert pre["Access-Control-Allow-Methods"] == "GET, POST, PATCH, DELETE" and pre["Access-Control-Allow-Headers"] == "Authorization, Content-Type, X-File-Name"
    assert pre["Access-Control-Max-Age"] == "600" and "Access-Control-Allow-Credentials" not in pre and cors.reply_headers(WEB, ()) == {}


def test_the_environment_list_is_read_when_a_server_is_made(monkeypatch):
    monkeypatch.delenv("INDEXER_CORS_ORIGINS", raising=False)
    assert cors.configured() == ()
    monkeypatch.setenv("INDEXER_CORS_ORIGINS", f"{WEB},http://localhost:3000")
    assert cors.configured() == (WEB, "http://localhost:3000")
    monkeypatch.setenv("INDEXER_CORS_ORIGINS", "*")
    with pytest.raises(ValueError):
        service.make_server(lambda q, t: {}, port=0)


def request(server, method, path, origin=None, token=None, body=None, extra=None):
    headers = {**({"Origin": origin} if origin else {}), **({"Authorization": f"Bearer {token}"} if token else {}), **(extra or {})}
    data = json.dumps(body).encode() if body is not None else None
    try:
        with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}{path}", data=data, headers=headers, method=method), timeout=10) as response:
            return response.status, dict(response.headers), response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read().decode()


class FakeQueue:
    def send_message_batch(self, QueueUrl, Entries):
        return {"Successful": [{"Id": e["Id"]} for e in Entries]}


@pytest.fixture
def servers(tmp_path):
    path = tmp_path / "tenants.json"
    _, token = tenants.create("alice", path)
    from indexer.jobs import Jobs

    answer = lambda q, t: {"answer": "x", "sources": []}  # noqa: E731
    made = {"query": service.make_server(answer, port=0, tenants_file=path, cors_origins=(WEB,)),
            "query-off": service.make_server(answer, port=0, tenants_file=path, cors_origins=()),
            "ingest": ingest_service.make_server(enqueue=Jobs(FakeQueue(), "q"), port=0, tenants_file=path, cors_origins=(WEB,)),
            "ingest-off": ingest_service.make_server(enqueue=Jobs(FakeQueue(), "q"), port=0, tenants_file=path)}
    for server in made.values():
        threading.Thread(target=server.serve_forever, daemon=True).start()
    yield made, token
    for server in made.values():
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("name, path", [("query", "/query"), ("ingest", "/bookmarks")])
def test_a_preflight_is_answered_without_a_token_for_a_listed_origin_only(servers, name, path):
    made, _ = servers
    status, headers, body = request(made[name], "OPTIONS", path, WEB, extra={"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization"})
    assert status == 204 and body == "" and headers["Access-Control-Allow-Origin"] == WEB and headers["Vary"] == "Origin"
    assert "Authorization" in headers["Access-Control-Allow-Headers"] and "PATCH" in headers["Access-Control-Allow-Methods"]
    for origin in (None, "https://evil.example.com"):
        status, headers, _ = request(made[name], "OPTIONS", path, origin)
        assert status == 404 and "Access-Control-Allow-Origin" not in headers
    status, headers, _ = request(made[name + "-off"], "OPTIONS", path, WEB)
    assert status == 404 and "Access-Control-Allow-Origin" not in headers  # nothing configured: as before


@pytest.mark.parametrize("name, path, body", [("query", "/query", {"question": "q"}), ("ingest", "/bookmarks", {"bookmarks": [{"url": "https://example.com/a"}]})])
def test_every_reply_to_a_listed_origin_carries_the_headers_errors_included(servers, name, path, body):
    made, token = servers
    ok = request(made[name], "POST", path, WEB, token, body)
    assert ok[0] in (200, 202) and ok[1]["Access-Control-Allow-Origin"] == WEB and "X-Request-Id" in ok[1].get("Access-Control-Expose-Headers", "")
    for status, args in ((401, (WEB, "wrong", body)), (400, (WEB, token, {"nope": 1})), (404, (WEB, token, body))):
        target = path + "?x=1" if status == 404 else path
        got = request(made[name], "POST", target, *args)
        assert got[0] == status and got[1]["Access-Control-Allow-Origin"] == WEB, status  # the page can read the failure
    assert "Access-Control-Allow-Origin" not in request(made[name], "POST", path, "https://evil.example.com", token, body)[1]
    assert "Access-Control-Allow-Origin" not in request(made[name], "POST", path, None, token, body)[1]
    assert "Access-Control-Allow-Origin" not in request(made[name + "-off"], "POST", path, WEB, token, body)[1]
    assert "Access-Control-Allow-Credentials" not in ok[1]


# ---- the keep-alive ----

def test_events_are_written_in_order_and_a_busy_generator_gets_keep_alive_lines():
    def events():
        yield "meta", {"turn": 1}
        time.sleep(0.35)  # a slow search or model call
        yield "done", {"answer": "ok"}

    written = []
    assert sse.pump(events(), written.append, keepalive_s=0.1) is True
    assert written[0] == b'event: meta\ndata: {"turn": 1}\n\n' and written[-1] == b'event: done\ndata: {"answer": "ok"}\n\n'
    assert written.count(b": keep-alive\n\n") >= 2 and all(w.startswith((b"event:", b":")) for w in written)
    quiet = []
    assert sse.pump(iter([("a", {})]), quiet.append, keepalive_s=5) and quiet == [b"event: a\ndata: {}\n\n"]  # a quick answer has none


def test_a_client_that_goes_away_stops_the_work_and_closes_the_generator_from_its_own_thread():
    state = {"closed": False, "after": 0}

    def events():
        try:
            for n in range(50):
                time.sleep(0.02)
                yield "delta", {"text": str(n)}
                state["after"] += 1
        finally:
            state["closed"] = True  # the generator's own cleanup (a chat frees its session here)

    def write(data):
        if data.startswith(b"event: delta") and b'"2"' in data:
            raise BrokenPipeError
    assert sse.pump(events(), write, keepalive_s=5) is False
    assert state["closed"] and state["after"] < 10  # it did not run to the end


def test_the_helper_thread_carries_the_requests_telemetry_and_a_generator_error_reaches_the_caller(monkeypatch):
    monkeypatch.setattr(telemetry, "sink", lambda line: None)
    trace = telemetry.start("test")

    def events():
        telemetry.note(from_helper=True)
        yield "a", {}

    sse.pump(events(), lambda data: None)
    assert trace.fields["from_helper"] is True
    telemetry.finish(trace)

    def broken():
        yield "a", {}
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        sse.pump(broken(), lambda data: None)


def test_a_chat_stream_through_the_server_has_the_origin_header_and_a_keep_alive_while_slow(tmp_path):
    class Engine:
        store = None

        def open(self, tenant_id, session_id, message, message_id=None):
            return type("T", (), {"release": lambda self: None, "replay": None})()

        def run(self, turn):
            yield "meta", {"turn": 1, "searched": True}
            time.sleep(0.4)
            yield "done", {"answer": "ok"}

    path = tmp_path / "tenants.json"
    _, token = tenants.create("alice", path)
    server = service.make_server(lambda q, t: {}, port=0, tenants_file=path, chat=Engine(), cors_origins=(WEB,), keepalive_s=0.1)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        status, headers, text = request(server, "POST", "/chat", WEB, token, {"message": "hi"})
        assert status == 200 and headers["Access-Control-Allow-Origin"] == WEB and headers["Content-Type"].startswith("text/event-stream")
        assert text.startswith("event: meta") and ": keep-alive" in text and text.rstrip().endswith('data: {"answer": "ok"}')
    finally:
        server.shutdown()
        server.server_close()
