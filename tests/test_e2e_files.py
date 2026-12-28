"""End to end: "My files" in the web app (crawler_architecture.md 11.200), in a real Chrome.

What is real: the web app's own files (served by its own serve.mjs, byte for byte; only the API address, the page's CSP for that address and the sign-in are replaced),
the browser's file dialog, the ingestion API (`POST /upload`, `POST /bookmarks/remove`), the query service (`GET /files`), the file rows (DynamoDB, by moto), the staging
code, and the file worker's own handler (it indexes the PDFs and does the removals). What is stood in for: S3, SQS and Pinecone (in memory), Cognito (a sign-in that
returns the token named in the address), and the load balancer (a small router with the same path rules). Each test signs in as its own user.

Needs Playwright and Chrome; the tests are skipped when the browser cannot be started.
"""
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import boto3
import moto
import pytest

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

from indexer import files, ingest_service, jobs, outline, service, staging, urljob, worker  # noqa: E402
from indexer import page_status  # noqa: E402
from indexer.files import FileStore, Recorder, TABLE_SPEC  # noqa: E402
from indexer.page_status import PageStatus  # noqa: E402

import browser_choice  # noqa: E402  (tests/browser_choice.py: E2E_BROWSER=firefox|webkit, Chrome by default)
from test_indexer import FakeCacheBumps, FakeChunker, FakePineconeIndex, FakeVectors, index_page_at, make_pdf  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
WEBAPP = ROOT / "webapp"
TIMEOUT = 15_000
API = "https://api.bookmarkqa.com"


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class MemoryS3:
    """A bucket in memory. Putting a file also puts S3's "object created" notice on the file-jobs queue, as the real bucket does."""

    def __init__(self, notify):
        self.objects, self.notify, self.deleted, self.lock = {}, notify, [], threading.Lock()

    def put_object(self, Bucket, Key, Body, **kwargs):
        with self.lock:
            self.objects[Key] = Body
        self.notify(json.dumps({"Records": [{"eventName": "ObjectCreated:Put", "s3": {"bucket": {"name": Bucket}, "object": {"key": Key}}}]}))

    def get_object(self, Bucket, Key):
        from botocore.exceptions import ClientError

        with self.lock:
            if Key not in self.objects:
                raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
            return {"Body": io.BytesIO(self.objects[Key])}

    def delete_object(self, Bucket, Key):
        with self.lock:
            self.objects.pop(Key, None)
            self.deleted.append(Key)


class MemorySQS:
    def __init__(self):
        self.queues, self.lock = {}, threading.Lock()

    def send_message_batch(self, QueueUrl, Entries):
        with self.lock:
            self.queues.setdefault(QueueUrl, []).extend(entry["MessageBody"] for entry in Entries)
        return {"Successful": [{"Id": entry["Id"]} for entry in Entries]}

    def take(self, queue):
        with self.lock:
            return self.queues[queue].pop(0) if self.queues.get(queue) else None

    def bodies(self, queue):
        with self.lock:
            return list(self.queues.get(queue, []))


def tenant_of(name: str) -> str:
    return "t_" + hashlib.sha1(name.encode()).hexdigest()[:16]


class Router:
    """The load balancer's path rules: uploads, bookmarks and the account go to the ingestion API, everything else to the query service."""

    def __init__(self, ingest_port, query_port):
        class Handler(BaseHTTPRequestHandler):
            def forward(self):
                path = self.path.split("?")[0]
                port = ingest_port if path == "/upload" or path.startswith("/bookmarks") or path.startswith("/account/") else query_port
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else None
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
                headers = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "connection", "content-length")}
                connection.request(self.command, self.path, body=body, headers=headers)
                answer = connection.getresponse()
                data = answer.read()
                self.send_response(answer.status)
                for name, value in answer.getheaders():
                    if name.lower() not in ("transfer-encoding", "connection", "content-length", "server", "date"):
                        self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = forward

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


class World:
    """Everything behind the web page, in this process."""

    def __init__(self, web_origin: str):
        self.client = boto3.client("dynamodb", region_name="us-east-1")
        self.client.create_table(TableName="bookmark-files", **TABLE_SPEC)
        self.store = FileStore(self.client, "bookmark-files")
        self.sqs = MemorySQS()
        self.s3 = MemoryS3(lambda body: self.sqs.send_message_batch("files", [{"Id": "0", "MessageBody": body}]))
        self.index, self.cache = FakePineconeIndex(), FakeCacheBumps()
        self.handle = worker.file_handler(s3=self.s3, bucket="bucket", index=self.index, embedder=FakeVectors(), chunker=FakeChunker(), cache=self.cache, files=self.store,
                                          log=lambda **fields: None)
        self.recorder = Recorder(self.store, lambda **fields: None, "bucket")
        self.real_stage = staging.Staging(self.s3, "bucket", files=self.store)
        self.client.create_table(TableName="bookmark-page-status", **page_status.TABLE_SPEC)  # why a bookmark is not indexed, and the bookmarks removed in the web app (11.202)
        self.status = PageStatus(self.client, "bookmark-page-status")
        self.outlines = outline.Outlines(MemoryS3(lambda body: None), "bucket")  # the bookmark list the extension sends, in memory
        self.vectors = FakeVectors()
        self.url_handle = urljob.url_handler(index=self.index, embedder=self.vectors, chunker=FakeChunker(), cache=self.cache, status=self.status, files=self.store)
        self.removed = outline.removed_reader(self.outlines, self.status.read)
        self.jobs = jobs.Jobs(self.sqs, "urls", files_queue_url="files", files=self.store, status=self.status)
        self.lock, self.active, self.peak, self.delay, self.fail_once, self.revoked, self.unauthorized = threading.Lock(), 0, 0, 0.0, set(), set(), 0
        self.list_fails, self.stages = False, []
        self.login_fails, self.logins_deleted = False, []  # the Cognito login of an account: deleting it can be made to fail (11.203)
        self.ingest = ingest_service.make_server(stage=self.stage, enqueue=self.jobs, remove=self.jobs.remove, port=0, authenticate=self.authenticate,
                                                 cors_origins=(web_origin,), outline=self.outlines.put, delete_account=self.jobs.delete_tenant, delete_login=self.delete_login)
        self.query = service.make_server(lambda question, tenant: {}, port=0, authenticate=self.authenticate, cors_origins=(web_origin,), pages=self.pages_with_removed,
                                         files=self.read_files, outline=outline.reader(self.outlines, self.list_pages, self.status.read))
        for server in (self.ingest, self.query):
            threading.Thread(target=server.serve_forever, daemon=True).start()
        self.router = Router(self.ingest.server_address[1], self.query.server_address[1])

    # what the servers call
    def authenticate(self, token):
        with self.lock:
            if token in self.revoked:
                self.revoked.discard(token)
                self.unauthorized += 1
                return None
        return tenant_of(token[len("TOKEN_"):]) if token.startswith("TOKEN_") else None

    def stage(self, tenant_id, data, name=""):
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.stages.append(name)
        try:
            time.sleep(self.delay)
            if name in self.fail_once:
                self.fail_once.discard(name)
                raise RuntimeError("the bucket is down")
            return self.real_stage(tenant_id, data, name)
        finally:
            with self.lock:
                self.active -= 1

    def list_pages(self, tenant_id):
        return {"urls": sorted({doc["url"] for doc in self.index.namespaces.get(tenant_id, {}).values()}), "truncated": False}

    def delete_login(self, token):
        if self.login_fails:
            raise RuntimeError("cognito is down")
        self.logins_deleted.append(token)
        return "deleted"

    def pages_with_removed(self, tenant_id):
        return {**self.list_pages(tenant_id), "removed": self.removed(tenant_id)}

    def read_files(self, tenant_id):
        if self.list_fails:
            raise RuntimeError("the table is down")
        return files.reader(self.store, self.list_pages)(tenant_id)

    # what a worker does
    def pump(self):
        """Run the file worker over everything on the file-jobs queue: indexes the new files and does the removals."""
        done = 0
        while (body := self.sqs.take("files")) is not None:
            try:
                self.handle(body)
            except Exception as error:  # a failed try: the row says so, as the real worker's hook does
                self.recorder.retry(body, error, 1)
            done += 1
        return done

    def pump_urls(self):
        """Run the url worker over the url-jobs queue: here only the removals matter (the pages are put in the index by `seed`)."""
        done = 0
        while (body := self.sqs.take("urls")) is not None:
            self.url_handle(body)
            done += 1
        return done

    def seed(self, name, pages, folder="Reading"):
        """The extension's bookmark list for this user (the outline), and these pages already indexed: `pages` is {address: title}."""
        tenant = tenant_of(name)
        self.outlines.put(tenant, {"folders": [{"name": folder, "folders": [], "bookmarks": [{"title": title, "url": url} for url, title in pages.items()]}]})
        for url in pages:
            index_page_at(self.index, url, self.vectors, tenant=tenant)

    def in_index(self, name, url):
        return any(doc["url"] == url for doc in self.index.namespaces.get(tenant_of(name), {}).values())

    def chunks_of(self, tenant_id, file_id):
        return [i for i, doc in self.index.namespaces.get(tenant_id, {}).items() if doc["url"] == f"upload://{file_id}"]

    def rows(self, name):
        return self.store.read(tenant_of(name))

    def close(self):
        for server in (self.ingest, self.query, self.router.server):
            server.shutdown()
            server.server_close()


