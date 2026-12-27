"""The query service: one endpoint, `POST /query`, answering a tenant's question from that tenant's chunks only.

Request: header `Authorization: Bearer <token>`, body `{"question": "..."}` and nothing else. The tenant comes from the token
(indexer.tenants); a body that names a tenant, or anything besides the question, is refused. Answer: `{"answer": "...", "sources":
[{"url", "heading_path", "rerank_score"}]}`. Errors say nothing about the inside: 400 bad body, 401 bad token, 404 another path,
413 too large, 500 anything else. Plain HTTP on 127.0.0.1 while building; HTTPS and the load balancer come with deployment. Questions
and tokens are not logged. Questions are answered in parallel, one thread each: they share only the connection pool and the Redis
cache, which are made for that, and the reranker keeps no score cache here. Nothing limits how many run at once.

With REDIS_URL set, a tenant's repeated question is answered from Redis (indexer.cache).

With INDEXER_CHAT_TABLE set there is also the chat (crawler_architecture.md 11.146): `POST /chat` `{"message", "session_id"?}` answers as a text/event-stream
(events meta, delta, done, error; indexer.chat_service), and `GET /chat/sessions`, `GET|PATCH|DELETE /chat/sessions/<id>` list, open, rename, archive or pin,
and delete a session. Without it those paths are a 404.

`GET /pages` (token needed) answers `{"urls": [...], "truncated": bool}`: the addresses of the pages the token's tenant has, up to 10,000 (11.174, 11.175); the
browser extension compares them with its bookmarks. With the outline and the page status table it also has `"removed": [...]`: the bookmarks the person removed in the web
app (11.202), which the extension does not send again.

With INDEXER_STAGING_BUCKET set, `GET /outline` (token needed) answers `{"updated": ..., "truncated": bool, "folders": [...]}`: the folders and bookmark names the
extension sent (indexer.outline, 11.194), each bookmark with `ready` true, false or null (unknown) and, from 11.197, `state` ("indexed", "pending", "retrying",
"failed" or null), `reason` and `tries` (indexer.page_status), and `max_tries` for the whole answer. `folders` is null when none was sent yet.

With INDEXER_FILES_TABLE set, `GET /files` (token needed) answers the tenant's uploaded files for "My files" (indexer.files, 11.200): `{"files": [{"id", "name", "size", "state",
"reason", "title", "tries", "uploaded_at", "named"}], "counts": {...}, "max_files", "max_tries", "truncated"}`, newest first.

A web page on another origin may call the API only from an origin in INDEXER_CORS_ORIGINS (indexer.cors, 11.147); while a chat answer is being worked
on, the stream carries a keep-alive comment every 15 s (indexer.sse).

Uploads and bookmarks are not here: they are the ingestion API's (indexer.ingest_service, 2026-12-18, crawler_architecture.md 11.97),
so that a file being uploaded cannot take memory from a question being answered. This service has no /upload and no /bookmarks (404).

Before it listens, the service runs every step once on made-up text (warm-up), and then every PING_SECONDS it sends each provider an
empty request without a key, so that the connections stay open while nobody is asking.

Run: PYTHONPATH=src uv run python -m indexer.service [--port 8766]
"""

import argparse
import json
import re
import sys
import threading
import urllib.parse
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

from indexer import cors, sse, telemetry, tenants
from indexer.auth import AuthUnavailable, make_authenticator
from indexer.chat_service import ChatBusy, MessageIdReused, public_session, public_turn
from indexer.chat_store import MESSAGE_ID, SESSION_ID, SessionNotFound, TooManySessions
from indexer.config import LIMIT_TURN_RESERVE, MIN_RERANK_SCORE, SWEEP_TOP_K, TENANTS_FILE
from indexer.secure_headers import SecureHeaders
from indexer.limits import OverLimit, settle_turn

