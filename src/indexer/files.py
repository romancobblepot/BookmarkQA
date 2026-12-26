"""The tenant's uploaded files, for "My files" in the web app (crawler_architecture.md 11.200, F5-F8): one small row per file.

The DynamoDB table `bookmark-files` (on demand, written from TABLE_SPEC), in the user's own AWS account:

    tenant_id (HASH)   the tenant, from the verified token or the queue message, never from a request body
    file_id   (RANGE)  the upload's random id (32 hex digits): the page in the index is `upload://{file_id}`
    name               the file's own name as text (user, 2026-12-26: stored on purpose, so the list can show it): control characters removed, at most NAME_CHARS
                       characters; never in an S3 key, a log line or a metric
    size               bytes
    state              "waiting" (stored, not indexed yet), "retrying" (a try failed, the queue delivers it again), "indexed", "failed" (it will not be tried again) or
                       "removing" (a removal was asked for; the file worker deletes the row when the pages are gone)
    reason             a fixed phrase (never raw error text) for "retrying" and "failed"
    title              the PDF's own title, once indexed
    tries              how many times the job was received so far
    uploaded_at        epoch milliseconds

Who writes it: the ingestion API (`register` when it accepts a file, `removing` when a removal is queued), the file worker (`mark` after its job, through `Recorder`, and
`delete` after a removal) and the URL worker (`delete_tenant`, and `delete` for an `upload://` removal that was queued before removals moved to the file worker). The query
service reads (`GET /files`, `reader`). A worker's update never changes a row that is gone and never undoes "removing". Every file has a row; a row that cannot be written
when a file is uploaded fails the upload, so that no file is stored that the list cannot show. The worker's updates are best effort, as for pages (11.197).

Run nothing here directly.
"""

import time
import urllib.parse
from collections.abc import Callable

from indexer.config import FILE_MAX_RECEIVES, FILES_MAX_PER_TENANT, FILES_REGION, FILES_TABLE
from indexer.tenants import TENANT_ID

NAME_CHARS = 200
REASON_CHARS = 160
NAME_HEADER = "X-File-Name"  # the upload's file name, percent-encoded UTF-8 (a header holds no other kind of text safely)
HEADER_CHARS = 1500  # of the encoded name that are read at all
STATES = ("waiting", "retrying", "indexed", "failed", "removing")
UPLOAD_PREFIX = "upload://"

# The table, as DynamoDB takes it: the tests create it with this, and deploy/dynamodb/files-table.json is written from it.
TABLE_SPEC = {
    "AttributeDefinitions": [{"AttributeName": "tenant_id", "AttributeType": "S"}, {"AttributeName": "file_id", "AttributeType": "S"}],
    "KeySchema": [{"AttributeName": "tenant_id", "KeyType": "HASH"}, {"AttributeName": "file_id", "KeyType": "RANGE"}],
    "BillingMode": "PAY_PER_REQUEST",
}


class FilesLimit(ValueError):
    """The tenant already has the most files it may have; the message is meant for the person who sent the file."""


def clean_name(raw: object) -> str:
    """A file name as plain text: control and invisible characters (a right-to-left override too) become spaces, runs of spaces one, at most NAME_CHARS."""
    text = "".join(ch if ch.isprintable() else " " for ch in str(raw or ""))
    return " ".join(text.split())[:NAME_CHARS]


def name_from_header(value: str | None) -> str:
    """The name in the X-File-Name header (percent-encoded UTF-8), cleaned; "" when there is none."""
    return clean_name(urllib.parse.unquote(value[:HEADER_CHARS], errors="replace")) if value else ""


def file_address(file_id: str) -> str:
    return f"{UPLOAD_PREFIX}{file_id}"


def retry_reason(error: BaseException) -> str:
    """A fixed phrase for why a file job will be tried again; none of the error's text is kept."""
    if type(error).__name__ == "JobTooSlow":  # indexer.worker.JobTooSlow
        return "processing the file took too long"
    return "something went wrong while processing the file"