STUB_AUTH = """// The sign-in of the end-to-end test: no Cognito. The address carries the name of the user: /callback?code=alice gives the token TOKEN_alice.
export async function beginLogin() { return `/callback?code=${sessionStorage.getItem("e2e_who") || "alice"}`; }
export async function finishLogin(search) {
  const who = new URLSearchParams(search).get("code") || "alice";
  sessionStorage.setItem("e2e_who", who);
  return { token: `TOKEN_${who}`, expiresAt: Date.now() + 3_600_000 };
}
export function logoutUrl() { return "/"; }
"""


def build_web_copy(target: Path, api_base: str) -> None:
    """The web app as it is, in another folder, with three changes: where the API is, the page's CSP for it (the same address), and the sign-in."""
    for path in WEBAPP.iterdir():
        if path.is_file() and path.suffix in (".js", ".mjs", ".css", ".html"):
            shutil.copy(path, target / path.name)
    config = (target / "config.js").read_text()
    assert f'export const API_BASE = "{API}";' in config
    (target / "config.js").write_text(config.replace(f'export const API_BASE = "{API}";', f'export const API_BASE = "{api_base}";'))
    page = (target / "index.html").read_text()
    assert f"connect-src 'self' {API} " in page
    (target / "index.html").write_text(page.replace(API, api_base))
    (target / "auth.js").write_text(STUB_AUTH)


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        os.environ[name] = "testing"
    os.environ["AWS_DEFAULT_REGION"] = "us-east-1"
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    patch = pytest.MonkeyPatch()
    patch.setattr(worker, "VERIFY_SETTLE_SECONDS", 0.0)
    patch.setattr(urljob, "VERIFY_SETTLE_SECONDS", 0.0)
    web_port = free_port()
    web_origin = f"http://localhost:{web_port}"
    with moto.mock_aws():
        built = World(web_origin)
        folder = tmp_path_factory.mktemp("web")
        build_web_copy(folder, built.router.base)
        process = subprocess.Popen(["node", "serve.mjs"], cwd=folder, env={**os.environ, "PORT": str(web_port)}, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            for _ in range(100):
                try:
                    socket.create_connection(("127.0.0.1", web_port), timeout=0.2).close()
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                pytest.fail("the web app's server did not start")
            built.web, built.web_copy = web_origin, folder
            yield built
        finally:
            process.terminate()
            process.wait(timeout=10)
            built.close()
            patch.undo()


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as playwright:
        try:
            launched = browser_choice.launch(playwright)
        except Exception as error:  # no Chrome here
            pytest.skip(f"Chrome could not be started: {str(error)[:80]}")
        yield launched
        launched.close()


@pytest.fixture
def user(request):
    return "user_" + hashlib.sha1(request.node.name.encode()).hexdigest()[:10]


@pytest.fixture
def page(browser, world, user):
    """A new page, signed in as this test's own user; the console is watched for CSP violations, CORS refusals and script errors."""
    context = browser.new_context(**browser_choice.desktop_options(1100, 900))
    opened = context.new_page()
    opened.set_default_timeout(TIMEOUT)
    problems, uploads = [], []
    opened.on("pageerror", lambda error: problems.append(f"script error: {error}"))
    opened.on("console", lambda message: message.type == "error" and "Failed to load resource" not in message.text and problems.append(f"console: {message.text}"))
    opened.on("request", lambda request: request.method == "POST" and request.url.endswith("/upload") and uploads.append(request))
    opened.uploads = uploads
    opened.goto(f"{world.web}/callback?code={user}")
    expect(opened.locator("#app")).to_be_visible()
    yield opened
    context.close()
    assert problems == []


def open_files(page):
    page.click("#show-files")
    expect(page.locator("#files-panel")).to_be_visible()
    expect(page.locator("#files-summary")).not_to_have_text("Loading…")


# ---- files to upload ----

def pdf(folder: Path, name: str, n: int = 1) -> Path:
    """A real PDF; a different n gives a different size, so two files are never taken for the same file."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(make_pdf([(f"Heading {n}", True), (f"Text number {n} " + "word " * (n * 7), False)], title=f"Title {n}"))
    return path


def choose_files(page, paths, button="#upload-files"):
    with page.expect_file_chooser() as chooser:
        page.click(button)
    chooser.value.set_files([str(path) for path in paths] if isinstance(paths, list) else str(paths))
    return chooser.value


def settle(page, world, expected_in_knowledge):
    """Let the file worker run, and ask for the list again until it shows what is in the knowledge base."""
    world.pump()
    page.click("#refresh-files")
    expect(page.locator("#files-body .badge.indexed")).to_have_count(expected_in_knowledge)


def names(page):
    return [text.strip() for text in page.locator("#files-body .file-name").all_inner_texts()]


def row(page, name):
    return page.locator("#files-body .file-row").filter(has_text=name)


# ---- the tests ----

def test_the_upload_button_opens_the_browsers_file_dialog_and_the_files_end_up_in_your_knowledge(page, world, user, tmp_path):
    open_files(page)
    expect(page.locator("#files-summary")).to_have_text("No files yet. You can have at most 200.")
    assert page.get_attribute("#files-input", "accept") == ".pdf,application/pdf" and page.get_attribute("#files-input", "multiple") is not None
    chooser = choose_files(page, [pdf(tmp_path, f"paper{n}.pdf", n) for n in (1, 2, 3)])
    assert chooser.is_multiple()  # the browser's own dialog, for several files
    expect(page.locator("#uploads-summary")).to_have_text("3 of 3 uploaded")
    expect(page.locator("#uploads-body")).to_contain_text("uploaded: now being indexed")
    expect(page.locator("#files-body .file-row")).to_have_count(3)
    expect(page.locator("#files-body .badge.waiting")).to_have_count(3)  # stored, not indexed yet
    assert sorted(names(page)) == ["paper1.pdf", "paper2.pdf", "paper3.pdf"]
    assert len(page.uploads) == 3 and all(r.headers["content-type"] == "application/pdf" for r in page.uploads)
    settle(page, world, 3)
    expect(page.locator("#files-summary")).to_have_text("3 files (at most 200) · 3 in your knowledge base · 0 waiting to be indexed · 0 failed to index")
    assert sorted(r["name"] for r in world.rows(user)) == ["paper1.pdf", "paper2.pdf", "paper3.pdf"]
    assert {r["title"] for r in world.rows(user)} == {"Title 1", "Title 2", "Title 3"}
    assert not any(key.startswith("staging/") for key in world.s3.objects)  # the PDF itself is not kept after indexing


def test_a_folder_of_pdfs_is_uploaded_with_its_sub_folders_and_the_systems_own_files_are_ignored(page, world, user, tmp_path):
    folder = tmp_path / "Papers"
    pdf(folder, "a.pdf", 1)
    pdf(folder / "sub", "b.pdf", 2)
    pdf(folder / "sub" / "deeper", "c.pdf", 3)
    (folder / ".DS_Store").write_bytes(b"\x00\x00junk")
    (folder / "sub" / "Thumbs.db").write_bytes(b"junk")
    (folder / "._a.pdf").write_bytes(b"junk")
    open_files(page)
    choose_files(page, folder, "#upload-folder")
    assert page.get_attribute("#folder-input", "webkitdirectory") is not None
    expect(page.locator("#uploads-summary")).to_have_text("3 of 3 uploaded")
    expect(page.locator("#files-notice")).to_be_hidden()
    settle(page, world, 3)
    assert sorted(names(page)) == ["a.pdf", "b.pdf", "c.pdf"]  # the file's own name; the folder's name is kept nowhere
    assert len(page.uploads) == 3 and "Papers" not in json.dumps([r["name"] for r in world.rows(user)])


def test_a_folder_with_one_unsupported_file_is_refused_whole_and_nothing_is_sent(page, world, user, tmp_path):
    folder = tmp_path / "Mixed"
    pdf(folder, "a.pdf", 1)
    pdf(folder, "b.pdf", 2)
    (folder / "notes.txt").write_text("not a pdf")
    pdf(folder / "inner", "c.pdf", 3)
    (folder / "inner" / "slides.pptx").write_bytes(b"PK")
    open_files(page)
    choose_files(page, folder, "#upload-folder")
    expect(page.locator("#files-notice")).to_be_visible()
    text = page.inner_text("#files-notice")
    assert "it holds 2 files that are not PDFs" in text and "Mixed/notes.txt" in text and "Mixed/inner/slides.pptx" in text
    assert page.locator("#uploads").is_hidden() and page.uploads == []
    assert world.rows(user) == [] and world.s3.objects == {}  # not one of the good files went up
    fixed = tmp_path / "Fixed"
    pdf(fixed, "a.pdf", 1)  # after fixing it, choosing a folder again works (the chooser forgets the old choice)
    choose_files(page, fixed, "#upload-folder")
    expect(page.locator("#uploads-summary")).to_have_text("1 of 1 uploaded")
    expect(page.locator("#files-notice")).to_be_hidden()


def test_a_folder_with_nothing_but_the_systems_own_files_is_refused(page, world, user, tmp_path):
    if browser_choice.NAME == "webkit":
        pytest.skip("WebKit leaves hidden files out of a folder itself: the list is empty and no change event fires, so there is nothing to refuse")
    open_files(page)
    folder = tmp_path / "Empty"
    folder.mkdir()
    (folder / ".DS_Store").write_bytes(b"x")
    choose_files(page, folder, "#upload-folder")
    expect(page.locator("#files-notice")).to_have_text("The folder has no files to upload.")
    assert page.uploads == [] and world.rows(user) == []


def test_files_that_are_not_pdfs_are_left_out_and_the_pdfs_go_and_a_file_already_listed_is_skipped(page, world, user, tmp_path):
    open_files(page)
    good, other = pdf(tmp_path, "good.pdf", 1), pdf(tmp_path, "other.pdf", 2)
    text = tmp_path / "notes.txt"
    text.write_text("hello")
    choose_files(page, [good, text, other])
    expect(page.locator("#uploads-summary")).to_have_text("2 of 2 uploaded")
    expect(page.locator("#files-notice")).to_have_text("Left out: notes.txt (not a PDF).")
    expect(page.locator("#files-body .file-row")).to_have_count(2)
    choose_files(page, [good, pdf(tmp_path, "third.pdf", 3)])  # good.pdf is listed already (same name, same size)
    expect(page.locator("#files-notice")).to_have_text("Left out: good.pdf (already in your files).")
    expect(page.locator("#files-body .file-row")).to_have_count(3)
    assert len(page.uploads) == 3  # the duplicate never went up
    settle(page, world, 3)


def test_a_file_the_server_refuses_shows_why_with_no_try_again_and_the_others_still_go(page, world, user, tmp_path):
    open_files(page)
    fake = tmp_path / "fake.pdf"
    fake.write_text("this is not a pdf")  # the name says PDF, the bytes do not
    choose_files(page, [pdf(tmp_path, "real1.pdf", 1), fake, pdf(tmp_path, "real2.pdf", 2)])
    expect(page.locator("#uploads-summary")).to_have_text("2 of 3 uploaded · 1 refused")
    refused = page.locator("#uploads-body .upload-row").filter(has_text="fake.pdf")
    expect(refused).to_contain_text("refused")
    expect(refused).to_contain_text("only PDF files are accepted")
    expect(refused.locator("button")).to_have_count(0)
    expect(page.locator("#files-body .file-row")).to_have_count(2)
    page.click("#clear-uploads")
    expect(page.locator("#uploads")).to_be_hidden()  # everything finished was cleared
    assert "fake.pdf" not in [r["name"] for r in world.rows(user)]


def test_uploads_go_three_at_a_time_and_all_of_them_arrive(page, world, user, tmp_path):
    open_files(page)
    world.delay, world.peak = 0.4, 0
    try:
        choose_files(page, [pdf(tmp_path, f"f{n}.pdf", n) for n in range(1, 9)])
        expect(page.locator("#uploads-summary")).to_contain_text("still to send")  # while it goes, the rest wait
        expect(page.locator("#uploads-summary")).to_have_text("8 of 8 uploaded")
    finally:
        world.delay = 0.0
    assert world.peak == 3  # three at once, never more (user, 2026-12-26)
    expect(page.locator("#files-body .file-row")).to_have_count(8)
    settle(page, world, 8)


def test_a_failed_upload_can_be_tried_again_and_does_not_stop_the_others(page, world, user, tmp_path):
    open_files(page)
    world.fail_once.add("flaky.pdf")
    choose_files(page, [pdf(tmp_path, "ok1.pdf", 1), pdf(tmp_path, "flaky.pdf", 2), pdf(tmp_path, "ok2.pdf", 3)])
    expect(page.locator("#uploads-summary")).to_have_text("2 of 3 uploaded · 1 failed")
    flaky = page.locator("#uploads-body .upload-row").filter(has_text="flaky.pdf")
    expect(flaky).to_contain_text("internal error")  # the server's own words, nothing of the inside
    assert "bucket" not in flaky.inner_text()
    expect(page.locator("#files-body .file-row")).to_have_count(2)
    flaky.locator("button", has_text="Try again").click()
    expect(page.locator("#uploads-summary")).to_have_text("3 of 3 uploaded")
    expect(page.locator("#files-body .file-row")).to_have_count(3)
    assert world.stages.count("flaky.pdf") == 2
    assert [r["name"] for r in world.rows(user)].count("flaky.pdf") == 1  # the failed try left no row behind


def test_a_choice_that_does_not_fit_in_the_most_files_there_can_be_is_refused_in_the_browser(page, world, user, tmp_path):
    original = world.store.max_files
    world.store.max_files = 4
    try:
        open_files(page)  # the list tells the page the limit: 4
        choose_files(page, [pdf(tmp_path, f"a{n}.pdf", n) for n in (1, 2, 3)])
        expect(page.locator("#uploads-summary")).to_have_text("3 of 3 uploaded")
        expect(page.locator("#files-summary")).to_contain_text("3 files (at most 4)")
        choose_files(page, [pdf(tmp_path, "b1.pdf", 4), pdf(tmp_path, "b2.pdf", 5)])
        expect(page.locator("#files-notice")).to_contain_text("You have 3 files and can have at most 4: there is room for 1 more, and you chose 2.")
        assert len(page.uploads) == 3  # refused in the browser: nothing was sent
        assert world.store.count(tenant_of(user)) == 3
    finally:
        world.store.max_files = original


def test_the_server_refuses_what_does_not_fit_even_when_the_page_did_not_know_and_the_rest_is_not_sent(page, world, user, tmp_path):
    original = world.store.max_files
    world.store.max_files = 10
    try:
        open_files(page)  # the page believes there is room for 10
        choose_files(page, [pdf(tmp_path, f"a{n}.pdf", n) for n in (1, 2, 3)])
        expect(page.locator("#uploads-summary")).to_have_text("3 of 3 uploaded")
        expect(page.locator("#files-summary")).to_contain_text("3 files (at most 10)")  # the page reloads its list when the uploads end: wait for that (11.257)
        world.store.max_files = 3  # now the server is full, and the page does not know
        page.click("#clear-uploads")
        choose_files(page, [pdf(tmp_path, f"b{n}.pdf", 10 + n) for n in range(1, 6)])
        expect(page.locator("#uploads-summary")).to_have_text("0 of 5 uploaded · 5 refused")
        expect(page.locator("#uploads-body")).to_contain_text("you have 3 files, the most there can be: delete some first")
        expect(page.locator("#uploads-body")).to_contain_text("not sent:")  # the two that were still waiting were never sent
        assert len(page.uploads) == 3 + 3  # three at the start, and only the first three of the five
        assert world.store.count(tenant_of(user)) == 3
    finally:
        world.store.max_files = original


def test_deleting_files_asks_first_and_the_file_worker_removes_what_was_chosen(page, world, user, tmp_path):
    open_files(page)
    choose_files(page, [pdf(tmp_path, f"f{n}.pdf", n) for n in (1, 2, 3, 4)])
    expect(page.locator("#uploads-summary")).to_have_text("4 of 4 uploaded")
    settle(page, world, 4)
    ids = {r["name"]: r["id"] for r in world.rows(user)}
    tenant = tenant_of(user)
    assert all(world.chunks_of(tenant, file_id) for file_id in ids.values())
    expect(page.locator("#delete-files")).to_be_disabled()
    row(page, "f1.pdf").locator("input").check()
    row(page, "f3.pdf").locator("input").check()
    expect(page.locator("#delete-files")).to_have_text("Delete selected (2)")
    page.click("#delete-files")
    expect(page.locator("#files-confirm")).to_be_visible()
    expect(page.locator("#files-confirm-text")).to_have_text("Delete 2 files? They will be removed from your knowledge base.")
    page.click("#cancel-delete")  # no: nothing happens
    expect(page.locator("#files-confirm")).to_be_hidden()
    assert not any("remove_url" in body for body in world.sqs.bodies("files")) and len(world.rows(user)) == 4
    page.click("#delete-files")
    page.click("#confirm-delete")
    expect(page.locator("#files-notice")).to_contain_text("Removing 2 files.")
    expect(page.locator("#files-body .badge.removing")).to_have_count(2)  # "being removed" until the worker has done it
    expect(row(page, "f1.pdf").locator("input")).to_be_disabled()
    expect(page.locator("#delete-files")).to_have_text("Delete selected (0)")
    removals = [json.loads(body) for body in world.sqs.bodies("files") if "remove_url" in body]
    assert sorted(m["remove_url"] for m in removals) == sorted(f"upload://{ids[n]}" for n in ("f1.pdf", "f3.pdf"))
    assert not any("upload://" in body for body in world.sqs.bodies("urls"))  # the file worker removes uploads, the url-worker never sees them
    world.pump()
    page.click("#refresh-files")
    expect(page.locator("#files-body .file-row")).to_have_count(2)
    assert sorted(names(page)) == ["f2.pdf", "f4.pdf"]
    assert not world.chunks_of(tenant, ids["f1.pdf"]) and not world.chunks_of(tenant, ids["f3.pdf"])  # gone from the knowledge base
    assert world.chunks_of(tenant, ids["f2.pdf"]) and world.chunks_of(tenant, ids["f4.pdf"])  # the others stay
    expect(page.locator("#files-summary")).to_have_text("2 files (at most 200) · 2 in your knowledge base · 0 waiting to be indexed · 0 failed to index")


def test_select_all_deletes_everything_and_the_selection_survives_a_refresh(page, world, user, tmp_path):
    open_files(page)
    choose_files(page, [pdf(tmp_path, f"s{n}.pdf", n) for n in (1, 2, 3)])
    expect(page.locator("#uploads-summary")).to_have_text("3 of 3 uploaded")
    settle(page, world, 3)
    all_box = page.locator("#files-select-all")
    all_box.check()
    expect(page.locator("#delete-files")).to_have_text("Delete selected (3)")
    assert page.locator("#files-body input:checked").count() == 3
    row(page, "s2.pdf").locator("input").uncheck()
    expect(page.locator("#delete-files")).to_have_text("Delete selected (2)")
    assert page.eval_on_selector("#files-select-all", "e => e.indeterminate") is True and not all_box.is_checked()
    page.click("#refresh-files")  # a refresh by hand starts again from the server's list; the choice is kept for files that are still there
    expect(page.locator("#files-body .file-row")).to_have_count(3)
    expect(page.locator("#delete-files")).to_have_text("Delete selected (2)")
    assert not row(page, "s2.pdf").locator("input").is_checked() and row(page, "s1.pdf").locator("input").is_checked()
    all_box.check()
    page.click("#delete-files")
    expect(page.locator("#files-confirm-text")).to_have_text("Delete 3 files? They will be removed from your knowledge base.")
    page.click("#confirm-delete")
    expect(page.locator("#files-body .badge.removing")).to_have_count(3)
    world.pump()
    page.click("#refresh-files")
    expect(page.locator("#files-body .empty-note")).to_have_text("No files yet. Use “Upload files…” or “Upload folder…”.")
    expect(page.locator("#files-bar")).to_be_hidden()
    assert world.rows(user) == [] and world.index.namespaces.get(tenant_of(user), {}) == {}


def test_more_than_a_hundred_files_are_removed_in_groups_and_all_of_them_go(page, world, user):
    tenant, original = tenant_of(user), world.store.max_files
    world.store.max_files = 1000
    try:
        for n in range(130):  # made through the staging code itself, not through the browser: 130 files already indexed
            world.real_stage(tenant, make_pdf([(f"Heading {n}", True), (f"Text {n} " + "word " * (n + 5), False)]), f"bulk{n:03}.pdf")
        world.pump()
        open_files(page)
        expect(page.locator("#files-body .file-row")).to_have_count(130)
        page.locator("#files-select-all").check()
        expect(page.locator("#delete-files")).to_have_text("Delete selected (130)")
        page.click("#delete-files")
        page.click("#confirm-delete")
        expect(page.locator("#files-body .badge.removing")).to_have_count(130)
        removals = [json.loads(body) for body in world.sqs.bodies("files") if "remove_url" in body]
        assert len(removals) == 130 and len({m["remove_url"] for m in removals}) == 130
        world.pump()
        page.click("#refresh-files")
        expect(page.locator("#files-body .file-row")).to_have_count(0)
        assert world.index.namespaces.get(tenant, {}) == {} and world.rows(user) == []
    finally:
        world.store.max_files = original


def test_a_file_name_that_looks_like_markup_is_shown_as_text_and_runs_nothing(page, world, user, tmp_path):
    open_files(page)
    hostile = "<img src=x onerror=window.pwned=1>.pdf"
    choose_files(page, [pdf(tmp_path, hostile, 1), pdf(tmp_path, "Prix € – 日本語.pdf", 2), pdf(tmp_path, "\u202etxt.fdp.pdf", 3)])
    expect(page.locator("#uploads-summary")).to_have_text("3 of 3 uploaded")
    settle(page, world, 3)
    assert hostile in names(page) and "Prix € – 日本語.pdf" in names(page)
    assert page.locator("#files-body img, #uploads-body img").count() == 0
    assert page.evaluate("window.pwned") is None
    assert "txt.fdp.pdf" in names(page) and not any("\u202e" in n for n in names(page))  # an override character is not kept
    assert any(r["name"] == hostile for r in world.rows(user))


def test_another_users_files_are_never_shown(page, world, user, tmp_path, browser):
    open_files(page)
    choose_files(page, [pdf(tmp_path, "mine.pdf", 1)])
    expect(page.locator("#uploads-summary")).to_have_text("1 of 1 uploaded")
    settle(page, world, 1)
    other = browser.new_context().new_page()
    other.set_default_timeout(TIMEOUT)
    try:
        other.goto(f"{world.web}/callback?code={user}_other")
        other.click("#show-files")
        expect(other.locator("#files-summary")).to_have_text("No files yet. You can have at most 200.")
        choose_files(other, [pdf(tmp_path / "o", "theirs.pdf", 2)])
        expect(other.locator("#uploads-summary")).to_have_text("1 of 1 uploaded")
        expect(other.locator("#files-body .file-row")).to_have_count(1)
        assert names(other) == ["theirs.pdf"] and names(page) == ["mine.pdf"]
        page.click("#refresh-files")
        expect(page.locator("#files-body .file-row")).to_have_count(1)
        assert names(page) == ["mine.pdf"]
    finally:
        other.context.close()


def test_the_list_refreshes_by_itself_while_files_are_waiting_to_be_indexed(page, world, user, tmp_path):
    open_files(page)
    choose_files(page, [pdf(tmp_path, "x1.pdf", 1), pdf(tmp_path, "x2.pdf", 2)])
    expect(page.locator("#uploads-summary")).to_have_text("2 of 2 uploaded")
    expect(page.locator("#files-body .badge.waiting")).to_have_count(2)
    assert "refreshing every 10 s" in page.inner_text("#files-summary")
    world.pump()  # the worker finishes; nobody presses anything
    expect(page.locator("#files-body .badge.indexed")).to_have_count(2, timeout=20_000)
    expect(page.locator("#files-summary")).not_to_contain_text("refreshing")  # nothing is left to wait for: the refreshing stops


def test_a_failed_file_is_shown_with_its_reason_and_can_be_deleted(page, world, user, tmp_path):
    open_files(page)
    bad = tmp_path / "scan.pdf"
    bad.write_bytes(b"%PDF-1.4 this starts like a PDF but is not one")  # passes the first-bytes check, fails when read
    choose_files(page, [bad, pdf(tmp_path, "fine.pdf", 1)])
    expect(page.locator("#uploads-summary")).to_have_text("2 of 2 uploaded")
    world.pump()
    page.click("#refresh-files")
    expect(page.locator("#files-body .badge.failed")).to_have_count(1)
    expect(row(page, "scan.pdf")).to_contain_text("the PDF could not be read")
    expect(page.locator("#files-summary")).to_contain_text("1 in your knowledge base · 0 waiting to be indexed · 1 failed to index")
    row(page, "scan.pdf").locator("input").check()
    page.click("#delete-files")
    page.click("#confirm-delete")
    expect(page.locator("#files-body .badge.removing")).to_have_count(1)  # the removal is queued: now the worker may run
    world.pump()
    page.click("#refresh-files")
    expect(page.locator("#files-body .file-row")).to_have_count(1)
    assert names(page) == ["fine.pdf"]


def test_a_list_that_cannot_be_read_says_so_and_asking_again_works(page, world, user):
    world.list_fails = True
    try:
        page.click("#show-files")
        expect(page.locator("#files-summary")).to_have_text("internal error")
        expect(page.locator("#files-bar")).to_be_hidden()
    finally:
        world.list_fails = False
    page.click("#refresh-files")
    expect(page.locator("#files-summary")).to_have_text("No files yet. You can have at most 200.")


def test_a_sign_in_that_ended_sends_the_user_to_sign_in_again(page, world, user, tmp_path):
    open_files(page)
    world.revoked.add(f"TOKEN_{user}")  # the server stops knowing the token, once
    choose_files(page, [pdf(tmp_path, "late.pdf", 1)])
    deadline = time.time() + 15
    while world.unauthorized == 0 and time.time() < deadline:
        time.sleep(0.05)
    assert world.unauthorized == 1
    page.wait_for_function("() => document.getElementById('files-panel').hidden")  # the page started again: signed in anew, back at the chat
    expect(page.locator("#app")).to_be_visible()
    assert world.rows(user) == []  # the file did not get in
    open_files(page)
    choose_files(page, [pdf(tmp_path, "late.pdf", 1)])  # and now it works
    expect(page.locator("#uploads-summary")).to_have_text("1 of 1 uploaded")


def test_my_files_my_bookmarks_and_the_chat_take_turns_in_the_main_area(page, world, user):
    open_files(page)
    expect(page.locator("#bookmarks-panel")).to_be_hidden()
    page.click("#show-bookmarks")
    expect(page.locator("#bookmarks-panel")).to_be_visible()
    expect(page.locator("#files-panel")).to_be_hidden()
    page.click("#show-files")
    expect(page.locator("#files-panel")).to_be_visible()
    expect(page.locator("#bookmarks-panel")).to_be_hidden()
    page.click("#close-files")
    expect(page.locator("#files-panel")).to_be_hidden()
    expect(page.locator("#composer")).to_be_visible()
    page.click("#show-files")
    page.click("#new-chat")
    expect(page.locator("#files-panel")).to_be_hidden()
    assert "showing-files" not in (page.get_attribute(".main", "class") or "")


def test_uploads_keep_going_when_the_panel_is_closed_and_show_up_when_it_is_opened_again(page, world, user, tmp_path):
    open_files(page)
    world.delay = 0.3
    try:
        choose_files(page, [pdf(tmp_path, f"g{n}.pdf", n) for n in range(1, 5)])
        page.click("#close-files")
        expect(page.locator("#files-panel")).to_be_hidden()
        deadline = time.time() + 15
        while len(world.rows(user)) < 4 and time.time() < deadline:
            time.sleep(0.1)
        assert len(world.rows(user)) == 4
    finally:
        world.delay = 0.0
    page.click("#show-files")
    expect(page.locator("#uploads-summary")).to_have_text("4 of 4 uploaded")
    expect(page.locator("#files-body .file-row")).to_have_count(4)


def test_the_web_app_that_was_tested_is_the_real_one(world):
    """Only the API address, the page's CSP for it and the sign-in differ from the files in webapp/."""
    changed = {"config.js", "index.html", "auth.js"}
    for path in WEBAPP.iterdir():
        if path.is_file() and path.suffix in (".js", ".mjs", ".css", ".html"):
            copy = world.web_copy / path.name
            assert copy.exists(), path.name
            if path.name not in changed:
                assert copy.read_bytes() == path.read_bytes(), path.name
    for name in ("app.js", "files_view.js", "uploader.js", "api.js", "style.css"):
        assert (world.web_copy / name).read_bytes() == (WEBAPP / name).read_bytes()
    assert (world.web_copy / "index.html").read_text().replace(world.router.base, API) == (WEBAPP / "index.html").read_text()
    assert (world.web_copy / "config.js").read_text().replace(world.router.base, API) == (WEBAPP / "config.js").read_text()


# ---- removing bookmarks from "My bookmarks" (11.202) ----

A, B, C = "https://a.example/guide", "https://b.example/notes", "https://c.example/paper"
FAILED_PAGE = "https://d.example/broken"


def extension(world, user, bookmarks, state=None, retry=False, now=None):
    """One check of the real extension code against the real servers; returns what it sent and the memory it kept."""
    done = subprocess.run(["node", str(ROOT / "extension" / "tests" / "removed_driver.mjs")], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "API_URL": world.router.base, "API_TOKEN": f"TOKEN_{user}", "BOOKMARKS": json.dumps(bookmarks), "STATE": json.dumps(state) if state else "",
                               "RETRY": "1" if retry else "", "NOW": str(now or int(time.time() * 1000))})
    assert done.returncode == 0, done.stderr[-800:]
    return json.loads(done.stdout)