MAX_BODY_BYTES, MAX_QUESTION_CHARS = 16_384, 2_000
KEEPALIVE_SECONDS, REQUEST_TIMEOUT = 60.0, 180.0  # outgoing connections; 180 s is the longest any step allowed before
PING_SECONDS = 45.0  # shorter than KEEPALIVE_SECONDS
SEND_ATTEMPTS = 3  # for a request whose connection is dropped without an answer
WARM_UP_QUESTION, WARM_UP_TEXT = "What is the warm-up text about?", "This made-up sentence only warms up the connections."
NOBODY = "t_" + "0" * 16  # a tenant id that has no records: the warm-up search finds nothing
SESSION_PATH = re.compile(r"/chat/sessions(?:/([0-9a-f]{32}))?")
UNREAD = object()  # what `read_json` returns after it has replied with an error
SESSIONS_PAGE_MAX = 50


def make_server(answer: Callable[[str, str], dict], port: int = 8766, tenants_file: Path = TENANTS_FILE,
                cache=None, host: str = "127.0.0.1", authenticate: Callable[[str], str | None] | None = None, chat=None, cors_origins: tuple[str, ...] | None = None,
                keepalive_s: float = sse.KEEPALIVE_SECONDS, pages: Callable[[str], dict] | None = None,
                outline: Callable[[str], dict] | None = None, files: Callable[[str], dict] | None = None, limiter=None) -> ThreadingHTTPServer:
    """`answer(question, tenant_id)` returns {"answer", "sources"}. With `cache` (indexer.cache.ResponseCache) a repeated question is
    answered from it; the reply says which in its X-Cache header. With `chat` (indexer.chat_service.ChatEngine) there are the chat routes.
    `cors_origins` are the origins a browser page may call from (default: INDEXER_CORS_ORIGINS; none = no CORS headers). With `pages(tenant_id)` there is
    `GET /pages`: the addresses of the pages the token's tenant has, `{"urls": [...], "truncated": bool}` (11.174, 11.175). With `outline(tenant_id)`
    (indexer.outline.reader) there is `GET /outline`: the folders and bookmark names the extension sent, each bookmark marked `ready` or not (11.194). With `files(tenant_id)`
    (indexer.files.reader) there is `GET /files`: the tenant's uploaded files (11.200). With `limiter` (indexer.limits.Limiter) a chat message or a query that is not
    answered from the cache first reserves tokens from the account's hourly and daily budget: over it the answer is a 429 (11.211)."""
    allowed = cors.configured() if cors_origins is None else tuple(cors_origins)

    class Handler(SecureHeaders, BaseHTTPRequestHandler):
        timeout = 30  # seconds a client may take to send its request

        def reply(self, status: int, body: dict, cached: str | None = None, extra: dict[str, str] | None = None) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.send_cors()
            trace = telemetry.current()  # the request being traced (do_POST), none for a health check
            if trace is not None:
                self.send_header("X-Request-Id", trace.request_id)
                trace.note(status=status)
            if cached:
                self.send_header("X-Cache", cached)
                trace and trace.note(cache=cached)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def reserve_tokens(self, tenant_id: str):
            """The reservation for one message or query: None without a limiter; False after a 429 was sent (the budget is used up)."""
            if limiter is None:
                return None
            try:
                return limiter.reserve(tenant_id, "tokens", LIMIT_TURN_RESERVE)
            except OverLimit as refused:
                telemetry.note(limited=f"{refused.meter}_{refused.window}")
                self.reply(429, {"error": refused.message(), "retry_after": refused.retry_after, "resets_at": refused.resets_at},
                           extra={"Retry-After": str(refused.retry_after)})
                return False

        def send_cors(self, headers: dict[str, str] | None = None) -> None:
            for name, value in (cors.reply_headers(self.headers.get("Origin"), allowed) if headers is None else headers).items():
                self.send_header(name, value)

        def do_OPTIONS(self) -> None:
            """A browser's preflight (no token): 204 with what is allowed, for a listed origin only; anything else is a plain 404."""
            headers = cors.preflight_headers(self.headers.get("Origin"), allowed)
            if headers is None:
                return self.reply(404, {"error": "not found"})
            self.send_response(204)
            self.send_cors(headers)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def tenant(self) -> str | None:
            """The tenant of the Bearer token, or None after the 401 or 503 has been sent."""
            scheme, _, token = (self.headers.get("Authorization") or "").partition(" ")
            try:
                tenant_id = (authenticate(token.strip()) if authenticate else tenants.resolve(token.strip(), tenants_file)) if scheme == "Bearer" else None
            except AuthUnavailable:
                self.reply(503, {"error": "login check unavailable"})
                return None
            if tenant_id is None:
                self.reply(401, {"error": "unknown token"})
                return None
            telemetry.note(tenant=tenant_id)
            return tenant_id

        def read_json(self):
            """The JSON body, or UNREAD after the 400 or 413 has been sent."""
            length = self.headers.get("Content-Length", "")
            if not length.isdigit():
                self.reply(400, {"error": "Content-Length is required"})
                return UNREAD
            if int(length) > MAX_BODY_BYTES:
                self.reply(413, {"error": "request too large"})
                return UNREAD
            try:
                return json.loads(self.rfile.read(int(length)))
            except ValueError:
                self.reply(400, {"error": "the body is not JSON"})
                return UNREAD

        def do_GET(self) -> None:
            """The load balancer's health check: no token, nothing in the reply but "ok". The chat's session routes need a token. Every other GET is a 404."""
            if self.path == "/health":
                return self.reply(200, {"status": "ok"})
            if self.path == "/pages":
                return self.traced(self.list_pages)
            if self.path == "/outline":
                return self.traced(self.show_outline)
            if self.path == "/files":
                return self.traced(self.show_files)
            if self.path == "/usage":
                return self.traced(self.show_usage)
            self.traced(self.sessions, "GET")

        def show_usage(self) -> None:
            """GET /usage: how much of each limit the account has used and when each window renews (indexer.limits, 11.280). Read only: it never charges. Only
            counters are read and sent (no text); an unreadable table is a 503, so the page can hide its bars."""
            if limiter is None:
                return self.reply(404, {"error": "not found"})
            tenant_id = self.tenant()
            if tenant_id is None:
                return
            telemetry.note(route="/usage", method="GET")
            try:
                found = limiter.usage(tenant_id)
            except (Exception, SystemExit) as error:  # DynamoDB failing must not stop the server or be told to the caller
                telemetry.note(status=503, error=type(error).__name__)
                print(f"usage failed for {tenant_id}: {type(error).__name__}: {str(error)[:200]}", file=sys.stderr, flush=True)
                return self.reply(503, {"error": "usage unavailable"})
            return self.reply(200, found)

        def show_files(self) -> None:
            """GET /files: the tenant's uploaded files with their state (indexer.files, 11.200). Names and titles are text in the user's own table; nothing is logged."""
            if files is None:
                return self.reply(404, {"error": "not found"})
            tenant_id = self.tenant()
            if tenant_id is None:
                return
            telemetry.note(route="/files", method="GET")
            try:
                found = files(tenant_id)
            except (Exception, SystemExit) as error:  # DynamoDB failing must not stop the server or be told to the caller
                print(f"files failed for {tenant_id}: {type(error).__name__}: {str(error)[:200]}", file=sys.stderr, flush=True)
                telemetry.note(status=500)
                return self.reply(500, {"error": "internal error"})
            telemetry.note(files=found["counts"]["total"])
            return self.reply(200, found)

        def show_outline(self) -> None:
            """GET /outline: the folders and bookmark names the extension sent, each marked ready (in the index), not, or unknown (indexer.outline, 11.194)."""
            if outline is None:
                return self.reply(404, {"error": "not found"})
            tenant_id = self.tenant()
            if tenant_id is None:
                return
            telemetry.note(route="/outline", method="GET")
            try:
                found = outline(tenant_id)
            except (Exception, SystemExit) as error:  # S3 failing must not stop the server or be told to the caller
                print(f"outline failed for {tenant_id}: {type(error).__name__}: {str(error)[:200]}", file=sys.stderr, flush=True)
                telemetry.note(status=500)
                return self.reply(500, {"error": "internal error"})
            return self.reply(200, found)

        def do_PATCH(self) -> None:
            self.traced(self.sessions, "PATCH")

        def do_DELETE(self) -> None:
            self.traced(self.sessions, "DELETE")

        def traced(self, handler, *args) -> None:
            trace = telemetry.start("query-service")  # one line per request, for CloudWatch Logs and Metrics (indexer.telemetry): no text in it
            try:
                handler(*args)
            finally:
                telemetry.finish(trace)

        def do_POST(self) -> None:
            self.traced(self.handle_post)

        def list_pages(self) -> None:
            """GET /pages: which pages this tenant has (the extension compares them with the browser's bookmarks). Addresses only, nothing else."""
            if pages is None:
                return self.reply(404, {"error": "not found"})
            tenant_id = self.tenant()
            if tenant_id is None:
                return
            telemetry.note(route="/pages", method="GET")
            try:
                found = pages(tenant_id)
            except (Exception, SystemExit) as error:  # the index failing must not stop the server or be told to the caller
                print(f"pages failed for {tenant_id}: {type(error).__name__}: {str(error)[:200]}", file=sys.stderr, flush=True)
                telemetry.note(status=500)
                return self.reply(500, {"error": "internal error"})
            telemetry.note(pages=len(found["urls"]), truncated=found["truncated"])
            return self.reply(200, found)

        def sessions(self, method: str) -> None:
            """The session routes: GET /chat/sessions, GET|PATCH|DELETE /chat/sessions/<id>. Another tenant's session is a 404, like one that is not there."""
            parts = urllib.parse.urlsplit(self.path)
            found = SESSION_PATH.fullmatch(parts.path)
            if chat is None or not found or (found.group(1) is None and method != "GET"):
                return self.reply(404, {"error": "not found"})
            tenant_id = self.tenant()
            if tenant_id is None:
                return
            telemetry.note(route="/chat/sessions" + ("/{id}" if found.group(1) else ""), method=method)
            query = urllib.parse.parse_qs(parts.query)
            store, session = chat.store, found.group(1)
            try:
                if method == "GET" and session is None:
                    archived, limit = (query.get("archived") or ["false"])[0], (query.get("limit") or ["20"])[0]
                    if archived not in ("true", "false") or not limit.isdigit() or not 1 <= int(limit) <= SESSIONS_PAGE_MAX:
                        return self.reply(400, {"error": f"archived is true or false, limit is 1 to {SESSIONS_PAGE_MAX}"})
                    page = store.list_sessions(tenant_id, archived=archived == "true", limit=int(limit), cursor=(query.get("cursor") or [None])[0])
                    return self.reply(200, {"sessions": [public_session(item) for item in page["sessions"]], "cursor": page["cursor"]})
                if method == "GET":
                    limit = (query.get("limit") or ["50"])[0]
                    if not limit.isdigit() or not 1 <= int(limit) <= SESSIONS_PAGE_MAX:
                        return self.reply(400, {"error": f"limit is 1 to {SESSIONS_PAGE_MAX}"})
                    page = store.load_session(tenant_id, session, limit=int(limit), cursor=(query.get("cursor") or [None])[0])
                    return self.reply(200, {"session": public_session(page["session"]), "turns": [public_turn(t) for t in page["turns"]], "cursor": page["cursor"]})
                if method == "DELETE":
                    return self.reply(200, {"deleted": True}) if store.delete_session(tenant_id, session) else self.reply(404, {"error": "not found"})
                body = self.read_json()
                if body is UNREAD:
                    return
                allowed = {"title", "archived", "pinned"}
                title, archived, pinned = (body.get("title"), body.get("archived"), body.get("pinned")) if isinstance(body, dict) and body and set(body) <= allowed else (None, None, None)
                if not isinstance(body, dict) or not body or set(body) - allowed or ("title" in body and (not isinstance(title, str) or not title.strip())) \
                        or ("archived" in body and not isinstance(archived, bool)) or ("pinned" in body and not isinstance(pinned, bool)):
                    return self.reply(400, {"error": 'send {"title": "..."}, {"archived": true or false} and/or {"pinned": true or false}'})
                if archived is True and pinned is True:
                    return self.reply(400, {"error": "an archived chat cannot be pinned"})
                store.get_session(tenant_id, session)  # a 404 before anything changes
                if "title" in body:
                    store.rename(tenant_id, session, title)
                if "archived" in body:
                    store.set_archived(tenant_id, session, archived)
                if "pinned" in body:
                    try:
                        store.set_pinned(tenant_id, session, pinned)
                    except ValueError:  # the chat is archived
                        return self.reply(400, {"error": "an archived chat cannot be pinned"})
                return self.reply(200, public_session(store.get_session(tenant_id, session)))
            except SessionNotFound:
                return self.reply(404, {"error": "not found"})
            except TooManySessions:
                return self.reply(409, {"error": "too many active chats: archive or delete one first"})
            except ValueError:
                return self.reply(400, {"error": "bad request"})
            except (Exception, SystemExit) as error:  # DynamoDB unreachable or throttled
                telemetry.note(error=type(error).__name__)
                print(f"chat sessions failed for {tenant_id}: {type(error).__name__}: {str(error)[:200]}", file=sys.stderr, flush=True)
                return self.reply(503, {"error": "chat storage unavailable"})

        def chat_turn(self) -> None:
            """POST /chat: `{"message": "...", "session_id"?: "..."}`. Everything that can fail with a status (login, body, session, storage) is answered before the
            stream starts; after that a failure is an `error` event."""
            tenant_id = self.tenant()
            if tenant_id is None:
                return
            body = self.read_json()
            if body is UNREAD:
                return
            message = body.get("message") if isinstance(body, dict) and set(body) <= {"message", "session_id", "message_id"} else None
            session_id = body.get("session_id") if isinstance(body, dict) else None
            message_id = body.get("message_id") if isinstance(body, dict) else None
            if not isinstance(message, str) or not message.strip() or len(message) > MAX_QUESTION_CHARS or not (session_id is None or isinstance(session_id, str)) \
                    or not (message_id is None or (isinstance(message_id, str) and MESSAGE_ID.fullmatch(message_id))):
                return self.reply(400, {"error": f'send {{"message": "...", "session_id": "...", "message_id": "..."}} only (the session and the message id are optional; the id is 8 to 64 of A-Z a-z 0-9 _ -), the message 1 to {MAX_QUESTION_CHARS} characters'})
            if session_id is not None and not SESSION_ID.fullmatch(session_id):
                return self.reply(404, {"error": "not found"})
            try:
                turn = chat.open(tenant_id, session_id, message.strip(), message_id)
            except SessionNotFound:
                return self.reply(404, {"error": "not found"})
            except TooManySessions:
                return self.reply(409, {"error": "too many active chats: archive or delete one first"})
            except ChatBusy:
                telemetry.note(busy=True)
                return self.reply(409, {"error": "this chat is still answering your last message"}, extra={"Retry-After": "2"})  # wait a moment, resend with the same id
            except MessageIdReused:
                return self.reply(409, {"error": "this message id was already used for a different message"})
            except (Exception, SystemExit) as error:
                telemetry.note(error=type(error).__name__)
                print(f"chat open failed for {tenant_id}: {type(error).__name__}: {str(error)[:200]}", file=sys.stderr, flush=True)
                return self.reply(503, {"error": "chat storage unavailable"})
            reservation = None
            if turn.replay is None:  # a resend of a stored message costs nothing
                reservation = self.reserve_tokens(tenant_id)
                if reservation is False:
                    return turn.release()
            events = chat.run(turn)
            try:
                self.stream(events)
            finally:
                events.close()
                turn.release()
                if reservation is not None and telemetry.current() is not None:
                    settle_turn(limiter, reservation, telemetry.current().fields)

        def stream(self, events) -> None:
            """Server-sent events: `event: <name>` and `data: <json>` and a blank line each, sent as they are made. The connection is closed at the end (there is
            no length). A client that goes away stops the work."""
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.send_cors()
            trace = telemetry.current()
            if trace is not None:
                self.send_header("X-Request-Id", trace.request_id)
                trace.note(status=200)
            self.end_headers()
            self.close_connection = True

            def write(data: bytes) -> None:
                self.wfile.write(data)
                self.wfile.flush()

            if not sse.pump(events, write, keepalive_s):  # a keep-alive comment while the work is silent; False: the client went away
                telemetry.note(client_gone=True)

        def handle_post(self) -> None:
            if self.path == "/chat" and chat is not None:
                return self.chat_turn()
            if self.path != "/query":
                return self.reply(404, {"error": "not found"})
            tenant_id = self.tenant()
            if tenant_id is None:
                return
            body = self.read_json()
            if body is UNREAD:
                return
            question = body.get("question") if isinstance(body, dict) and set(body) == {"question"} else None
            if not isinstance(question, str) or not question.strip() or len(question) > MAX_QUESTION_CHARS:
                return self.reply(400, {"error": f'send {{"question": "..."}} only, 1 to {MAX_QUESTION_CHARS} characters'})
            question = question.strip()
            telemetry.note(question_chars=len(question))
            key = cache.key(tenant_id, question) if cache else None
            stored = cache.get_fresh(tenant_id, key) if key else None  # only while the pages it used are unchanged (11.142)
            if stored:
                if "confidence" in stored:  # a hit counts in the abstained and low-confidence shares too, not only a miss
                    telemetry.note(confidence=stored["confidence"], abstained=stored["confidence"] == "none")
                return self.reply(200, {k: v for k, v in stored.items() if k not in ("chunk_ids", "pages")}, "hit")  # the ids and counters are for the chat and the cache, not for the client
            reservation = self.reserve_tokens(tenant_id)
            if reservation is False:
                return
            try:
                result = answer(question, tenant_id)
            except (Exception, SystemExit) as error:  # a missing key exits elsewhere; here it must not stop the server
                telemetry.note(error=type(error).__name__)
                print(f"query failed for {tenant_id}: {type(error).__name__}: {str(error)[:200]}", file=sys.stderr, flush=True)
                if reservation is not None:
                    settle_turn(limiter, reservation, telemetry.current().fields if telemetry.current() else {}, searched=True)
                return self.reply(500, {"error": "internal error"})
            if reservation is not None:
                settle_turn(limiter, reservation, telemetry.current().fields if telemetry.current() else {}, searched=True)
            body = {"answer": result["answer"], "sources": result["sources"], **({"confidence": result["confidence"]} if "confidence" in result else {})}
            telemetry.note(answer_chars=len(result["answer"]), sources=len(result["sources"]))
            if key and result.get("pages") and body.get("confidence") != "none":  # no recorded pages = an entry that could never be checked: not stored  # an abstention is never cached: the model's own can be a one-off (the same question answers on a retry), and one that skipped the generator costs 0.4 s to repeat
                cache.set(key, {**body, "chunk_ids": result.get("chunk_ids", []), "pages": result["pages"]})
            return self.reply(200, body, "miss" if cache else None)

    class Server(ThreadingHTTPServer):
        request_queue_size = 128  # connections that may wait to be accepted; the default of 5 refuses a burst

    return Server((host, port), Handler)


