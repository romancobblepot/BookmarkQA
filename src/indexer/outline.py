"""The outline: the folders and bookmark names a tenant's extension sends so the web app can show "My bookmarks" (crawler_architecture.md 11.191 L1-L5, 11.194).

Wire form (`PUT /bookmarks/outline` on the ingestion API, the body is exactly `{"folders": [...]}`; only what the extension has not excluded):

    {"folders": [{"name": "Reading", "folders": [ ...same... ], "bookmarks": [{"title": "Bloom filter", "url": "https://..."}]}]}

Stored as one JSON file per tenant, overwritten each time, in the bucket the staged files use: `outline/{tenant_id}.json`
(`{"updated": "2026-12-24T10:00:00Z", "folders": [...]}`; private bucket, SSE-S3). A tenant delete removes it (indexer.ingest). The tenant comes from the
caller's token, never from the body. Nothing of the text is logged. `GET /outline` on the query service (`view`) reads it back and marks every bookmark
`ready` (the page is in the index), `false` (it is not), or `null` (the index could not be asked, or the list of pages was cut short), and with `state`, `reason`
and `tries` (11.197, from the status rows of indexer.page_status).

Limits (the first to be hit refuses the request): 4 MiB of body, 30,000 bookmarks, 5,000 folders, 20 folder levels, names up to 300 characters,
titles 500, addresses 2,048 (the same address rules as POST /bookmarks, indexer.jobs). Control characters in names and titles become spaces.
"""

import json
import re
from collections.abc import Callable
from datetime import datetime, timezone

from indexer import jobs
from indexer.config import JOB_MAX_RECEIVES, OUTLINE_PREFIX, STAGING_BUCKET, STAGING_REGION
from indexer.page_status import page_key
from indexer.tenants import TENANT_ID

MAX_BYTES = 4 * 1024 * 1024
MAX_BOOKMARKS = 30_000
MAX_FOLDERS = 5_000
MAX_DEPTH = 20
NAME_LIMIT = 300
TITLE_LIMIT = 500
CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class OutlineRefused(ValueError):
    """The outline is not acceptable; the message is meant for the person who sent it and never repeats their text."""


def clean(body: object) -> tuple[list[dict], int, int]:
    """The outline in its stored form, with the number of bookmarks and folders. Raises OutlineRefused."""
    if not isinstance(body, dict) or set(body) != {"folders"} or not isinstance(body["folders"], list):
        raise OutlineRefused('send {"folders": [...]}')
    counts = {"bookmarks": 0, "folders": 0}

    def text(value: object, limit: int, what: str) -> str:
        if not isinstance(value, str) or len(value) > limit:
            raise OutlineRefused(f"{what} must be text of at most {limit} characters")
        return CONTROL.sub(" ", value)

    def folder(node: object, depth: int) -> dict:
        if depth > MAX_DEPTH:
            raise OutlineRefused(f"folders are nested more than {MAX_DEPTH} levels")
        if not isinstance(node, dict) or set(node) - {"name", "folders", "bookmarks"}:
            raise OutlineRefused("a folder has only a name, folders and bookmarks")
        counts["folders"] += 1
        if counts["folders"] > MAX_FOLDERS:
            raise OutlineRefused(f"more than {MAX_FOLDERS} folders")
        subfolders, bookmarks = node.get("folders", []), node.get("bookmarks", [])
        if not isinstance(subfolders, list) or not isinstance(bookmarks, list):
            raise OutlineRefused("a folder's folders and bookmarks must be lists")
        entries = []
        for item in bookmarks:
            counts["bookmarks"] += 1
            if counts["bookmarks"] > MAX_BOOKMARKS:
                raise OutlineRefused(f"more than {MAX_BOOKMARKS} bookmarks")
            if not isinstance(item, dict) or set(item) != {"title", "url"}:
                raise OutlineRefused("a bookmark has exactly a title and a url")
            title = text(item["title"], TITLE_LIMIT, "a title")
            try:
                address = jobs.clean({"url": item["url"], "title": ""}, counts["bookmarks"])["url"]
            except jobs.JobsRefused as refused:
                raise OutlineRefused(str(refused)) from None
            entries.append({"title": title, "url": address})
        return {"name": text(node.get("name", ""), NAME_LIMIT, "a folder name"), "folders": [folder(child, depth + 1) for child in subfolders], "bookmarks": entries}

    folders = [folder(node, 1) for node in body["folders"]]
    return folders, counts["bookmarks"], counts["folders"]


def key(tenant_id: str) -> str:
    if not TENANT_ID.fullmatch(tenant_id or ""):
        raise ValueError("not a tenant id")
    return f"{OUTLINE_PREFIX}/{tenant_id}.json"


def missing(error: Exception) -> bool:
    """Whether an S3 error says the file is not there (the role may list the prefix, so a missing file is "not found", never "access denied")."""
    return getattr(error, "response", {}).get("Error", {}).get("Code") in ("NoSuchKey", "404")