def open_bookmarks(page):
    page.click("#show-bookmarks")
    expect(page.locator("#bookmarks-panel")).to_be_visible()
    expect(page.locator("#bookmarks-summary")).not_to_have_text("Loading…")


def bookmark(page, title):
    return page.locator("#bookmarks-body .bookmark").filter(has_text=title)


def test_removing_bookmarks_asks_first_the_url_worker_removes_them_and_the_extension_does_not_send_them_again(page, world, user):
    world.seed(user, {A: "Guide A", B: "Notes B", C: "Paper C"})
    tenant = tenant_of(user)
    open_bookmarks(page)
    expect(page.locator("#bookmarks-body .badge.indexed")).to_have_count(3)
    expect(page.locator("#remove-bookmarks")).to_be_disabled()
    bookmark(page, "Guide A").locator("input").check()
    bookmark(page, "Notes B").locator("input").check()
    expect(page.locator("#remove-bookmarks")).to_have_text("Remove selected (2)")
    page.click("#remove-bookmarks")
    expect(page.locator("#bookmarks-confirm-text")).to_have_text("Remove 2 bookmarks from your knowledge base? They stay in your browser; the extension will not send them again.")
    page.click("#cancel-remove")  # no: nothing happens
    expect(page.locator("#bookmarks-confirm")).to_be_hidden()
    assert world.sqs.bodies("urls") == [] and world.status.read(tenant) == {}
    page.click("#remove-bookmarks")
    page.click("#confirm-remove")
    expect(page.locator("#bookmarks-notice")).to_contain_text("Removing 2 bookmarks from your knowledge base.")
    expect(page.locator("#bookmarks-body .badge.removing")).to_have_count(2)  # still in the index until the worker has run
    expect(page.locator("#remove-bookmarks")).to_have_text("Remove selected (0)")
    messages = [json.loads(b) for b in world.sqs.bodies("urls")]
    assert sorted(m["remove_url"] for m in messages) == [A, B] and all(m["keep_removed"] is True for m in messages)
    assert {row["state"] for row in world.status.read(tenant).values()} == {"removed"} and len(world.status.read(tenant)) == 2
    assert world.in_index(user, A) and world.in_index(user, B)
    world.pump_urls()
    page.click("#refresh-bookmarks")
    expect(page.locator("#bookmarks-body .badge.removed")).to_have_count(2)
    expect(bookmark(page, "Guide A")).to_contain_text("removed by you · stays in your browser")
    expect(bookmark(page, "Guide A").locator("input")).to_have_count(0)  # nothing more to remove there
    expect(page.locator("#bookmarks-summary")).to_contain_text("1 in your knowledge base")
    expect(page.locator("#bookmarks-summary")).to_contain_text("2 removed by you")
    assert not world.in_index(user, A) and not world.in_index(user, B) and world.in_index(user, C)
    assert {o.get_attribute("value") for o in page.locator("#bookmarks-filter option").all()} >= {"all", "indexed", "removed"}
    # the extension, with the bookmarks all still in the browser: a lost memory, then the retry button, then ordinary checks: nothing is sent
    first = extension(world, user, [A, B, C])
    assert first["calls"] == [] and sorted(first["state"]["removed"]) == [A, B]
    again = extension(world, user, [A, B, C], first["state"], retry=True)
    assert again["calls"] == [] and again["result"]["retry"]["missing"] == 0
    third = extension(world, user, [A, B, C], again["state"])
    assert third["calls"] == []
    # the bookmark A is deleted in the browser: the extension removes it for good (no flag), the server forgets the removal, B stays removed
    fourth = extension(world, user, [B, C], third["state"])
    assert fourth["calls"] == [["/bookmarks/remove", [A]]] and fourth["state"]["removed"] == [B]
    assert [json.loads(b).get("keep_removed") for b in world.sqs.bodies("urls")] == [None]
    world.pump_urls()
    assert set(world.status.read(tenant)) == {page_status.page_key(B)}


