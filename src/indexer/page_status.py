"""Why a bookmark is not in the knowledge: one small row per page that failed or is waiting for a retry (crawler_architecture.md 11.197, B1-B4).

The DynamoDB table `bookmark-page-status` (on demand, written from TABLE_SPEC), a row per page that has a problem and no row for a page that has none:

    tenant_id (HASH)   the tenant, from the verified token or the queue message, never from a request body
    page      (RANGE)  the first 32 hex digits of SHA-256 of the cleaned address (an address can be longer than a sort key may be, and no address is stored here)
    state              "retrying" (this try failed, the queue will deliver the job again), "failed" (it will not be tried again) or "removed" (the person removed
                       the bookmark in the web app, 11.202: the memory that the extension reads so that it does not send the page again)
    reason             a fixed phrase from this module or from indexer.urljob (never raw error text, page text, a title or an address), at most REASON_CHARS
    tries              how many times the job was received so far (the queue's ApproximateReceiveCount)
    at                 when this row was written, epoch milliseconds

Who writes it (the URL worker, through `Recorder`, called by `indexer.worker.run`): a job that ended "failed" writes `failed` with its reason; a job that raised
(a timeout, a network error, anything that the queue will deliver again) writes `retrying` with a phrase for the cause, and on its last receive
(JOB_MAX_RECEIVES, the queue's own limit) `failed` with "gave up after 3 tries: <cause>" (the number is the queue's limit); a job that ended indexed, already indexed, superseded or removed
deletes the row (the index is the truth for "in your knowledge"). A removal job deletes the page's row; a tenant deletion deletes all of the tenant's rows. A later
attempt overwrites the row, so the reason updates itself.

Best effort: a row that cannot be written is logged ("page status not recorded", no address) and never fails or delays the indexing job. The query service reads a
tenant's rows with `read` for `GET /outline` (indexer.outline.view). Rows of a page that is in the index are ignored there.
"""

import hashlib
import json
import time
from collections.abc import Callable

from indexer.address import clean_url  # the same cleaning the index and the outline view use; no httpx (the ingestion API's image has none)
from indexer.config import JOB_MAX_RECEIVES, STATUS_REGION, STATUS_TABLE
from indexer.tenants import TENANT_ID

REASON_CHARS = 160
STATES = ("retrying", "failed", "removed")
CLEARING = {"indexed", "already indexed", "superseded", "removed"}  # job results after which the page needs no row (a `removed` row stays after a removal: 11.202)
REMOVED_REASON = "removed in the web app"

# The table, as DynamoDB takes it: the tests create it with this, and deploy/dynamodb/page-status-table.json is written from it.
TABLE_SPEC = {
    "AttributeDefinitions": [{"AttributeName": "tenant_id", "AttributeType": "S"}, {"AttributeName": "page", "AttributeType": "S"}],
    "KeySchema": [{"AttributeName": "tenant_id", "KeyType": "HASH"}, {"AttributeName": "page", "KeyType": "RANGE"}],
    "BillingMode": "PAY_PER_REQUEST",
}


def page_key(url: str) -> str:
    return hashlib.sha256(clean_url(url).encode()).hexdigest()[:32]


def retry_reason(error: BaseException) -> str:
    """A fixed phrase for why a job will be tried again. Only the kind of error is read, and none of its text is kept."""
    text = f"{type(error).__name__} {error}".lower()
    if type(error).__name__ == "JobTooSlow":  # indexer.worker.JobTooSlow
        return "processing the page took too long"
    if "timeout" in text or "timed out" in text:
        return "the site took too long to answer"
    if "handshake" in text or "ssl" in text or "tls" in text:
        return "a secure connection to the site could not be set up"
    if "connect" in text or "fetch error" in text:
        return "could not connect to the site"
    if "fetch" in text:
        return "the page could not be fetched"
    return "something went wrong while processing the page"