class FileStore:
    def __init__(self, client, table: str = FILES_TABLE, clock: Callable[[], float] = time.time, max_files: int = FILES_MAX_PER_TENANT) -> None:
        self.client, self.table, self.clock, self.max_files = client, table, clock, max_files

    @staticmethod
    def _tenant(tenant_id: str) -> str:
        if not TENANT_ID.fullmatch(tenant_id or ""):
            raise ValueError("a valid tenant id is required")
        return tenant_id

    def _key(self, tenant_id: str, file_id: str) -> dict:
        return {"tenant_id": {"S": self._tenant(tenant_id)}, "file_id": {"S": file_id}}

    def count(self, tenant_id: str) -> int:
        total, start = 0, None
        while True:
            args = {"TableName": self.table, "KeyConditionExpression": "tenant_id = :t", "ExpressionAttributeValues": {":t": {"S": self._tenant(tenant_id)}}, "Select": "COUNT"}
            if start:
                args["ExclusiveStartKey"] = start
            found = self.client.query(**args)
            total += found.get("Count", 0)
            start = found.get("LastEvaluatedKey")
            if not start:
                return total

    def register(self, tenant_id: str, file_id: str, name: str, size: int) -> None:
        """The row of a file that is being stored ("waiting"). Raises FilesLimit when the tenant has the most files it may have."""
        if self.count(tenant_id) >= self.max_files:
            raise FilesLimit(f"you have {self.max_files} files, the most there can be: delete some first")
        self.client.put_item(TableName=self.table, ConditionExpression="attribute_not_exists(file_id)", Item={
            **self._key(tenant_id, file_id), "name": {"S": clean_name(name)}, "size": {"N": str(int(size))}, "state": {"S": "waiting"},
            "uploaded_at": {"N": str(int(self.clock() * 1000))}})

    def _update(self, tenant_id: str, file_id: str, values: dict, condition: str, extra: dict | None = None) -> bool:
        """SET `values` on an existing row; False when the condition fails (the row is gone, or is being removed)."""
        sets = ", ".join(f"#{field} = :{field}" for field in values)
        try:
            self.client.update_item(TableName=self.table, Key=self._key(tenant_id, file_id), UpdateExpression=f"SET {sets}", ConditionExpression=condition,
                                    ExpressionAttributeNames={f"#{field}": field for field in {*values, "state"}},
                                    ExpressionAttributeValues={**{f":{field}": value for field, value in values.items()}, **(extra or {})})
        except self.client.exceptions.ConditionalCheckFailedException:
            return False
        return True

    def mark(self, tenant_id: str, file_id: str, state: str, reason: str = "", title: str | None = None, tries: int | None = None) -> bool:
        """What a worker found out about a file. Does nothing (False) when the row is gone or the file is being removed."""
        if state not in STATES or state == "removing":
            raise ValueError("not a state a worker may set")
        values = {"state": {"S": state}, "reason": {"S": reason[:REASON_CHARS]}}
        if title is not None:
            values["title"] = {"S": clean_name(title)}
        if tries is not None:
            values["tries"] = {"N": str(int(tries))}
        return self._update(tenant_id, file_id, values, "attribute_exists(file_id) AND #state <> :gone", extra={":gone": {"S": "removing"}})

    def removing(self, tenant_id: str, file_ids: list[str]) -> int:
        """Show these files as "being removed"; returns how many rows there were."""
        return sum(self._update(tenant_id, file_id, {"state": {"S": "removing"}, "reason": {"S": ""}}, "attribute_exists(file_id)") for file_id in file_ids)

    def delete(self, tenant_id: str, file_id: str) -> None:
        self.client.delete_item(TableName=self.table, Key=self._key(tenant_id, file_id))

    def read(self, tenant_id: str) -> list[dict]:
        """Every row of the tenant: {id, name, size, state, reason, title, tries, uploaded_at}."""
        rows, start = [], None
        while True:
            args = {"TableName": self.table, "KeyConditionExpression": "tenant_id = :t", "ExpressionAttributeValues": {":t": {"S": self._tenant(tenant_id)}}}
            if start:
                args["ExclusiveStartKey"] = start
            found = self.client.query(**args)
            for item in found.get("Items", []):
                state = item.get("state", {}).get("S")
                rows.append({"id": item["file_id"]["S"], "name": item.get("name", {}).get("S", ""), "size": int(item.get("size", {}).get("N", "0")),
                             "state": state if state in STATES else "waiting", "reason": item.get("reason", {}).get("S") or None,
                             "title": item.get("title", {}).get("S") or None, "tries": int(item["tries"]["N"]) if "tries" in item else None,
                             "uploaded_at": int(item.get("uploaded_at", {}).get("N", "0")) or None})
            start = found.get("LastEvaluatedKey")
            if not start:
                return rows

    def delete_tenant(self, tenant_id: str) -> int:
        """Every row of one tenant (an account deletion); returns how many. Raises when some could not be deleted, so the deletion job runs again."""
        keys, start = [], None
        while True:
            args = {"TableName": self.table, "KeyConditionExpression": "tenant_id = :t", "ExpressionAttributeValues": {":t": {"S": self._tenant(tenant_id)}},
                    "ProjectionExpression": "tenant_id, file_id"}
            if start:
                args["ExclusiveStartKey"] = start
            found = self.client.query(**args)
            keys += found.get("Items", [])
            start = found.get("LastEvaluatedKey")
            if not start:
                break
        for first in range(0, len(keys), 25):
            pending = [{"DeleteRequest": {"Key": key}} for key in keys[first:first + 25]]
            for _ in range(5):
                answer = self.client.batch_write_item(RequestItems={self.table: pending})
                pending = answer.get("UnprocessedItems", {}).get(self.table, [])
                if not pending:
                    break
            else:
                raise RuntimeError("some file rows could not be deleted")
        return len(keys)