def test_the_page_list_the_extension_reads_says_which_pages_were_removed_and_only_this_users(page, world, user):
    world.seed(user, {A: "Guide A", C: "Paper C"})
    world.seed(f"{user}_other", {A: "Guide A", B: "Notes B"})
    open_bookmarks(page)
    bookmark(page, "Guide A").locator("input").check()
    page.click("#remove-bookmarks")
    page.click("#confirm-remove")
    expect(page.locator("#bookmarks-body .badge.removing")).to_have_count(1)
    world.pump_urls()
    listing = extension(world, user, [A, C])["state"]
    assert listing["removed"] == [A]
    assert extension(world, f"{user}_other", [A, B])["state"]["removed"] == []  # the other user's A is theirs
    assert world.in_index(f"{user}_other", A)


def test_select_all_takes_what_the_list_shows_and_only_what_is_in_the_knowledge(page, world, user):
    world.seed(user, {A: "Guide A", B: "Notes B", C: "Paper C"})
    open_bookmarks(page)
    expect(page.locator("#bookmarks-body .badge.indexed")).to_have_count(3)
    page.fill("#bookmarks-search", "paper")  # only C is shown
    expect(page.locator("#bookmarks-body .bookmark")).to_have_count(1)
    page.locator("#bookmarks-select-all").check()
    expect(page.locator("#remove-bookmarks")).to_have_text("Remove selected (1)")
    page.fill("#bookmarks-search", "")
    expect(page.locator("#bookmarks-body .bookmark")).to_have_count(3)
    assert page.locator("#bookmarks-body input:checked").count() == 1 and page.eval_on_selector("#bookmarks-select-all", "e => e.indeterminate") is True
    page.locator("#bookmarks-select-all").check()
    expect(page.locator("#remove-bookmarks")).to_have_text("Remove selected (3)")
    page.locator("#bookmarks-select-all").uncheck()
    expect(page.locator("#remove-bookmarks")).to_have_text("Remove selected (0)")
    assert world.sqs.bodies("urls") == []


