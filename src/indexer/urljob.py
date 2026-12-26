"""One URL job: fetch the page, turn it into Markdown, chunk it and write the chunks that are missing (crawler_architecture.md 11.96).

The message is what POST /bookmarks queued (indexer.jobs): job_id, tenant_id, url, title, folder, date_added, date_last_used.

Page type is decided by rules, in this order, from what the fetch returned (no model):
  1. the response bytes start with %PDF                                  -> `pdfs`                (indexer.pdf)
  2. the address path ends in .ipynb                                      -> `code_and_notebooks`  (the raw notebook is fetched)
  3. a GitHub file address (/blob/) with an extension in convert.EXTENSIONS -> `code_and_notebooks`  (the raw file is fetched)
  4. a GitHub repository root                                             -> `github_readme`
  5. HTML                                                                 -> `web_page`
  6. other text (a raw .md or .txt)                                       -> `web_page`, kept as is (`github_readme` for a repository root)
  7. anything else (an image, an archive, audio)                          -> the job fails: unsupported type

Only a fetch that ended "success" is indexed (a "thin" page, a login page, a bot check, a dead address is not), except for the raw
files of rules 2 and 3, where a short file is still a file. Logins, paywalls and CAPTCHAs are not bypassed.

Failures come two ways, as for file jobs: a page that will not work however often it is tried (login page, dead address, address the
guard refused, unsupported type, no text) ends the job with {"status": "failed", "reason": ...}, a short sentence that never
contains page text, the title or the address; one that a second try may fix (timeout, network error, Pinecone or embedding down)
raises, the message stays on the queue, and SQS delivers it again until it reaches the dead-letter queue.
"""

import json
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from crawler import github
from indexer.build import chunk_page
from indexer.config import MARKDOWN_MAX_CHARS, PAGE_MAX_CHUNKS, PDF_MAX_PAGES, TOO_LARGE, VERIFY_SETTLE_SECONDS
from indexer.convert import EXTENSIONS, code_sections, html_to_markdown, notebook_markdown
from indexer.ingest import BadMessage, delete_tenant_data, index_chunks, now_ms, remove_page
from indexer.pagefetch import fetch_page_sync
from indexer.pages import Page
from indexer.pdf import pdf_markdown, pdf_page_count
from indexer.tenants import TENANT_ID

PDFS, CODE, README, WEB = "pdfs", "code_and_notebooks", "github_readme", "web_page"
DEFAULT_TITLE = "Untitled page"
PERMANENT = {"thin": "the page has too little text to index", "login_required": "the page needs a login",
             "dead": "the address does not exist or the page is gone", "blocked": "the site turned the worker away"}
BAD_CERTIFICATE = "the site's security certificate could not be verified"  # TLS checking stays on; retrying cannot change the site's certificate
LOG_FIELDS = ("status", "reason", "category", "chunks", "written", "deleted", "repaired", "bumped", "namespace", "files", "chat_items", "cache_keys", "status_rows", "file_rows")


class UrlJobFailed(Exception):
    """A job that will not work however often it is tried; the message is the reason (it never carries page text)."""


class BadUrlMessage(BadMessage):
    """The queue message is not a job this service queued (wrong shape or tenant id); it is logged and left to the dead-letter queue."""


def parse_job(body: str) -> dict:
    try:
        job = json.loads(body)
    except ValueError:
        raise BadUrlMessage("the message is not JSON") from None
    if not isinstance(job, dict) or not TENANT_ID.fullmatch(str(job.get("tenant_id") or "")) \
            or [isinstance(job.get("url"), str), isinstance(job.get("remove_url"), str), job.get("delete_tenant") is True].count(True) != 1:
        raise BadUrlMessage("the message is not a URL job")  # exactly one of: index a page (url), remove a page (remove_url), delete the tenant's data (delete_tenant)
    if "login_deleted" in job and (job["login_deleted"] is not True or job.get("delete_tenant") is not True):
        raise BadUrlMessage("the message is not a URL job")  # login_deleted only goes with delete_tenant, and only as true (11.176)
    if "keep_removed" in job and (job["keep_removed"] is not True or not isinstance(job.get("remove_url"), str)):
        raise BadUrlMessage("the message is not a URL job")  # keep_removed only goes with remove_url, and only as true (a removal made in the web app, 11.202)
    return job


