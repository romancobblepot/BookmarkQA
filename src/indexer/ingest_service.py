"""The ingestion API: where a tenant sends what it wants indexed. It queues work; the workers (indexer.worker) do it.

Moved out of the query service (indexer.service) on 2026-12-18 (user, crawler_architecture.md 11.97): a process that answers questions
should not also hold uploaded files in memory, and the two have different load, scaling and permissions (this one writes to S3 and
SQS; the query service needs neither). Same Bearer token and tenant lookup (indexer.tenants), same replies as before.

With INDEXER_STAGING_BUCKET set, `POST /upload` takes a PDF as the raw body (same Bearer token, at most 25 MB) and puts it in S3 under
the token's tenant (indexer.staging): 201 `{"id": ...}`, 400 not a PDF or cut short, 409 the tenant already has the most files it may have (200), 413 too large.
The file's own name may come in the `X-File-Name` header (percent-encoded UTF-8); with INDEXER_FILES_TABLE set it is kept as text in the file's row (indexer.files, 11.200).
The reply means "the file is stored", not "it is indexed": S3 then tells the file-jobs queue, and a worker converts, embeds and writes it later. Without the
setting there is no /upload (404). A query string on the path is not accepted, so a tenant cannot be named there.

With INDEXER_JOBS_QUEUE_URL set, `POST /account/delete` takes exactly `{"confirm": "delete my account and all my data"}` and queues the job that deletes everything
the token's tenant has (pages, chats, cache, staged files), then deletes the login (Cognito user) of the token: 202 `{"status": "queued", "id": ..., "login": "deleted"}`
at once, the work follows in a worker (11.167, 11.176). A tenant with no login (the local tenants file) gets `"login": "none"`. If the login cannot be deleted
the reply is 502, the data job is already queued, and a repeat is harmless. No undo.
Also with it, `POST /bookmarks/remove` takes `{"urls": [...]}` (1 to 100 addresses, or `upload://<32 hex>` for an uploaded PDF) and queues
one removal each (11.143, 11.144); replies as `/bookmarks`. And `POST /bookmarks` takes `{"bookmarks": [{"url", "title", "folder", "date_added", "date_last_used"}]}`
(1 to 100, nothing else in the body or in a bookmark) and puts one job per url in the SQS queue for the token's tenant (indexer.jobs):
202 `{"queued": n, "ids": [...]}`, 400 refused, 413 too large. Without the setting there is no /bookmarks (404).

With the bucket set (INDEXER_STAGING_BUCKET), `PUT /bookmarks/outline` takes `{"folders": [...]}` (the folders and bookmark names for the web app's list, at most
4 MiB; indexer.outline, 11.194) and stores it for the token's tenant: 200 `{"bookmarks": n, "folders": n}`, 400 refused, 413 too large.

Errors say nothing about the inside: 401 bad token, 404 another path, 500 anything else (the reason goes to stderr, never to the caller).
Plain HTTP on 127.0.0.1 while building; HTTPS and the load balancer come with deployment. Nothing is logged but the failure type.

Run: PYTHONPATH=src uv run python -m indexer.ingest_service [--port 8767]
"""

import argparse
import json
import sys
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from indexer import cors, files, jobs, staging, telemetry, tenants
from indexer.secure_headers import SecureHeaders
from indexer.limits import OverLimit
from indexer.outline import MAX_BYTES as OUTLINE_MAX_BYTES, OutlineRefused, make_outlines
from indexer.auth import AuthUnavailable, make_verifier
from indexer.config import DELETE_CONFIRMATION, JOBS_MAX_PER_REQUEST, TENANTS_FILE, UPLOAD_MAX_BYTES

MAX_JOBS_BODY_BYTES = 1_048_576
DEFAULT_PORT = 8767  # the query service is on 8766