class PageStatus:
    def __init__(self, client, table: str = STATUS_TABLE, clock: Callable[[], float] = time.time) -> None:
        self.client, self.table, self.clock = client, table, clock

    @staticmethod
    def _tenant(tenant_id: str) -> str:
        if not TENANT_ID.fullmatch(tenant_id or ""):
            raise ValueError("a valid tenant id is required")
        return tenant_id

    def _put(self, tenant_id: str, url: str, state: str, reason: str, tries: int) -> None:
        self.client.put_item(TableName=self.table, Item={
            "tenant_id": {"S": self._tenant(tenant_id)}, "page": {"S": page_key(url)}, "state": {"S": state},
            "reason": {"S": reason[:REASON_CHARS]}, "tries": {"N": str(int(tries))}, "at": {"N": str(int(self.clock() * 1000))}})

    def failed(self, tenant_id: str, url: str, reason: str, tries: int = 1) -> None:
        self._put(tenant_id, url, "failed", reason, tries)

    def retrying(self, tenant_id: str, url: str, reason: str, tries: int = 1) -> None:
        self._put(tenant_id, url, "retrying", reason, tries)

    def removed(self, tenant_id: str, urls: list[str]) -> None:
        """The pages the person removed in the web app (11.202): one `removed` row each. Raises when one cannot be written (the removal is then not queued)."""
        for url in urls:
            self._put(tenant_id, url, "removed", REMOVED_REASON, 0)

    def clear(self, tenant_id: str, url: str, keep_removed: bool = False) -> None:
        """Delete the page's row. With `keep_removed` a `removed` row stays (a job that finds the page already removed must not erase the person's removal)."""
        args = {"TableName": self.table, "Key": {"tenant_id": {"S": self._tenant(tenant_id)}, "page": {"S": page_key(url)}}}
        if keep_removed:
            args.update(ConditionExpression="attribute_not_exists(tenant_id) OR #s <> :removed", ExpressionAttributeNames={"#s": "state"}, ExpressionAttributeValues={":removed": {"S": "removed"}})
        try:
            self.client.delete_item(**args)
        except Exception as error:
            if keep_removed and getattr(error, "response", {}).get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return
            raise

    def read(self, tenant_id: str) -> dict[str, dict]:
        """{page key: {"state", "reason", "tries"}} for every row of the tenant."""
        rows, start = {}, None
        while True:
            args = {"TableName": self.table, "KeyConditionExpression": "tenant_id = :t", "ExpressionAttributeValues": {":t": {"S": self._tenant(tenant_id)}},
                    "ProjectionExpression": "#p, #s, reason, tries", "ExpressionAttributeNames": {"#p": "page", "#s": "state"}}
            if start:
                args["ExclusiveStartKey"] = start
            found = self.client.query(**args)
            for item in found.get("Items", []):
                if item.get("state", {}).get("S") in STATES:
                    rows[item["page"]["S"]] = {"state": item["state"]["S"], "reason": item.get("reason", {}).get("S", ""), "tries": int(item.get("tries", {}).get("N", "0"))}
            start = found.get("LastEvaluatedKey")
            if not start:
                return rows

    def delete_tenant(self, tenant_id: str) -> int:
        """Every row of one tenant (an account deletion); returns how many. Raises when some could not be deleted, so the deletion job runs again."""
        keys, start = [], None
        while True:
            args = {"TableName": self.table, "KeyConditionExpression": "tenant_id = :t", "ExpressionAttributeValues": {":t": {"S": self._tenant(tenant_id)}},
                    "ProjectionExpression": "tenant_id, #p", "ExpressionAttributeNames": {"#p": "page"}}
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
                raise RuntimeError("some page status rows could not be deleted")
        return len(keys)


class Recorder:
    """What `indexer.worker.run` calls after each job and after each failed try; never raises."""

    def __init__(self, store: PageStatus, log: Callable[..., None]) -> None:
        self.store, self.log = store, log

    @staticmethod
    def _job(body: str) -> dict | None:
        try:
            job = json.loads(body)
        except ValueError:
            return None
        if isinstance(job, dict) and isinstance(job.get("url"), str) and isinstance(job.get("tenant_id"), str) and "remove_url" not in job and job.get("delete_tenant") is not True:
            return job
        return None  # a removal or a tenant deletion handles its own rows; anything else has none

    def result(self, body: str, results: list[dict], receives: int) -> None:
        job = self._job(body)
        if job is None or not results:
            return
        try:
            status = results[0].get("status")
            if status == "failed":
                self.store.failed(job["tenant_id"], job["url"], str(results[0].get("reason") or "the page could not be indexed"), receives)
            elif status in CLEARING:
                self.store.clear(job["tenant_id"], job["url"], keep_removed=status == "removed")  # "removed": a job older than the removal; the person's `removed` row stays
        except Exception as error:
            self.log(event="page status not recorded", error=type(error).__name__)

    def retry(self, body: str, error: BaseException, receives: int) -> None:
        job = self._job(body)
        if job is None:
            return
        try:
            cause = retry_reason(error)
            if receives >= JOB_MAX_RECEIVES:
                self.store.failed(job["tenant_id"], job["url"], f"gave up after {JOB_MAX_RECEIVES} tries: {cause}", receives)
            else:
                self.store.retrying(job["tenant_id"], job["url"], cause, receives)
        except Exception as failure:
            self.log(event="page status not recorded", error=type(failure).__name__)


def make_page_status() -> PageStatus | None:
    """The store of this deployment, or None when INDEXER_STATUS_TABLE is not set (no status is kept)."""
    if not STATUS_TABLE:
        return None
    import boto3
    from botocore.config import Config

    client = boto3.client("dynamodb", region_name=STATUS_REGION, config=Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 3, "mode": "standard"}))
    return PageStatus(client)