class Outlines:
    """The tenant's outline file in S3."""

    def __init__(self, client, bucket: str) -> None:
        self.client, self.bucket = client, bucket

    def put(self, tenant_id: str, body: object) -> dict:
        folders, bookmarks, count = clean(body)
        stored = {"updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "folders": folders}
        data = json.dumps(stored, ensure_ascii=False, separators=(",", ":")).encode()
        self.client.put_object(Bucket=self.bucket, Key=key(tenant_id), Body=data, ContentType="application/json", ServerSideEncryption="AES256")
        return {"bookmarks": bookmarks, "folders": count}

    def get(self, tenant_id: str) -> dict | None:
        """The stored outline, or None when the tenant has not sent one."""
        try:
            found = self.client.get_object(Bucket=self.bucket, Key=key(tenant_id))
        except Exception as error:
            if missing(error):
                return None
            raise
        return json.loads(found["Body"].read())


def view(stored: dict | None, listing: dict | None, statuses: dict | None = None) -> dict:
    """What `GET /outline` returns. `listing` is the tenant's pages (`{"urls": [...], "truncated": bool}`), or None when they could not be listed.
    `statuses` is the tenant's rows of indexer.page_status ({page key: {"state", "reason", "tries"}}), or None when they could not be read or are not kept.

    Each bookmark gets `ready` (in the index: true, false, or null when unknown) and `state` (11.197): "indexed" (in the index), "pending" (not in the index and no
    row: not processed even once yet), "retrying", "failed" or "removed" (the row's state, with its `reason` and `tries`; "removed" = the person removed it in the web
    app, 11.202), "removing" (removed in the web app and still in the index: the worker has not run yet), or null when it cannot be told (the index or the rows could
    not be read). A row of a page that is in the index is ignored, except `removed`: the index is the truth for "in your knowledge"."""
    if stored is None:
        return {"updated": None, "truncated": False, "folders": None}
    from indexer.address import clean_url

    known = set(listing["urls"]) if listing else None
    truncated = bool(listing and listing["truncated"])

    def ready(url: str) -> bool | None:
        if known is None:
            return None
        if clean_url(url) in known:
            return True
        return None if truncated else False

    def bookmark(item: dict) -> dict:
        is_ready = ready(item["url"])
        shown = {"title": item["title"], "url": item["url"], "ready": is_ready, "state": None, "reason": None, "tries": None}
        row = statuses.get(page_key(item["url"])) if statuses is not None else None
        if is_ready:
            shown["state"] = "removing" if row and row["state"] == "removed" else "indexed"  # removed in the web app, the worker has not taken it out of the index yet
        elif is_ready is False and statuses is not None:
            shown.update({"state": row["state"], "reason": row["reason"], "tries": row["tries"]} if row else {"state": "pending"})
        return shown

    def mark(node: dict) -> dict:
        return {"name": node["name"], "folders": [mark(child) for child in node["folders"]], "bookmarks": [bookmark(item) for item in node["bookmarks"]]}

    return {"updated": stored["updated"], "truncated": truncated, "max_tries": JOB_MAX_RECEIVES, "folders": [mark(node) for node in stored["folders"]]}


def removed_reader(outlines: Outlines | None, statuses: Callable[[str], dict] | None) -> Callable[[str], list[str]] | None:
    """For `GET /pages` (11.202): the addresses, as the index would store them, of the tenant's bookmarks that the person removed in the web app (a `removed` row of the
    page status table whose page is in the stored outline). Raises when the outline or the rows cannot be read: an answer without them would let the extension send the
    pages again. None when there is no outline store or no status table."""
    if outlines is None or statuses is None:
        return None

    def read(tenant_id: str) -> list[str]:
        from indexer.address import clean_url

        rows = statuses(tenant_id)
        gone = {key for key, row in rows.items() if row["state"] == "removed"}
        stored = outlines.get(tenant_id) if gone else None
        found: set[str] = set()

        def walk(node: dict) -> None:
            for item in node["bookmarks"]:
                if page_key(item["url"]) in gone:
                    found.add(clean_url(item["url"]))
            for child in node["folders"]:
                walk(child)

        for node in (stored or {"folders": []})["folders"]:
            walk(node)
        return sorted(found)

    return read


def make_outlines() -> Outlines | None:
    """The store for the bucket named in INDEXER_STAGING_BUCKET (the one bucket); None without it."""
    if not STAGING_BUCKET:
        return None
    import boto3
    from botocore.config import Config

    client = boto3.client("s3", region_name=STAGING_REGION, config=Config(connect_timeout=5, read_timeout=30, retries={"max_attempts": 3, "mode": "standard"}))
    return Outlines(client, STAGING_BUCKET)


def reader(outlines: Outlines | None, pages: Callable[[str], dict] | None, statuses: Callable[[str], dict] | None = None) -> Callable[[str], dict] | None:
    """`view` for one tenant: the stored outline, the tenant's pages (the index failing leaves every `ready` unknown) and the tenant's page status rows
    (`statuses(tenant)`, indexer.page_status.PageStatus.read; failing or absent leaves the `state` of a page that is not indexed unknown)."""
    if outlines is None:
        return None

    def read(tenant_id: str) -> dict:
        stored = outlines.get(tenant_id)
        listing = None
        if stored is not None and pages is not None:
            try:
                listing = pages(tenant_id)
            except (Exception, SystemExit):
                listing = None
        rows = None
        if stored is not None and statuses is not None:
            try:
                rows = statuses(tenant_id)
            except Exception:
                rows = None
        return view(stored, listing, rows)

    return read