def removed_after_sent(job: dict, cache) -> bool:
    """True when the page was removed after this job was sent (11.144): the removal wins over a job that was still waiting, retried or running."""
    if cache is None:
        return False
    if cache.login_is_deleted(job["tenant_id"]):  # the login was deleted (11.176): dropped whatever time it was sent
        return True
    sent = job.get("sent_ms")
    if not isinstance(sent, int) or isinstance(sent, bool):
        return False
    marks = (cache.removed_at(job["tenant_id"], job["url"]), cache.tenant_deleted_at(job["tenant_id"]))  # the page, or all of the tenant's data (11.167)
    return any(mark is not None and sent < mark for mark in marks)


def extension(path: str) -> str:
    name = path.rsplit("/", 1)[-1].lower()
    return "." + name.rsplit(".", 1)[-1] if "." in name else ""


def fetched(result, *, raw: bool = False) -> bytes:
    """The bytes of a fetch that gave a page; UrlJobFailed for one that never will; RuntimeError (retry later) for a timeout or error."""
    if result.outcome == "success" or (raw and result.outcome == "thin" and (result.body or result.html)):
        return result.body or result.html
    if result.outcome in PERMANENT:
        raise UrlJobFailed(PERMANENT[result.outcome])
    if (result.error or "").startswith("AddressRefused"):
        raise UrlJobFailed("the address is not on the public internet")
    if (result.error or "").startswith("ValueError: response larger than"):
        raise UrlJobFailed(TOO_LARGE)  # over the byte limit (100 MB for a PDF, 30 MB for anything else)
    if "CERTIFICATE_VERIFY_FAILED" in (result.error or ""):  # expired, wrong host name, or an incomplete chain: the same on every try (11.195)
        raise UrlJobFailed(BAD_CERTIFICATE)
    raise RuntimeError(f"fetch {result.outcome}: {(result.error or '')[:80]}")


def looks_like_text(data: bytes) -> bool:
    try:
        data[:4096].decode("utf-8")
    except UnicodeDecodeError:
        return False
    return b"\x00" not in data[:4096]


def convert(url: str, *, fetch: Callable, stats: Counter) -> tuple[str, str, str]:
    """(category, markdown, the page's own title) for one address, fetching what it needs with `fetch(url) -> Result`."""
    file_type = extension(urlsplit(url).path)
    if github.is_file(url) and (file_type == ".ipynb" or file_type in EXTENSIONS):
        data = fetched(fetch(github.raw_url(url)), raw=True)
        if file_type == ".ipynb":
            return CODE, notebook_markdown(data, stats), ""

        def symbol_page(link: str) -> bytes:  # GitHub's list of a file's symbols is in the file's own page
            page = fetch(link)
            if not page.html:
                raise httpx.HTTPError("no page")
            return page.html

        return CODE, code_sections(data.decode("utf-8", errors="replace"), url, stats, symbol_page), ""
    result = fetch(url)
    data = fetched(result, raw=file_type == ".ipynb")
    title = result.content.title
    if data.startswith(b"%PDF"):
        try:
            if pdf_page_count(data) > PDF_MAX_PAGES:
                raise UrlJobFailed(TOO_LARGE)
        except UrlJobFailed:
            raise
        except Exception:
            raise UrlJobFailed("the PDF could not be read") from None
        return PDFS, pdf_markdown(data, stats, PDF_MAX_PAGES), title
    if file_type == ".ipynb":
        return CODE, notebook_markdown(data, stats), title
    if result.html:
        return (README if github.is_repo_root(url) else WEB), html_to_markdown(data, url, stats, result.content.tree), title
    if looks_like_text(data):  # a raw Markdown file; a repository's README can arrive this way (the github_raw rung)
        return (README if github.is_repo_root(url) else WEB), data.decode("utf-8", errors="replace").strip(), title
    raise UrlJobFailed("this kind of file is not supported")


