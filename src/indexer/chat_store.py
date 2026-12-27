"""The chat store: a tenant's chat sessions and their turns in DynamoDB (crawler_architecture.md 11.134 and 11.135).

One table, on-demand, every key starts with the tenant id, which comes only from the verified token (never from a request body):

  a session's partition   PK = T#<tenant>#S#<session>
    SK = META             the session: title, archived, turn_count, created_at, updated_at, and GSI1PK / GSI1SK
    SK = TURN#000001 ...  a turn: the message, the standalone question, the answer, the confidence, the chunk ids, the sources
  GSI1 (a tenant's sessions, newest first)   GSI1PK = T#<tenant>   GSI1SK = A#<updated_at>#<session> (active), P#... (active and pinned, 11.279) or X#... (archived)
                                             only META items carry them, so the index lists sessions and never turns.

No chunk text is stored: a turn holds chunk ids (the texts are fetched from Pinecone by id when a later turn needs them) and the source addresses
and headings that the answer showed. Retention (user, 2026-12-23): a turn is kept CHAT_TURN_DAYS after it was written unless it is one of the
newest CHAT_KEEP_NEWEST_TURNS of its session; DynamoDB's own expiry (`expires_at`) does it, with no scheduled job: when a new turn pushes an older one
out of that window, the older one gets `created_epoch + CHAT_TURN_DAYS days`. The newest turns and the session item expire together
CHAT_SESSION_IDLE_DAYS (180) after the session's last turn (user, 2026-12-23): every new turn moves that date on, for the session item and for the
turns of the window (a best-effort second write: if it fails, those turns keep their earlier date). Opening a session does not move it.
DynamoDB deletes expired items lazily (within about two days), so reads ignore an item whose `expires_at` has passed.

A resent message is recognised by a marker item written in the same transaction as the turn (11.149): PK = T#<tenant>#M#<message id>, SK = MSG, holding the
session id, the turn number and a hash of the message (no text), `expires_at` = CHAT_MESSAGE_ID_SECONDS (24 h) after it was written. A marker is never in the
sessions index. Deleting a session leaves its markers to expire; the engine removes a stale one it meets.

A lease (11.152): while a task answers a follow-up it holds an item SK = LOCK in the session's partition (`owner`, `expires_at` = CHAT_LEASE_SECONDS ahead), taken with
"no item, or expired", so another task's message for the same session is refused at once; it is deleted (only by its owner) when the turn ends, or runs out by itself.

Isolation: the key of every call is built from the tenant id given here, so another tenant's session id finds nothing; every item also holds its
`tenant_id`, which every read checks. IAM cannot enforce it (one role serves all tenants), so the tests try every route across tenants.
"""

import base64
import hashlib
import json
import re
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal

from botocore.exceptions import ClientError

from indexer.config import CHAT_KEEP_NEWEST_TURNS, CHAT_LEASE_SECONDS, CHAT_MAX_ACTIVE_SESSIONS, CHAT_MESSAGE_ID_SECONDS, CHAT_REGION, CHAT_SESSION_IDLE_DAYS, CHAT_TABLE, CHAT_TURN_DAYS
from indexer.tenants import TENANT_ID

SESSION_ID = re.compile(r"[0-9a-f]{32}")
CHUNK_ID = re.compile(r"[0-9a-f]{20}")
MESSAGE_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")  # made by the client, one per message the user sends
PAGE_ID = re.compile(r"[0-9a-f]{16}")  # a page as the cache names it (indexer.cache.page_id)
CONFIDENCES = {"low", "medium", "high", "none"}
MESSAGE_MAX_CHARS, ANSWER_MAX_CHARS, TITLE_CHARS = 4_000, 30_000, 80
TURN_FIELDS = {"user_message": str, "standalone_question": str, "searched": bool, "answer": str, "confidence": str, "abstained": bool,
               "chunk_ids": list, "sources": list, "cached": bool, "pipeline_version": str, "page_versions": dict}
REQUIRED = ("user_message", "answer", "searched")