def test_a_page_that_failed_to_index_has_no_checkbox_and_a_failed_removal_says_so(page, world, user):
    world.seed(user, {A: "Guide A"})
    tenant = tenant_of(user)
    world.outlines.put(tenant, {"folders": [{"name": "Reading", "folders": [], "bookmarks": [{"title": "Guide A", "url": A}, {"title": "Broken D", "url": FAILED_PAGE}]}]})
    world.status.failed(tenant, FAILED_PAGE, "the page needs a login", 1)
    open_bookmarks(page)
    expect(bookmark(page, "Broken D")).to_contain_text("failed to index")
    expect(bookmark(page, "Broken D").locator("input")).to_have_count(0)
    bookmark(page, "Guide A").locator("input").check()
    original = world.jobs.status
    try:
        world.jobs.status = type("Down", (), {"removed": lambda self, *a: (_ for _ in ()).throw(RuntimeError("dynamodb down")), "clear": lambda self, *a, **k: None})()
        page.click("#remove-bookmarks")
        page.click("#confirm-remove")
        expect(page.locator("#bookmarks-notice")).to_have_text("Not everything could be removed: internal error. The list shows what is left.")
    finally:
        world.jobs.status = original
    assert world.sqs.bodies("urls") == [] and world.in_index(user, A)  # nothing was queued and nothing removed
    expect(bookmark(page, "Guide A").locator(".badge.indexed")).to_have_count(1)