def run_url_job(job: dict, *, index, embedder, chunker, cache=None, fetch: Callable = fetch_page_sync) -> dict:
    """The whole job for one URL: fetch, convert, chunk, write what is missing, delete the page's old chunks."""
    tenant_id, url = job["tenant_id"], job["url"]
    if removed_after_sent(job, cache):
        return {"status": "removed", "reason": "the page was removed after this job was queued"}
    try:
        stamp: list[int] = []

        def stamped(address: str):  # the page's version is the time its fetch finished
            result = fetch(address)
            if not stamp:
                stamp.append(now_ms())
            return result

        category, markdown, own_title = convert(url, fetch=stamped, stats=Counter())
        if category != PDFS and len(markdown) > MARKDOWN_MAX_CHARS:  # refused before the chunker spends minutes on it; a PDF is limited by pages
            raise UrlJobFailed(TOO_LARGE)
        if not markdown.strip():
            raise UrlJobFailed("the page has no text")
        title = own_title.strip() or str(job.get("title") or "").strip() or DEFAULT_TITLE
        page = Page(url=url, title=title, category=category, body=markdown, path=Path("job.md"))
        chunks = chunk_page("B", page, chunker, Counter())
        if not chunks:
            raise UrlJobFailed("the page gave no chunks")
        if category != PDFS and len(chunks) > PAGE_MAX_CHUNKS:  # a PDF is limited by its page count instead
            raise UrlJobFailed(TOO_LARGE)
    except UrlJobFailed as failure:
        return {"status": "failed", "reason": str(failure)}
    if removed_after_sent(job, cache):  # removed while this job was fetching and chunking: write nothing
        return {"status": "removed", "reason": "the page was removed after this job was queued"}
    done = index_chunks(tenant_id, chunks, index=index, embedder=embedder, cache=cache, replace_url=True, settle_s=VERIFY_SETTLE_SECONDS,
                        version=stamp[0] if stamp else now_ms())
    status = "superseded" if done.superseded else "indexed" if done.written or done.deleted or done.repaired else "already indexed"
    return {"status": status, "category": category, "chunks": len(chunks), "written": done.written, "deleted": done.deleted,
            "repaired": done.repaired, "bumped": done.bumped}


def url_handler(*, index, embedder, chunker, cache=None, fetch: Callable = fetch_page_sync, chats=None, s3=None,
                bucket: str = "", status=None, files=None) -> Callable[[str], list[dict]]:
    """The function that takes the body of a URL-jobs message and returns what to log (the same shape as the file handler's). `chats` (the chat
    store), `s3` and `bucket` are for the job that deletes a tenant's data (11.167). `status` (indexer.page_status.PageStatus) is where a removal deletes the
    page's row and a tenant deletion all the tenant's rows (11.197): not best effort, a row that cannot be deleted fails the job and the queue runs it again.
    `files` (indexer.files.FileStore) is the same for the rows of "My files" (11.200): a tenant deletion deletes them all, and an `upload://` removal (queued before removals of
    uploaded files moved to the file worker) deletes its row."""

    def handle(body: str) -> list[dict]:
        job = parse_job(body)
        started = time.monotonic()
        if job.get("delete_tenant") is True:
            result = delete_tenant_data(job["tenant_id"], index=index, cache=cache, chats=chats, s3=s3, bucket=bucket, sent_ms=job.get("sent_ms"),
                                        settle_s=VERIFY_SETTLE_SECONDS, login_deleted=job.get("login_deleted") is True)
            if status is not None:
                result["status_rows"] = status.delete_tenant(job["tenant_id"])
            if files is not None:
                result["file_rows"] = files.delete_tenant(job["tenant_id"])
        elif "remove_url" in job:
            result = remove_page(job["tenant_id"], job["remove_url"], index=index, embedder=embedder, cache=cache, sent_ms=job.get("sent_ms"),
                                 settle_s=VERIFY_SETTLE_SECONDS)
            if status is not None:
                if job.get("keep_removed") is True:
                    status.removed(job["tenant_id"], [job["remove_url"]])  # the person's removal in the web app: the row stays (the API wrote it; this makes sure)
                else:
                    status.clear(job["tenant_id"], job["remove_url"])  # a removal by the extension (the bookmark is gone): the memory goes too, so bookmarking it again indexes it
            if files is not None and job["remove_url"].startswith("upload://"):
                files.delete(job["tenant_id"], job["remove_url"][len("upload://"):])
        else:
            result = run_url_job(job, index=index, embedder=embedder, chunker=chunker, cache=cache, fetch=fetch)
        return [{"tenant": job["tenant_id"], "job": str(job.get("job_id", ""))[:32], "seconds": round(time.monotonic() - started, 2),
                 **{k: v for k, v in result.items() if k in LOG_FIELDS}}]

    return handle