def view(rows: list[dict], listing: dict | None, max_files: int = FILES_MAX_PER_TENANT, max_tries: int = FILE_MAX_RECEIVES) -> dict:
    """What `GET /files` returns. `rows` are the tenant's FileStore rows; `listing` is the tenant's pages (`{"urls": [...], "truncated": bool}`) or None when they could
    not be listed. Newest first. A file that is waiting or retrying but is in the index is shown as indexed (the worker's update may have been lost); a file in the index
    with no row (uploaded before names were kept) is listed with no name and `named: false`."""
    known = set(listing["urls"]) if listing else set()
    shown = []
    for row in rows:
        state = "indexed" if row["state"] in ("waiting", "retrying") and file_address(row["id"]) in known else row["state"]
        shown.append({**row, "state": state, "reason": row["reason"] if state in ("retrying", "failed") else None, "named": True})
    have = {row["id"] for row in rows}
    for url in sorted(known):
        file_id = url[len(UPLOAD_PREFIX):] if url.startswith(UPLOAD_PREFIX) else ""
        if len(file_id) == 32 and file_id not in have:
            shown.append({"id": file_id, "name": "", "size": None, "state": "indexed", "reason": None, "title": None, "tries": None, "uploaded_at": None, "named": False})
    shown.sort(key=lambda item: (item["uploaded_at"] is None, -(item["uploaded_at"] or 0), item["id"]))
    counts = {state: sum(1 for item in shown if item["state"] == state) for state in STATES}
    return {"files": shown, "counts": {"total": len(shown), **counts}, "max_files": max_files, "max_tries": max_tries,
            "truncated": bool(listing and listing["truncated"])}


def reader(store: FileStore | None, pages: Callable[[str], dict] | None) -> Callable[[str], dict] | None:
    """`view` for one tenant, for GET /files. The rows failing is an error (they are the answer); the index failing only leaves out the files with no row."""
    if store is None:
        return None

    def read(tenant_id: str) -> dict:
        rows = store.read(tenant_id)
        listing = None
        if pages is not None:
            try:
                listing = pages(tenant_id)
            except (Exception, SystemExit):
                listing = None
        return view(rows, listing, store.max_files)

    return read


class Recorder:
    """What the file worker calls after a job and after a failed try; never raises. `result` takes one job's full result (with its `title`)."""

    def __init__(self, store: FileStore, log: Callable[..., None], bucket: str = "") -> None:
        self.store, self.log, self.bucket = store, log, bucket

    def result(self, tenant_id: str, file_id: str, result: dict) -> None:
        try:
            status = result.get("status")
            if status in ("indexed", "already indexed"):
                self.store.mark(tenant_id, file_id, "indexed", title=result.get("title") or "")
            elif status == "failed":
                self.store.mark(tenant_id, file_id, "failed", str(result.get("reason") or "the file could not be indexed"))
            elif status == "removed":  # removed before it was indexed (or its account was deleted): nothing is left to list
                self.store.delete(tenant_id, file_id)
        except Exception as error:
            self.log(event="file status not recorded", error=type(error).__name__)

    def retry(self, body: str, error: BaseException, receives: int) -> None:
        from indexer.ingest import parse_s3_event  # not at the top: the ingestion API's image has no httpx

        try:
            found = parse_s3_event(body, self.bucket)
        except Exception:
            return  # a removal or a message that is not an S3 event has no row to change
        cause = retry_reason(error)
        try:
            for tenant_id, file_id in found:
                if receives >= FILE_MAX_RECEIVES:
                    self.store.mark(tenant_id, file_id, "failed", f"gave up after {FILE_MAX_RECEIVES} tries: {cause}", tries=receives)
                else:
                    self.store.mark(tenant_id, file_id, "retrying", cause, tries=receives)
        except Exception as failure:
            self.log(event="file status not recorded", error=type(failure).__name__)


def make_files() -> FileStore | None:
    """The store of this deployment, or None when INDEXER_FILES_TABLE is not set (no rows are kept and there is no GET /files)."""
    if not FILES_TABLE:
        return None
    import boto3
    from botocore.config import Config

    client = boto3.client("dynamodb", region_name=FILES_REGION, config=Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 3, "mode": "standard"}))
    return FileStore(client)