# ---- Delete my account (11.203) ----

WORDS = "delete my account and all my data"


def open_account(page):
    page.click("#account-menu-button")  # the account menu holds sign out and delete (11.269)
    page.click("#show-account")
    expect(page.locator("#account-panel")).to_be_visible()
    expect(page.locator("#confirm-delete-account")).to_be_disabled()


def deletion_jobs(world, user):
    """The deletion jobs of this test's user (the world is shared by the tests of the module)."""
    return [m for m in (json.loads(b) for b in world.sqs.bodies("urls")) if m.get("delete_tenant") and m["tenant_id"] == tenant_of(user)]


def test_delete_my_account_needs_the_exact_words_and_cancel_changes_nothing(page, world, user):
    seen = []
    page.on("request", lambda request: request.method == "POST" and "/account/delete" in request.url and seen.append(request))
    open_account(page)
    expect(page.locator("#account-panel")).to_contain_text("This cannot be undone")
    expect(page.locator("#account-panel")).to_contain_text("The bookmarks in your browser are not touched")
    expect(page.locator("#show-bookmarks")).to_be_visible()  # the rest of the sidebar stays
    expect(page.locator(".messages")).to_be_hidden()
    for wrong in ("delete my account", WORDS.upper(), WORDS + "!", WORDS.replace(" ", "  ")):
        page.fill("#delete-account-text", wrong)
        expect(page.locator("#confirm-delete-account")).to_be_disabled()
    page.fill("#delete-account-text", f"  {WORDS}  ")
    expect(page.locator("#confirm-delete-account")).to_be_enabled()
    page.fill("#delete-account-text", WORDS[:-1])
    expect(page.locator("#confirm-delete-account")).to_be_disabled()
    page.click("#confirm-delete-account", force=True)  # a disabled button does nothing
    page.click("#cancel-delete-account")
    expect(page.locator("#account-panel")).to_be_hidden()
    open_account(page)
    expect(page.locator("#delete-account-text")).to_have_value("")  # the words are not kept
    assert seen == [] and deletion_jobs(world, user) == [] and world.logins_deleted.count(f"TOKEN_{user}") == 0