def use_two_connections(client: httpx.Client, url: str) -> None:
    """Two HEAD requests at once, so that two connections to `url` are used (and stay open)."""
    with client.stream("HEAD", url) as held:  # held open, so the next request needs the second connection
        client.head(url)
        held.read()  # without this httpx closes the held connection instead of keeping it


class RetryDropped(httpx.HTTPTransport):
    """Sends a request again when the other end drops the connection without answering, which happens to a kept-open connection
    it has given up on. Every call the service makes only reads or computes, so sending it twice changes nothing."""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        for attempt in range(SEND_ATTEMPTS):
            try:
                return super().handle_request(request)
            except httpx.RemoteProtocolError:
                if attempt == SEND_ATTEMPTS - 1:
                    raise


def new_client() -> httpx.Client:
    """The one client of every outgoing call (OpenRouter and Pinecone), so their connections are pooled together: a connection opened
    to embed a question is there to rerank and answer it. Idle connections are kept KEEPALIVE_SECONDS instead of httpx's 5, so the
    next question does not set them up again (the other end may still close them; see `RetryDropped`)."""
    return httpx.Client(timeout=REQUEST_TIMEOUT, transport=RetryDropped(limits=httpx.Limits(keepalive_expiry=KEEPALIVE_SECONDS)))