# The table, as DynamoDB takes it: the tests create it with this, and deploy/dynamodb/chats-table.json is written from it.
TABLE_SPEC = {
    "AttributeDefinitions": [{"AttributeName": name, "AttributeType": "S"} for name in ("PK", "SK", "GSI1PK", "GSI1SK")],
    "KeySchema": [{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
    "GlobalSecondaryIndexes": [{"IndexName": "GSI1", "KeySchema": [{"AttributeName": "GSI1PK", "KeyType": "HASH"}, {"AttributeName": "GSI1SK", "KeyType": "RANGE"}],
                                "Projection": {"ProjectionType": "INCLUDE", "NonKeyAttributes": ["session_id", "tenant_id", "title", "archived", "turn_count", "created_at", "updated_at"]}}],
    "BillingMode": "PAY_PER_REQUEST",
}


class ChatStoreError(Exception):
    pass


class SessionNotFound(ChatStoreError):
    """No such session for this tenant (it may exist for another: the two cases look the same)."""


class TooManySessions(ChatStoreError):
    """The tenant already has the maximum of active sessions."""


class DuplicateMessage(ChatStoreError):
    """A turn with this message id was already stored (a resend that lost a race with the first try)."""


def message_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:32]


class TurnConflict(ChatStoreError):
    """The turn number was taken by another request, or the caller's idea of the next number is stale."""


def _pk(tenant: str, session: str) -> str:
    if not TENANT_ID.fullmatch(tenant or ""):
        raise ValueError("a valid tenant id is required")
    if not SESSION_ID.fullmatch(session or ""):
        raise ValueError("a valid session id is required")
    return f"T#{tenant}#S#{session}"


def _tenant_key(tenant: str) -> str:
    if not TENANT_ID.fullmatch(tenant or ""):
        raise ValueError("a valid tenant id is required")
    return f"T#{tenant}"


def clean_turn(turn: dict) -> dict:
    """The turn as it is stored: only known fields, right types, bounded sizes. Anything else (a chunk's text, for one) is refused."""
    extra = set(turn) - set(TURN_FIELDS)
    if extra:
        raise ValueError(f"unknown turn fields: {sorted(extra)}")
    if any(name not in turn for name in REQUIRED):
        raise ValueError(f"a turn needs {REQUIRED}")
    for name, kind in TURN_FIELDS.items():
        if name in turn and not isinstance(turn[name], kind):
            raise ValueError(f"{name} must be {kind.__name__}")
    out = dict(turn)
    if not out["user_message"].strip() or len(out["user_message"]) > MESSAGE_MAX_CHARS or len(out.get("standalone_question", "")) > MESSAGE_MAX_CHARS:
        raise ValueError("the message is empty or too long")
    if len(out["answer"]) > ANSWER_MAX_CHARS:
        raise ValueError("the answer is too long")
    if out.get("confidence", "none") not in CONFIDENCES:
        raise ValueError("unknown confidence")
    versions = out.get("page_versions", {})
    if len(versions) > 50 or not all(isinstance(k, str) and PAGE_ID.fullmatch(k) and isinstance(v, str) and v.isdigit() and len(v) <= 20 for k, v in versions.items()):
        raise ValueError("page_versions maps up to 50 page ids (16 hex characters) to their counters (numbers as text)")
    ids = out.get("chunk_ids", [])
    if len(ids) > 50 or not all(isinstance(i, str) and CHUNK_ID.fullmatch(i) for i in ids):
        raise ValueError("chunk_ids must be up to 50 chunk ids")
    sources = out.get("sources", [])
    if len(sources) > 20:
        raise ValueError("too many sources")
    clean_sources = []
    for source in sources:
        if not isinstance(source, dict) or set(source) - {"url", "title", "heading_path", "rerank_score"}:
            raise ValueError("a source holds url, title, heading_path and rerank_score only")
        clean = {"url": str(source.get("url", ""))[:2048], "heading_path": str(source.get("heading_path", ""))[:500],
                 "rerank_score": round(float(source.get("rerank_score", 0.0)), 4)}
        if source.get("title"):  # the page title, so the router can name the pages a chat holds without a lookup (11.139)
            clean["title"] = str(source["title"])[:200]
        clean_sources.append(clean)
    if "sources" in out:
        out["sources"] = clean_sources
    return out


def _to_dynamo(value):
    if isinstance(value, float):
        return Decimal(str(round(value, 4)))
    if isinstance(value, dict):
        return {k: _to_dynamo(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_dynamo(v) for v in value]
    return value


def _from_dynamo(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _from_dynamo(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_from_dynamo(v) for v in value]
    return value


class ChatStore:
    def __init__(self, client, table: str = CHAT_TABLE, *, keep_newest: int = CHAT_KEEP_NEWEST_TURNS, turn_days: int = CHAT_TURN_DAYS,
                 max_active: int = CHAT_MAX_ACTIVE_SESSIONS, idle_days: int = CHAT_SESSION_IDLE_DAYS, message_seconds: int = CHAT_MESSAGE_ID_SECONDS, lease_seconds: int = CHAT_LEASE_SECONDS, clock=time.time,
                 new_id=lambda: uuid.uuid4().hex) -> None:
        from boto3.dynamodb.types import TypeDeserializer, TypeSerializer

        self.client, self.table, self.keep_newest, self.turn_seconds = client, table, keep_newest, turn_days * 86_400
        self.max_active, self.clock, self.new_id, self.idle_seconds = max_active, clock, new_id, idle_days * 86_400
        self.message_seconds, self.lease_seconds = message_seconds, lease_seconds
        self._ser, self._de = TypeSerializer(), TypeDeserializer()

    # -- encoding -----------------------------------------------------------------------------------------------------------------
    def _enc(self, item: dict) -> dict:
        return {k: self._ser.serialize(_to_dynamo(v)) for k, v in item.items()}

    def _dec(self, item: dict) -> dict:
        return {k: _from_dynamo(self._de.deserialize(v)) for k, v in item.items()}

    def _iso(self, epoch: float) -> str:
        return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def _cursor_out(self, key: dict | None) -> str | None:
        return base64.urlsafe_b64encode(json.dumps(key).encode()).decode() if key else None

    def _cursor_in(self, cursor: str | None, tenant: str) -> dict | None:
        if not cursor:
            return None
        try:
            key = json.loads(base64.urlsafe_b64decode(cursor.encode()))
            owner = key.get("GSI1PK", key.get("PK", {})).get("S", "")
        except (ValueError, AttributeError):
            raise ValueError("bad cursor") from None
        if not owner.startswith(f"T#{tenant}"):  # a cursor of another tenant is refused
            raise ValueError("bad cursor")
        return key

    def _gsi_sk(self, archived: bool, updated_at: str, session: str, pinned: bool = False) -> str:
        return f"{'X' if archived else 'P' if pinned else 'A'}#{updated_at}#{session}"

    @staticmethod
    def _state_guard(archived: bool, pinned: bool) -> str:
        """The condition that the archived and pinned flags are still what the caller read (a chat without the attribute counts as not set)."""
        return ("archived = :arch" if archived else "(attribute_not_exists(archived) OR archived = :arch)") + " AND " + \
               ("pinned = :pin" if pinned else "(attribute_not_exists(pinned) OR pinned = :pin)")

    # -- reading -------------------------------------------------------------------------------------------------------------------
    def _meta(self, tenant: str, session: str) -> dict:
        got = self.client.get_item(TableName=self.table, Key={"PK": {"S": _pk(tenant, session)}, "SK": {"S": "META"}}, ConsistentRead=True)
        if "Item" not in got:
            raise SessionNotFound(session)
        item = self._dec(got["Item"])
        if item.get("tenant_id") != tenant or (item.get("expires_at") is not None and item["expires_at"] <= self.clock()):  # a second guard besides the key; an idle session
            raise SessionNotFound(session)  # that DynamoDB has not deleted yet is gone already
        return item

    @staticmethod
    def _public(item: dict) -> dict:
        return {k: v for k, v in item.items() if k not in ("PK", "SK", "GSI1PK", "GSI1SK", "created_epoch", "expires_at")}

    def get_session(self, tenant: str, session: str) -> dict:
        return self._public(self._meta(tenant, session))

    def recent_turns(self, tenant: str, session: str, limit: int) -> list[dict]:
        """The last `limit` turns, oldest first (the context of the next answer). A strongly consistent read: the turn just written is there."""
        self._meta(tenant, session)  # the session must exist for this tenant
        found = self.client.query(TableName=self.table, ConsistentRead=True, ScanIndexForward=False, Limit=limit,
                                  KeyConditionExpression="PK = :pk AND SK BETWEEN :lo AND :hi",
                                  ExpressionAttributeValues={":pk": {"S": _pk(tenant, session)}, ":lo": {"S": "TURN#000000"}, ":hi": {"S": "TURN#999999"}})
        return [self._public(item) for item in self._live(tenant, [self._dec(i) for i in found.get("Items", [])])][::-1]

    def _live(self, tenant: str, items: list[dict]) -> list[dict]:
        now = self.clock()
        return [i for i in items if i.get("tenant_id") == tenant and not (i.get("expires_at") is not None and i["expires_at"] <= now)]

    def load_session(self, tenant: str, session: str, limit: int = 50, cursor: str | None = None) -> dict:
        """A session to open: its data and a page of turns, oldest first; `cursor` continues."""
        meta = self.get_session(tenant, session)
        args = {"TableName": self.table, "Limit": limit, "KeyConditionExpression": "PK = :pk AND SK BETWEEN :lo AND :hi",
                "ExpressionAttributeValues": {":pk": {"S": _pk(tenant, session)}, ":lo": {"S": "TURN#000000"}, ":hi": {"S": "TURN#999999"}}}
        start = self._cursor_in(cursor, tenant)
        if start:
            args["ExclusiveStartKey"] = start
        found = self.client.query(**args)
        turns = [self._public(i) for i in self._live(tenant, [self._dec(i) for i in found.get("Items", [])])]
        return {"session": meta, "turns": turns, "cursor": self._cursor_out(found.get("LastEvaluatedKey"))}

    def _query_sessions(self, tenant: str, prefix: str, limit: int | None, start: dict | None) -> dict:
        args = {"TableName": self.table, "IndexName": "GSI1", "ScanIndexForward": False, "KeyConditionExpression": "GSI1PK = :t AND begins_with(GSI1SK, :p)",
                "ExpressionAttributeValues": {":t": {"S": _tenant_key(tenant)}, ":p": {"S": prefix}}}
        if limit is not None:
            args["Limit"] = limit
        if start:
            args["ExclusiveStartKey"] = start
        return self.client.query(**args)

    def list_sessions(self, tenant: str, *, archived: bool = False, limit: int = 20, cursor: str | None = None) -> dict:
        """The tenant's sessions, newest first; the active ones, or the archived ones. The active ones start with all the pinned ones (`pinned` true) on the first
        page, so a page can hold more than `limit`; the pages after it (with a cursor) hold the unpinned ones only (11.279)."""
        start = self._cursor_in(cursor, tenant)
        mine = lambda found: [self._dec(i) for i in found.get("Items", []) if self._dec(i).get("tenant_id") == tenant]  # noqa: E731
        pinned: list[dict] = []
        if not archived and not start:
            begin = None
            while True:  # a tenant has few active chats (CHAT_MAX_ACTIVE_SESSIONS), so this is one request
                found = self._query_sessions(tenant, "P#", None, begin)
                pinned += [{**self._public(i), "pinned": True} for i in mine(found)]
                begin = found.get("LastEvaluatedKey")
                if not begin:
                    break
        found = self._query_sessions(tenant, "X#" if archived else "A#", limit, start)
        rest = [{**self._public(i), "pinned": False} for i in mine(found)]
        return {"sessions": pinned + rest, "cursor": self._cursor_out(found.get("LastEvaluatedKey"))}

    def count_active(self, tenant: str) -> int:
        """The active chats, pinned or not."""
        total = 0
        for prefix in ("A#", "P#"):
            start = None
            while True:
                args = {"TableName": self.table, "IndexName": "GSI1", "Select": "COUNT", "KeyConditionExpression": "GSI1PK = :t AND begins_with(GSI1SK, :p)",
                        "ExpressionAttributeValues": {":t": {"S": _tenant_key(tenant)}, ":p": {"S": prefix}}}
                if start:
                    args["ExclusiveStartKey"] = start
                found = self.client.query(**args)
                total += found["Count"]
                start = found.get("LastEvaluatedKey")
                if not start:
                    break
        return total

    # -- writing -------------------------------------------------------------------------------------------------------------------
    def _turn_item(self, tenant: str, session: str, number: int, turn: dict, now: float) -> dict:
        return {"PK": _pk(tenant, session), "SK": f"TURN#{number:06d}", "tenant_id": tenant, "session_id": session, "turn": number,
                "created_at": self._iso(now), "created_epoch": int(now), **turn}

    def _marker_put(self, tenant: str, session: str, number: int, message_id: str, message: str, now: float) -> dict:
        if not MESSAGE_ID.fullmatch(message_id or ""):
            raise ValueError("a valid message id is required")
        item = {"PK": f"{_tenant_key(tenant)}#M#{message_id}", "SK": "MSG", "tenant_id": tenant, "session_id": session, "turn": number,
                "text_hash": message_hash(message), "expires_at": int(now) + self.message_seconds}
        return {"Put": {"TableName": self.table, "Item": self._enc(item), "ConditionExpression": "attribute_not_exists(PK) OR expires_at <= :now",
                        "ExpressionAttributeValues": {":now": {"N": str(int(now))}}}}

    def find_message(self, tenant: str, message_id: str) -> dict | None:
        """{"session_id", "turn", "text_hash"} of the turn stored for this message id in the last 24 hours, or None."""
        if not MESSAGE_ID.fullmatch(message_id or ""):
            raise ValueError("a valid message id is required")
        got = self.client.get_item(TableName=self.table, Key={"PK": {"S": f"{_tenant_key(tenant)}#M#{message_id}"}, "SK": {"S": "MSG"}}, ConsistentRead=True)
        if "Item" not in got:
            return None
        item = self._dec(got["Item"])
        if item.get("tenant_id") != tenant or item.get("expires_at", 0) <= self.clock():
            return None
        return {k: item[k] for k in ("session_id", "turn", "text_hash")}

    def forget_message(self, tenant: str, message_id: str) -> None:
        """Remove a marker whose turn is gone (the session was deleted), so that the id can be used again."""
        if not MESSAGE_ID.fullmatch(message_id or ""):
            raise ValueError("a valid message id is required")
        self.client.delete_item(TableName=self.table, Key={"PK": {"S": f"{_tenant_key(tenant)}#M#{message_id}"}, "SK": {"S": "MSG"}})

    def acquire_lease(self, tenant: str, session: str, owner: str) -> bool:
        """Take the session for one turn: True, or False when another turn holds it (and its lease has not run out)."""
        now = int(self.clock())
        item = {"PK": _pk(tenant, session), "SK": "LOCK", "tenant_id": tenant, "session_id": session, "owner": owner, "expires_at": now + self.lease_seconds}
        try:
            self.client.put_item(TableName=self.table, Item=self._enc(item), ConditionExpression="attribute_not_exists(PK) OR expires_at <= :now",
                                 ExpressionAttributeValues={":now": {"N": str(now)}})
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def release_lease(self, tenant: str, session: str, owner: str) -> None:
        """Give the session back, if this owner still holds it (a lease that ran out and was taken by another turn is left alone)."""
        try:
            self.client.delete_item(TableName=self.table, Key={"PK": {"S": _pk(tenant, session)}, "SK": {"S": "LOCK"}}, ConditionExpression="#o = :o",
                                    ExpressionAttributeNames={"#o": "owner"}, ExpressionAttributeValues={":o": {"S": owner}})
        except ClientError as error:
            if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise

    def get_turn(self, tenant: str, session: str, number: int) -> dict | None:
        """One stored turn as `load_session` gives it, or None if it is gone. SessionNotFound if the session is not this tenant's or has expired."""
        self._meta(tenant, session)
        got = self.client.get_item(TableName=self.table, Key={"PK": {"S": _pk(tenant, session)}, "SK": {"S": f"TURN#{number:06d}"}}, ConsistentRead=True)
        live = self._live(tenant, [self._dec(got["Item"])]) if "Item" in got else []
        return self._public(live[0]) if live else None

    @staticmethod
    def _cancelled(error: ClientError) -> list[str | None] | None:
        """The reasons of a cancelled transaction, one per item, or None if the error is something else."""
        if error.response["Error"]["Code"] != "TransactionCanceledException":
            return None
        return [r.get("Code") for r in error.response.get("CancellationReasons", [])]

    def create_session(self, tenant: str, turn: dict, title: str | None = None, message_id: str | None = None) -> str:
        """A new session with its first turn, in one transaction. TooManySessions when the tenant has the maximum of active ones."""
        turn = clean_turn(turn)
        if self.count_active(tenant) >= self.max_active:  # read from the index: two requests at once may overshoot by one, which is harmless
            raise TooManySessions(tenant)
        session, now = self.new_id(), self.clock()
        iso = self._iso(now)
        idle_end = int(now) + self.idle_seconds
        meta = {"PK": _pk(tenant, session), "SK": "META", "tenant_id": tenant, "session_id": session, "title": (title or turn["user_message"]).strip()[:TITLE_CHARS],
                "archived": False, "pinned": False, "turn_count": 1, "created_at": iso, "updated_at": iso, "GSI1PK": _tenant_key(tenant), "GSI1SK": self._gsi_sk(False, iso, session),
                "expires_at": idle_end}
        first = {**self._turn_item(tenant, session, 1, turn, now), "expires_at": idle_end}
        items = [{"Put": {"TableName": self.table, "Item": self._enc(meta), "ConditionExpression": "attribute_not_exists(PK)"}},
                 {"Put": {"TableName": self.table, "Item": self._enc(first), "ConditionExpression": "attribute_not_exists(PK)"}}]
        if message_id is not None:
            items.append(self._marker_put(tenant, session, 1, message_id, turn["user_message"], now))
        try:
            self.client.transact_write_items(TransactItems=items)
        except ClientError as error:
            reasons = self._cancelled(error)
            if message_id is not None and reasons and reasons[-1] == "ConditionalCheckFailed":  # nothing was written: the first try stored this message
                raise DuplicateMessage(message_id) from None
            raise
        return session

    def append_turn(self, tenant: str, session: str, turn: dict, *, expected_turn: int | None = None, message_id: str | None = None) -> int:
        """Add the next turn; returns its number. `expected_turn` is the number the caller believes is next (last read turn + 1): a different one, or
        another request writing the same number first, is TurnConflict. A turn that falls out of the newest CHAT_KEEP_NEWEST_TURNS gets its expiry.
        The list key written with the turn carries the chat's archived and pinned flags; if the chat was pinned, unpinned or archived between the read and the
        write (a person can do that while an answer is being written) the write is refused and tried once more with the new flags (11.279)."""
        turn = clean_turn(turn)
        meta = self._meta(tenant, session)
        try:
            return self._append_turn(tenant, session, turn, meta, expected_turn, message_id)
        except TurnConflict:
            fresh = self._meta(tenant, session)
            flags = lambda m: (bool(m.get("archived")), bool(m.get("pinned")))  # noqa: E731
            if fresh["turn_count"] == meta["turn_count"] and flags(fresh) != flags(meta):
                return self._append_turn(tenant, session, turn, fresh, expected_turn, message_id)
            raise

    def _append_turn(self, tenant: str, session: str, turn: dict, meta: dict, expected_turn: int | None, message_id: str | None) -> int:
        number, now = meta["turn_count"] + 1, self.clock()
        if expected_turn is not None and expected_turn != number:
            raise TurnConflict(f"the next turn is {number}")
        iso = self._iso(now)
        archived, pinned = bool(meta.get("archived")), bool(meta.get("pinned"))
        idle_end = int(now) + self.idle_seconds
        items = [
            {"Put": {"TableName": self.table, "Item": self._enc({**self._turn_item(tenant, session, number, turn, now), "expires_at": idle_end}),
                     "ConditionExpression": "attribute_not_exists(PK)"}},
            {"Update": {"TableName": self.table, "Key": {"PK": {"S": _pk(tenant, session)}, "SK": {"S": "META"}},
                        "UpdateExpression": "SET turn_count = :n, updated_at = :u, GSI1SK = :g, expires_at = :e", "ConditionExpression": "turn_count = :prev AND " + self._state_guard(archived, pinned),
                        "ExpressionAttributeValues": {":n": {"N": str(number)}, ":prev": {"N": str(number - 1)}, ":u": {"S": iso}, ":g": {"S": self._gsi_sk(archived, iso, session, pinned)},
                                                      ":arch": {"BOOL": archived}, ":pin": {"BOOL": pinned},
                                                      ":e": {"N": str(idle_end)}}}}]
        if number > self.keep_newest:  # the turn that just left the newest window expires CHAT_TURN_DAYS after it was written
            items.append({"Update": {"TableName": self.table, "Key": {"PK": {"S": _pk(tenant, session)}, "SK": {"S": f"TURN#{number - self.keep_newest:06d}"}},
                                     "UpdateExpression": "SET expires_at = created_epoch + :ttl", "ConditionExpression": "attribute_exists(PK)",
                                     "ExpressionAttributeValues": {":ttl": {"N": str(self.turn_seconds)}}}})
        core, extra = items[:2], items[2:]
        marker = [self._marker_put(tenant, session, number, message_id, turn["user_message"], now)] if message_id is not None else []
        for batch in ([core + extra + marker] + ([core + marker] if extra else [])):  # the second: without the expiry of an old turn that is gone already
            try:
                self.client.transact_write_items(TransactItems=batch)
                break
            except ClientError as error:
                reasons = self._cancelled(error)
                if reasons is None:
                    raise
                failed = lambda i: i < len(reasons) and reasons[i] == "ConditionalCheckFailed"  # noqa: E731
                if marker and failed(len(batch) - 1):
                    raise DuplicateMessage(message_id) from None
                if failed(0) or failed(1):
                    raise TurnConflict("another request wrote this turn first") from None
                if not (extra and len(batch) == len(core) + len(extra) + len(marker) and failed(2)):
                    raise
        self._renew_window(tenant, session, number, idle_end)
        return number

    def _renew_window(self, tenant: str, session: str, number: int, idle_end: int) -> None:
        """Move on the expiry of the turns that are still in the newest window (all but the one just written). Best effort: a turn that is already gone, or a
        write that fails, leaves those turns with their earlier date, which is never before the session item's earlier one."""
        first = max(1, number - self.keep_newest + 1)
        items = [{"Update": {"TableName": self.table, "Key": {"PK": {"S": _pk(tenant, session)}, "SK": {"S": f"TURN#{n:06d}"}},
                             "UpdateExpression": "SET expires_at = :e", "ConditionExpression": "attribute_exists(PK)",
                             "ExpressionAttributeValues": {":e": {"N": str(idle_end)}}}} for n in range(first, number)]
        try:
            for start in range(0, len(items), 90):
                self.client.transact_write_items(TransactItems=items[start:start + 90])
        except ClientError:
            pass

    def set_archived(self, tenant: str, session: str, archived: bool) -> None:
        """Archive or bring back a chat. An archived chat is never pinned: archiving unpins it (11.279)."""
        meta = self._meta(tenant, session)
        if bool(meta.get("archived")) == archived:
            return
        if not archived and self.count_active(tenant) >= self.max_active:  # bringing one back counts like a new one
            raise TooManySessions(tenant)
        self.client.update_item(TableName=self.table, Key={"PK": {"S": _pk(tenant, session)}, "SK": {"S": "META"}},
                                UpdateExpression="SET archived = :a, pinned = :p, GSI1SK = :g", ConditionExpression="attribute_exists(PK)",
                                ExpressionAttributeValues={":a": {"BOOL": archived}, ":p": {"BOOL": False}, ":g": {"S": self._gsi_sk(archived, meta["updated_at"], session)}})

    def set_pinned(self, tenant: str, session: str, pinned: bool) -> None:
        """Pin or unpin an active chat (11.279). An archived chat cannot be pinned (ValueError). Pinned chats keep their order by last activity."""
        meta = self._meta(tenant, session)
        if pinned and meta.get("archived"):
            raise ValueError("an archived chat cannot be pinned")
        if bool(meta.get("pinned")) == pinned:
            return
        self.client.update_item(TableName=self.table, Key={"PK": {"S": _pk(tenant, session)}, "SK": {"S": "META"}},
                                UpdateExpression="SET pinned = :p, GSI1SK = :g", ConditionExpression="attribute_exists(PK) AND (attribute_not_exists(archived) OR archived = :no)",
                                ExpressionAttributeValues={":p": {"BOOL": pinned}, ":no": {"BOOL": False}, ":g": {"S": self._gsi_sk(False, meta["updated_at"], session, pinned)}})

    def rename(self, tenant: str, session: str, title: str) -> None:
        self._meta(tenant, session)
        if not title.strip():
            raise ValueError("a title is needed")
        self.client.update_item(TableName=self.table, Key={"PK": {"S": _pk(tenant, session)}, "SK": {"S": "META"}}, UpdateExpression="SET title = :t",
                                ConditionExpression="attribute_exists(PK)", ExpressionAttributeValues={":t": {"S": title.strip()[:TITLE_CHARS]}})

    def retitle(self, tenant: str, session: str, title: str, expected: str) -> bool:
        """Replace the title only while it still is `expected` (the first-message title): a rename made in the meantime is kept. True when changed (11.271)."""
        title = title.strip()[:TITLE_CHARS]
        if not title:
            return False
        try:
            self.client.update_item(TableName=self.table, Key={"PK": {"S": _pk(tenant, session)}, "SK": {"S": "META"}}, UpdateExpression="SET title = :t",
                                    ConditionExpression="attribute_exists(PK) AND title = :old",
                                    ExpressionAttributeValues={":t": {"S": title}, ":old": {"S": expected.strip()[:TITLE_CHARS]}})
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def delete_session(self, tenant: str, session: str) -> int:
        """Every item of the session; returns how many (0 when there is no such session for this tenant)."""
        keys, start = [], None
        while True:
            args = {"TableName": self.table, "ConsistentRead": True, "KeyConditionExpression": "PK = :pk", "ProjectionExpression": "PK, SK",
                    "ExpressionAttributeValues": {":pk": {"S": _pk(tenant, session)}}}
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
                raise ChatStoreError("some items could not be deleted")
        return len(keys)

    def delete_tenant(self, tenant: str) -> int:
        """Everything of one tenant (an account deletion); returns how many items."""
        total, start = 0, None
        while True:
            args = {"TableName": self.table, "IndexName": "GSI1", "KeyConditionExpression": "GSI1PK = :t", "ExpressionAttributeValues": {":t": {"S": _tenant_key(tenant)}}}
            if start:
                args["ExclusiveStartKey"] = start
            found = self.client.query(**args)
            for item in found.get("Items", []):
                total += self.delete_session(tenant, self._dec(item)["session_id"])
            start = found.get("LastEvaluatedKey")
            if not start:
                return total


def make_chat_store() -> ChatStore | None:
    """The store of this deployment, or None when INDEXER_CHAT_TABLE is not set (no chat)."""
    if not CHAT_TABLE:
        return None
    import boto3
    from botocore.config import Config

    client = boto3.client("dynamodb", region_name=CHAT_REGION, config=Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 3, "mode": "standard"}))
    return ChatStore(client)