def test_delete_my_account_queues_the_deletion_and_the_page_makes_no_more_requests(page, world, user):
    tenant = tenant_of(user)
    world.seed(user, {A: "Guide A"})
    open_account(page)
    page.fill("#delete-account-text", WORDS)
    requests = []
    page.on("request", lambda request: "api" in request.url or request.url.startswith(world.router.base) and requests.append((request.method, request.url.replace(world.router.base, ""))))
    page.click("#confirm-delete-account")
    expect(page.locator("#sign-in")).to_be_visible()
    expect(page.locator("#sign-in-message")).to_contain_text("Your account is being deleted")
    expect(page.locator("#sign-in-button")).to_be_hidden()  # signing in again would make a new account: only a reload does
    expect(page.locator("#app")).to_be_hidden()
    assert [(m, u) for m, u in requests if u.startswith("/account/delete")] == [("POST", "/account/delete")]
    jobs_sent = deletion_jobs(world, user)
    assert len(jobs_sent) == 1 and jobs_sent[0]["tenant_id"] == tenant and jobs_sent[0]["login_deleted"] is True
    assert world.logins_deleted.count(f"TOKEN_{user}") == 1
    # nothing is deleted by the web app itself: the url worker does that in the background
    assert world.in_index(user, A)
    requests.clear()
    page.wait_for_timeout(12_500)  # longer than the list's refresh (10 s): nothing may ask the server again
    assert requests == []
    assert page.locator("#sign-in-message").inner_text().startswith("Your account is being deleted")
    # a reload offers the sign-in again, as a new account
    page.reload()
    expect(page.locator("#sign-in-message")).to_be_visible()