def make_server(stage: Callable[..., str] | None = None, enqueue: Callable[[str, object], list[str]] | None = None,
                port: int = DEFAULT_PORT, tenants_file: Path = TENANTS_FILE, host: str = "127.0.0.1",
                authenticate: Callable[[str], str | None] | None = None,
                remove: Callable[[str, object], list[str]] | None = None, cors_origins: tuple[str, ...] | None = None,
                delete_account: Callable[..., str] | None = None, delete_login: Callable[[str], str] | None = None,
                outline: Callable[[str, object], dict] | None = None, limiter=None) -> ThreadingHTTPServer:
    """With `stage(tenant_id, pdf bytes)` (indexer.staging) there is POST /upload; with `enqueue(tenant_id, bookmarks)` (indexer.jobs)
    there is POST /bookmarks; with `remove(tenant_id, urls)` there is POST /bookmarks/remove; with `outline(tenant_id, body)` (indexer.outline) there is
    PUT /bookmarks/outline. `cors_origins` are the origins a browser page may call
    from (default: INDEXER_CORS_ORIGINS; none = no CORS headers, 11.147). With `limiter` (indexer.limits.Limiter) every address sent to /bookmarks or
    /bookmarks/remove counts one unit of the account's "jobs" budget and every upload one unit of its "uploads" budget: over it the answer is a 429 (11.211)."""
    allowed = cors.configured() if cors_origins is None else tuple(cors_origins)

    class Handler(SecureHeaders, BaseHTTPRequestHandler):
        timeout = 30  # seconds a client may take to send its request

        def reply(self, status: int, body: dict, extra: dict[str, str] | None = None) -> None:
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
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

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

        def reserve(self, tenant_id: str, meter: str, amount: int):
            """The reservation for `amount` units of a budget: None without a limiter or an amount; False after a 429 was sent (the budget is used up)."""
            if limiter is None or amount < 1:
                return None
            try:
                return limiter.reserve(tenant_id, meter, amount)
            except OverLimit as refused:
                telemetry.note(limited=f"{refused.meter}_{refused.window}")
                self.reply(429, {"error": refused.message(), "retry_after": refused.retry_after, "resets_at": refused.resets_at},
                           extra={"Retry-After": str(refused.retry_after)})
                return False

        def upload(self, tenant_id: str, length: int) -> None:
            reservation = self.reserve(tenant_id, "uploads", 1)
            if reservation is False:
                return
            data = self.rfile.read(length)
            if len(data) != length:
                reservation and limiter.release(reservation)
                return self.reply(400, {"error": "the upload was cut short"})
            try:
                file_id = stage(tenant_id, data, files.name_from_header(self.headers.get(files.NAME_HEADER)))
            except staging.UploadRefused as refused:
                reservation and limiter.release(reservation)  # a file that was not taken does not count
                return self.reply(400, {"error": str(refused)})
            except files.FilesLimit as limit:
                reservation and limiter.release(reservation)
                return self.reply(409, {"error": str(limit)})
            except (Exception, SystemExit) as error:  # S3 or its credentials failing must not stop the server or be told to the caller
                reservation and limiter.release(reservation)
                print(f"upload failed for {tenant_id}: {type(error).__name__}: {str(error)[:200]}", file=sys.stderr, flush=True)
                return self.reply(500, {"error": "internal error"})
            return self.reply(201, {"id": file_id})

        def queue_jobs(self, tenant_id: str, length: int) -> None:
            try:
                body = json.loads(self.rfile.read(length))
            except ValueError:
                return self.reply(400, {"error": "the body is not JSON"})
            listed = body.get("urls" if self.path == "/bookmarks/remove" else "bookmarks") if isinstance(body, dict) else None
            count = len(listed) if isinstance(listed, list) and len(listed) <= JOBS_MAX_PER_REQUEST else 0  # a body that is not a list, or too long, is refused below
            reservation = self.reserve(tenant_id, "jobs", count)
            if reservation is False:
                return
            try:
                if self.path == "/bookmarks/remove":
                    shaped = isinstance(body, dict) and set(body) in ({"urls"}, {"urls", "keep_removed"}) and body.get("keep_removed", True) is True  # keep_removed: only `true` (11.202)
                    ids = (remove(tenant_id, body["urls"], keep_removed=True) if shaped and "keep_removed" in body else remove(tenant_id, body["urls"] if shaped else None))
                else:
                    ids = enqueue(tenant_id, body.get("bookmarks") if isinstance(body, dict) and set(body) == {"bookmarks"} else None)
            except jobs.JobsRefused as refused:
                reservation and limiter.release(reservation)
                return self.reply(400, {"error": str(refused)})
            except (Exception, SystemExit) as error:  # the queue or its credentials failing must not stop the server or be told to the caller
                reservation and limiter.release(reservation)
                print(f"bookmarks failed for {tenant_id}: {type(error).__name__}: {str(error)[:200]}", file=sys.stderr, flush=True)
                return self.reply(500, {"error": "internal error"})
            reservation and limiter.settle(reservation, len(ids))  # addresses the queue did not take (duplicates, refused ones) are given back
            return self.reply(202, {"queued": len(ids), "ids": ids})

        def account_delete(self, tenant_id: str, length: int, token: str) -> None:
            try:
                body = json.loads(self.rfile.read(length))
            except ValueError:
                return self.reply(400, {"error": "the body is not JSON"})
            if body != {"confirm": DELETE_CONFIRMATION}:
                return self.reply(400, {"error": f'send {{"confirm": "{DELETE_CONFIRMATION}"}} to delete everything; this cannot be undone'})
            try:  # first the data job (a failure here leaves the login alone), then the login
                job_id = delete_account(tenant_id, login_deleted=delete_login is not None)
            except (Exception, SystemExit) as error:  # the queue or its credentials failing must not stop the server or be told to the caller
                print(f"account delete failed for {tenant_id}: {type(error).__name__}: {str(error)[:200]}", file=sys.stderr, flush=True)
                return self.reply(500, {"error": "internal error"})
            login = "none"
            if delete_login is not None:
                try:
                    login = "deleted" if delete_login(token) in ("deleted", "gone") else "none"
                except (Exception, SystemExit) as error:
                    print(f"account delete queued for {tenant_id}; login not deleted: {type(error).__name__}: {str(error)[:200]}", file=sys.stderr, flush=True)
                    return self.reply(502, {"error": "your data deletion is queued, but the login could not be deleted: try again", "id": job_id})
            print(f"account delete queued for {tenant_id}; login {login}", file=sys.stderr, flush=True)
            return self.reply(202, {"status": "queued", "id": job_id, "login": login})

        def do_GET(self) -> None:
            """The load balancer's health check: no token, nothing in the reply but "ok". Every other GET is a 404."""
            if self.path == "/health":
                return self.reply(200, {"status": "ok"})
            self.reply(404, {"error": "not found"})

        def do_POST(self) -> None:
            trace = telemetry.start("ingest-api")  # one line per request, for CloudWatch Logs and Metrics (indexer.telemetry): no text in it
            try:
                self.handle_post()
            finally:
                telemetry.finish(trace)

        def caller(self, limit: int) -> tuple[str, str, int] | None:
            """The tenant, the token and the body length of a request that may be served, or None after the error was sent (401, 503, 400, 413)."""
            scheme, _, token = (self.headers.get("Authorization") or "").partition(" ")
            try:
                tenant_id = (authenticate(token.strip()) if authenticate else tenants.resolve(token.strip(), tenants_file)) if scheme == "Bearer" else None
            except AuthUnavailable:
                self.reply(503, {"error": "login check unavailable"})
                return None
            if tenant_id is None:
                self.reply(401, {"error": "unknown token"})
                return None
            telemetry.note(tenant=tenant_id, route=self.path)
            length = self.headers.get("Content-Length", "")
            if not length.isdigit():
                self.reply(400, {"error": "Content-Length is required"})
                return None
            if int(length) > limit:
                self.reply(413, {"error": "request too large"})
                return None
            return tenant_id, token.strip(), int(length)

        def handle_post(self) -> None:
            if {"/upload": stage, "/bookmarks": enqueue, "/bookmarks/remove": remove, "/account/delete": delete_account}.get(self.path) is None:
                return self.reply(404, {"error": "not found"})
            limits = {"/upload": UPLOAD_MAX_BYTES, "/bookmarks": MAX_JOBS_BODY_BYTES, "/bookmarks/remove": MAX_JOBS_BODY_BYTES, "/account/delete": 1024}
            who = self.caller(limits[self.path])
            if who is None:
                return
            tenant_id, token, length = who
            if self.path == "/upload":
                return self.upload(tenant_id, length)
            if self.path == "/account/delete":
                return self.account_delete(tenant_id, length, token)
            return self.queue_jobs(tenant_id, length)

        def do_PUT(self) -> None:
            trace = telemetry.start("ingest-api")
            try:
                self.handle_put()
            finally:
                telemetry.finish(trace)

        def handle_put(self) -> None:
            """PUT /bookmarks/outline: the folders and bookmark names for the web app's list (indexer.outline, 11.194). 200 `{"bookmarks": n, "folders": n}`."""
            if self.path != "/bookmarks/outline" or outline is None:
                return self.reply(404, {"error": "not found"})
            who = self.caller(OUTLINE_MAX_BYTES)
            if who is None:
                return
            tenant_id, _, length = who
            try:
                body = json.loads(self.rfile.read(length))
            except ValueError:
                return self.reply(400, {"error": "the body is not JSON"})
            try:
                counts = outline(tenant_id, body)
            except OutlineRefused as refused:
                return self.reply(400, {"error": str(refused)})
            except (Exception, SystemExit) as error:  # S3 or its credentials failing must not stop the server or be told to the caller
                print(f"outline failed for {tenant_id}: {type(error).__name__}: {str(error)[:200]}", file=sys.stderr, flush=True)
                return self.reply(500, {"error": "internal error"})
            telemetry.note(bookmarks=counts["bookmarks"], folders=counts["folders"])
            return self.reply(200, counts)

    class Server(ThreadingHTTPServer):
        request_queue_size = 128  # connections that may wait to be accepted; the default of 5 refuses a burst

    return Server((host, port), Handler)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--host", default="127.0.0.1", help="the address to listen on; a container passes 0.0.0.0 so the load balancer can reach it")
    args = parser.parse_args()
    from indexer.page_status import make_page_status

    kept = files.make_files()  # the rows of "My files" (11.200); None without INDEXER_FILES_TABLE
    remembered = make_page_status()  # where a removal in the web app is remembered (11.202); None without INDEXER_STATUS_TABLE
    stage, enqueue, outlines = staging.make_staging(kept), jobs.make_jobs(kept, remembered), make_outlines()
    remove = enqueue.remove if enqueue is not None else None
    delete_account = enqueue.delete_tenant if enqueue is not None else None
    print("uploads: " + ("off (INDEXER_STAGING_BUCKET is not set)" if stage is None else "on, POST /upload"), flush=True)
    print("file rows: " + ("off (INDEXER_FILES_TABLE is not set)" if kept is None else "on, a row for every upload"), flush=True)
    print("removals in the web app: " + ("off (INDEXER_STATUS_TABLE is not set)" if remembered is None else "on, remembered in the page status table"), flush=True)
    print("bookmark jobs: " + ("off (INDEXER_JOBS_QUEUE_URL is not set)" if enqueue is None else "on, POST /bookmarks, POST /bookmarks/remove and POST /account/delete"), flush=True)
    if stage is None and enqueue is None:
        raise SystemExit("set INDEXER_STAGING_BUCKET and/or INDEXER_JOBS_QUEUE_URL: there is nothing to serve")
    verifier = make_verifier()
    authenticate = verifier.tenant_of if verifier else None
    if authenticate is None and not tenants.load():
        raise SystemExit("set INDEXER_COGNITO_POOL_ID and INDEXER_COGNITO_CLIENT_ID (there is no local tenants file either, so nobody could log in)")
    print("login: " + ("Cognito user pool (POST /account/delete also deletes the login)" if authenticate else f"local tenants file ({len(tenants.load())} tenants)"), flush=True)
    from indexer.limits import make_limiter

    limiter = make_limiter()
    print("limits: " + ("off (INDEXER_LIMITS_TABLE is not set)" if limiter is None else "on, budgets for bookmark jobs and uploads"), flush=True)
    server = make_server(stage, enqueue, args.port, host=args.host, authenticate=authenticate, remove=remove, delete_account=delete_account,
                         delete_login=verifier.delete_login if verifier else None, outline=outlines.put if outlines else None, limiter=limiter)
    print(f"ingestion API on http://{args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