class Pipeline:
    """The real pipeline: embed the question, hybrid search in the tenant's Pinecone namespace, rerank, generate. Call it with
    (question, tenant_id)."""

    def __init__(self, client: httpx.Client | None = None) -> None:
        from indexer.embed import make_embedder
        from indexer.generate import make_generator
        from indexer.pinecone_store import PineconeStore
        from indexer.rag import RagPipeline
        from indexer.rerank import make_reranker

        self.client = client or new_client()
        self.embedder, self.index = make_embedder(client=self.client), PineconeStore(client=self.client)
        self.generator = make_generator(client=self.client)
        self.reranker = make_reranker(client=self.client, cache_dir=None)  # no shared score file between threads
        self.cache = None  # the response cache, set by main(): the pipeline reads the used pages' counters through it (11.142)
        self.rag = RagPipeline(generator=self.generator, reranker=self.reranker, embedder=self.embedder, min_rerank_score=MIN_RERANK_SCORE, confidence=True)

    def _candidates(self, query: str, tenant_id: str, vector: list[float]) -> list[dict]:
        from indexer import tenant_search

        return tenant_search.search(query, tenant_id, vector, self.index, k_final=self.rag.pool)

    def candidates_for(self, tenant_id: str) -> Callable[[str], list[dict]]:
        """`candidates(query)` for the RAG pipeline: embed the query and search this tenant's namespace (the chat adds its held chunks, 11.146)."""
        def candidates(query: str) -> list[dict]:
            with telemetry.stage("embed"):
                vector = self.embedder.encode_queries([query])[0]
            with telemetry.stage("search"):
                found = self._candidates(query, tenant_id, vector)
            telemetry.note(candidates=len(found))
            return found

        return candidates

    def __call__(self, question: str, tenant_id: str) -> dict:
        versions = (lambda urls: self.cache.page_versions(tenant_id, urls)) if self.cache else None
        return self.rag.invoke(question, self.candidates_for(tenant_id), page_versions=versions)

    def list_pages(self, tenant_id: str) -> dict:
        """The addresses of the tenant's pages: one search filtered on chunk_index 0 (every page has a first chunk) returns one record per page
        (11.174). Hidden (pending) chunks are left out. At most SWEEP_TOP_K pages; `truncated` says the list may be longer."""
        if not hasattr(self, "_dimension"):
            self._dimension = self.index.describe()["schema"]["fields"]["embedding"]["dimension"]
        vector = [1.0] + [0.0] * (self._dimension - 1)  # any vector will do: every record that passes the filter is returned
        found = self.index.for_namespace(tenant_id).search({"type": "dense_vector", "fields": ["embedding"], "values": vector}, SWEEP_TOP_K, ["url"],
                                                           filter={"chunk_index": {"$eq": 0}})
        return {"urls": sorted({match["url"] for match in found if match.get("url")}), "truncated": len(found) >= SWEEP_TOP_K}

    def warm_up(self) -> None:
        """Every step once, on made-up text. A step that fails is reported and left for the first question to meet."""
        vector: list[float] = []
        steps = {
            "embed": lambda: vector.extend(self.embedder.encode_queries([WARM_UP_QUESTION])[0]),
            "search": lambda: self._candidates(WARM_UP_QUESTION, NOBODY, vector),
            "rerank": lambda: self.reranker.score(WARM_UP_QUESTION, [WARM_UP_TEXT]),
            "generate": lambda: self.generator.generate(WARM_UP_QUESTION, [WARM_UP_TEXT]),
        }
        for name, step in steps.items():
            try:
                step()
            except (Exception, SystemExit) as error:
                print(f"warm-up step {name} failed: {type(error).__name__}", file=sys.stderr, flush=True)

    def ping(self) -> None:
        """Keeps the open connections in use: one to the model provider and two to Pinecone (a question's two searches run at the
        same time). HEAD requests with no key and no data; what the other end answers does not matter."""
        providers = {f"https://{urllib.parse.urlsplit(url).netloc}/" for url in (self.generator.url, getattr(self.reranker, "url", "")) if url}
        for url in providers:
            self.client.head(url)
        use_two_connections(self.client, self.index.host + "/")