def test_a_login_that_could_not_be_deleted_says_so_and_trying_again_works(page, world, user):
    world.login_fails = True
    open_account(page)
    page.fill("#delete-account-text", WORDS)
    page.click("#confirm-delete-account")
    expect(page.locator("#account-notice")).to_have_text("Your data is being deleted, but your login could not be removed. Try again: repeating it is safe.")
    expect(page.locator("#account-panel")).to_be_visible()
    expect(page.locator("#app")).to_be_visible()
    expect(page.locator("#confirm-delete-account")).to_be_enabled()  # the words are still there
    assert len(deletion_jobs(world, user)) == 1
    world.login_fails = False
    page.click("#confirm-delete-account")
    expect(page.locator("#sign-in-message")).to_contain_text("Your account is being deleted")
    assert len(deletion_jobs(world, user)) == 2 and world.logins_deleted.count(f"TOKEN_{user}") == 1  # the data job is safe to repeat; the login is gone now


def test_a_token_that_has_expired_signs_in_again_and_deletes_nothing(page, world, user):
    world.revoked.add(f"TOKEN_{user}")
    open_account(page)
    page.fill("#delete-account-text", WORDS)
    page.click("#confirm-delete-account")
    expect(page.locator("#app")).to_be_visible()  # the page went to sign in again (the stub's login returns at once) and is back
    expect(page.locator("#account-panel")).to_be_hidden()
    assert deletion_jobs(world, user) == [] and world.logins_deleted.count(f"TOKEN_{user}") == 0


def test_the_panel_closes_when_another_part_of_the_page_is_opened(page, world, user):
    world.seed(user, {A: "Guide A"})
    open_account(page)
    page.click("#show-bookmarks")
    expect(page.locator("#account-panel")).to_be_hidden()
    expect(page.locator("#bookmarks-panel")).to_be_visible()
    open_account(page)
    expect(page.locator("#bookmarks-panel")).to_be_hidden()
    page.click("#new-chat")
    expect(page.locator("#account-panel")).to_be_hidden()
    expect(page.locator(".messages")).to_be_visible()


def test_the_theme_switch_follows_the_device_until_a_choice_is_made_and_the_choice_is_remembered(page):
    html = page.locator("html")
    expect(html).not_to_have_attribute("data-theme", re.compile(".*"))  # default: the device decides
    page.click("#account-menu-button")
    expect(page.locator('[data-theme-choice="system"]')).to_have_attribute("aria-pressed", "true")
    page.click('[data-theme-choice="dark"]')
    expect(html).to_have_attribute("data-theme", "dark")
    expect(page.locator("#account-menu")).to_be_visible()  # choosing a theme leaves the menu open
    dark_page = page.evaluate("getComputedStyle(document.body).backgroundColor")
    page.click('[data-theme-choice="light"]')
    expect(html).to_have_attribute("data-theme", "light")
    assert page.evaluate("getComputedStyle(document.body).backgroundColor") != dark_page
    page.click('[data-theme-choice="dark"]')
    page.reload()
    expect(html).to_have_attribute("data-theme", "dark")  # remembered, and applied before the app shows
    page.click("#account-menu-button")
    expect(page.locator('[data-theme-choice="dark"]')).to_have_attribute("aria-pressed", "true")
    page.click('[data-theme-choice="system"]')
    expect(html).not_to_have_attribute("data-theme", re.compile(".*"))


def test_on_a_phone_the_sidebar_is_a_drawer_behind_the_menu_button_and_choosing_something_closes_it(page):
    page.set_viewport_size({"width": 390, "height": 844})
    sidebar, backdrop = page.locator("#sidebar"), page.locator("#drawer-backdrop")
    expect(sidebar).not_to_be_visible()  # closed at first, and the page is not wider than the screen
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    page.click("#sidebar-expand")
    expect(sidebar).to_be_visible()
    expect(backdrop).to_be_visible()
    page.click("#sidebar-collapse")  # the sidebar's own button closes it here, it does not collapse the desktop sidebar
    expect(sidebar).not_to_be_visible()
    page.click("#sidebar-expand")
    page.mouse.click(380, 400)  # the backdrop, right of the drawer
    expect(sidebar).not_to_be_visible()
    page.click("#sidebar-expand")
    page.click("#show-files")
    expect(sidebar).not_to_be_visible()  # choosing a section closes the drawer
    expect(page.locator("#files-panel")).to_be_visible()
    page.click("#sidebar-expand")
    page.keyboard.press("Escape")
    expect(sidebar).not_to_be_visible()