def keep_warm(ping: Callable[[], None], stop: threading.Event, every: float = PING_SECONDS) -> None:
    """`ping` every `every` seconds until `stop` is set. A failed ping is reported and the next one is still sent."""
    while not stop.wait(every):
        try:
            ping()
        except (Exception, SystemExit) as error:
            print(f"keep-warm ping failed: {type(error).__name__}", file=sys.stderr, flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--host", default="127.0.0.1", help="the address to listen on; a container passes 0.0.0.0 so the load balancer can reach it")
    args = parser.parse_args()
    authenticate = make_authenticator()
    if authenticate is None and not tenants.load():
        raise SystemExit("set INDEXER_COGNITO_POOL_ID and INDEXER_COGNITO_CLIENT_ID (there is no local tenants file either, so nobody could log in)")
    print("login: " + ("Cognito user pool" if authenticate else f"local tenants file ({len(tenants.load())} tenants)"), flush=True)
    pipeline = Pipeline()
    pipeline.warm_up()  # before the port is open: nothing is sent to a cold service
    from indexer.cache import make_cache

    cache = make_cache()
    print("response cache: " + ("off (REDIS_URL is not set)" if cache is None else
                                "on" if cache.ping() else "on, but Redis does not answer: queries run without it"), flush=True)
    pipeline.cache = cache
    from indexer.chat import Router, Titler
    from indexer.chat_service import ChatEngine
    from indexer.chat_store import make_chat_store

    store = make_chat_store()
    chat = ChatEngine(store, pipeline, Router(client=pipeline.client), Titler(client=pipeline.client)) if store is not None else None
    print("chat: " + ("off (INDEXER_CHAT_TABLE is not set)" if chat is None else "on, POST /chat and /chat/sessions"), flush=True)
    from indexer.outline import make_outlines, reader, removed_reader
    from indexer.page_status import make_page_status

    page_status = make_page_status()  # why a bookmark is not indexed (11.197); None without INDEXER_STATUS_TABLE: those bookmarks then have no state
    outlines = make_outlines()
    outline = reader(outlines, pipeline.list_pages, page_status.read if page_status is not None else None)
    removed = removed_reader(outlines, page_status.read if page_status is not None else None)  # the pages removed in the web app (11.202)

    def list_pages(tenant_id: str) -> dict:
        found = pipeline.list_pages(tenant_id)
        return {**found, "removed": removed(tenant_id)} if removed is not None else found  # a failure raises: no answer is better than one that hides a removal
    print("outline: " + ("off (INDEXER_STAGING_BUCKET is not set)" if outline is None else "on, GET /outline"), flush=True)
    print("page status: " + ("off (INDEXER_STATUS_TABLE is not set)" if page_status is None else "on, read for GET /outline"), flush=True)
    from indexer.files import make_files, reader as files_reader

    file_rows = files_reader(make_files(), pipeline.list_pages)
    print("files: " + ("off (INDEXER_FILES_TABLE is not set)" if file_rows is None else "on, GET /files"), flush=True)
    from indexer.limits import make_limiter

    limiter = make_limiter()
    print("limits: " + ("off (INDEXER_LIMITS_TABLE is not set)" if limiter is None else "on, token budgets for /chat and /query"), flush=True)
    server = make_server(pipeline, args.port, cache=cache, host=args.host, authenticate=authenticate, chat=chat, pages=list_pages, outline=outline, files=file_rows,
                         limiter=limiter)
    threading.Thread(target=keep_warm, args=(pipeline.ping, threading.Event()), daemon=True).start()
    print(f"query service on http://{args.host}:{args.port}/query", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
