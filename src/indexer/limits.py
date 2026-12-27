"""Per-account budgets: how much one account may use in an hour and in a day (crawler_architecture.md 11.210 H2, 11.211).

Callers: `indexer.service` (POST /chat and POST /query: tokens), `indexer.ingest_service` (POST /bookmarks and /bookmarks/remove: jobs; POST /upload: uploads).
Bursts are not handled here: the WAF limits those (H3).

The DynamoDB table `bookmark-limits` (on demand, written from TABLE_SPEC) has one item per account and meter:

    tenant_id (HASH)   the tenant, from the verified token, never from a request body
    meter     (RANGE)  "tokens", "jobs" or "uploads" (config.LIMITS)
    v                  a version number: a writer that read version n writes only if the item is still at n
    hour_used, hour_ends, day_used, day_ends   what the window holds and when it ends (epoch seconds); a window with no limit is not kept
    expires            when DynamoDB may delete the item (its TTL attribute): after both windows have ended

A window starts at the first charge after the previous window ended (not on the clock) and then runs for its full length: 60 minutes, 24 hours.

`reserve(tenant, meter, amount)` adds the estimate to every window if none would pass its limit, else raises `OverLimit` and adds nothing: the item is read, the
new state is worked out here, and it is written back only if nobody else changed it meanwhile (else wait a random moment up to RETRY_WAIT and read again, up to TRIES times). That makes both windows change
together without a transaction. `settle(reservation, actual)` replaces the estimate by the real count in the windows the reservation was made in (a window that
has ended meanwhile is left alone); `release` gives it all back.

A storage failure never stops the product: `reserve` then returns a reservation that charged nothing, logs "limits not checked" (no address, no text) and notes
`limits_error` on the request. Only `OverLimit` is raised.
"""

import random
import sys
import time
from dataclasses import dataclass, field

from indexer import telemetry
from indexer.config import LIMIT_SEARCH_EXTRA, LIMITS, LIMITS_REGION, LIMITS_TABLE

WINDOWS = (("hour", 3600), ("day", 86400))
TRIES = 25  # reads and writes of one reserve when other requests keep changing the same item: 20 at the same instant need up to 20 rounds (11.237: 5 was too few)
RETRY_WAIT = 0.04  # seconds: a request that lost waits a random time up to this before reading again, so the others do not all collide again
TABLE_SPEC = {
    "AttributeDefinitions": [{"AttributeName": "tenant_id", "AttributeType": "S"}, {"AttributeName": "meter", "AttributeType": "S"}],
    "KeySchema": [{"AttributeName": "tenant_id", "KeyType": "HASH"}, {"AttributeName": "meter", "KeyType": "RANGE"}],
    "BillingMode": "PAY_PER_REQUEST",
}
TTL_ATTRIBUTE = "expires"


class OverLimit(Exception):
    """The account has used a window's budget. `window` is "hour" or "day", `retry_after` the seconds until that window ends, `resets_at` when (epoch seconds)."""

    def __init__(self, meter: str, window: str, retry_after: int, resets_at: int) -> None:
        super().__init__(f"{meter} {window} limit")
        self.meter, self.window, self.retry_after, self.resets_at = meter, window, retry_after, resets_at

    def message(self) -> str:
        return f"You have reached your {'hourly' if self.window == 'hour' else 'daily'} limit. Try again in {wait_text(self.retry_after)}."


def wait_text(seconds: int) -> str:
    """"under a minute", "5 minutes", "about 3 hours": a wait in words (rounded up, so it is never too short)."""
    if seconds <= 60:
        return "under a minute"
    if seconds <= 90 * 60:
        return f"{-(-seconds // 60)} minutes"
    return f"about {-(-seconds // 3600)} hours"


@dataclass
class Reservation:
    """What `reserve` charged: `ends` maps each charged window to the time it ends. `charged` is False when storage failed (nothing was added)."""
    tenant_id: str
    meter: str
    amount: int
    ends: dict[str, int] = field(default_factory=dict)
    charged: bool = True
    settled: bool = False  # a reservation is settled once; a second settle or release does nothing


class Limiter:
    def __init__(self, client, table: str = LIMITS_TABLE, limits: dict | None = None, clock=time.time, sleep=time.sleep) -> None:
        self.client, self.table, self.limits, self.clock, self.sleep = client, table, LIMITS if limits is None else limits, clock, sleep

    def _windows(self, meter: str) -> list[tuple[str, int, int]]:
        """(name, seconds, limit) of the windows that have a limit for this meter."""
        configured = self.limits[meter]
        return [(name, seconds, configured[name]) for name, seconds in WINDOWS if configured.get(name) is not None]

    def reserve(self, tenant_id: str, meter: str, amount: int) -> Reservation:
        try:
            return self._reserve(tenant_id, meter, amount)
        except OverLimit:
            raise
        except Exception as error:  # DynamoDB unreachable or throttled, a missing table, a permission: the request goes through
            self._failed("reserve", error)
            return Reservation(tenant_id, meter, amount, charged=False)

    def _reserve(self, tenant_id: str, meter: str, amount: int) -> Reservation:
        key = {"tenant_id": {"S": tenant_id}, "meter": {"S": meter}}
        windows = self._windows(meter)
        for _ in range(TRIES):
            now = int(self.clock())
            item = self.client.get_item(TableName=self.table, Key=key, ConsistentRead=True).get("Item", {})
            version = int(item["v"]["N"]) if "v" in item else None
            state: dict[str, tuple[int, int]] = {}
            over: OverLimit | None = None
            for name, seconds, limit in windows:
                used, ends = int(item.get(f"{name}_used", {"N": "0"})["N"]), int(item.get(f"{name}_ends", {"N": "0"})["N"])
                if ends <= now:  # no window yet, or the last one has ended: this charge starts a new one
                    used, ends = 0, 0
                if used + amount > limit:
                    wait = ends - now if ends else seconds  # an amount that can never fit waits a whole window
                    if over is None or wait > over.retry_after:
                        over = OverLimit(meter, name, wait, now + wait)
                state[name] = (used, ends)
            if over is not None:
                raise over
            values = {":v": {"N": str((version or 0) + 1)}}
            sets = ["v = :v"]
            reserved: dict[str, int] = {}
            latest = now
            for name, seconds, _limit in windows:
                used, ends = state[name]
                ends = ends or now + seconds
                sets += [f"{name}_used = :{name}u", f"{name}_ends = :{name}e"]
                values[f":{name}u"], values[f":{name}e"] = {"N": str(used + amount)}, {"N": str(ends)}
                reserved[name] = ends
                latest = max(latest, ends)
            sets.append(f"{TTL_ATTRIBUTE} = :x")
            values[":x"] = {"N": str(latest + 3600)}
            condition = "attribute_not_exists(v)"
            if version is not None:
                condition, values[":seen"] = "v = :seen", {"N": str(version)}
            try:
                self.client.update_item(TableName=self.table, Key=key, UpdateExpression="SET " + ", ".join(sets), ConditionExpression=condition,
                                        ExpressionAttributeValues=values)
            except self.client.exceptions.ConditionalCheckFailedException:
                self.sleep(random.uniform(0, RETRY_WAIT))  # another request changed the item between the read and the write: wait a little, read it again
                continue
            return Reservation(tenant_id, meter, amount, reserved)
        raise RuntimeError("limits: the item kept changing")

    def usage(self, tenant_id: str) -> dict:
        """What the account has used, for showing it (11.280): `{"now", "meters": {meter: {window: {"used", "limit", "resets_at"}}}}` for every meter and window
        that has a limit. `resets_at` (epoch seconds) is None while the window has not started (nothing charged in it, or the last one has ended). Read only: it never
        charges and never starts a window. A storage failure is raised (the caller says "unavailable"); only `reserve` fails open."""
        now = int(self.clock())
        meters: dict[str, dict] = {}
        for meter in self.limits:
            windows = self._windows(meter)
            if not windows:
                continue
            item = self.client.get_item(TableName=self.table, Key={"tenant_id": {"S": tenant_id}, "meter": {"S": meter}}, ConsistentRead=True).get("Item", {})
            shown = {}
            for name, _seconds, limit in windows:
                used, ends = int(item.get(f"{name}_used", {"N": "0"})["N"]), int(item.get(f"{name}_ends", {"N": "0"})["N"])
                if ends <= now:  # no window yet, or it has ended: nothing used in the current one
                    used, ends = 0, 0
                shown[name] = {"used": max(0, used), "limit": limit, "resets_at": ends or None}
            meters[meter] = shown
        return {"now": now, "meters": meters}

    def settle(self, reservation: Reservation, actual: int) -> None:
        """Replace the reservation's estimate by the real count (more or less). No-op when nothing was charged or it was settled before."""
        delta = int(actual) - reservation.amount
        if not reservation.charged or reservation.settled or delta == 0:
            return
        reservation.settled = True
        for name, ends in reservation.ends.items():
            try:
                self.client.update_item(
                    TableName=self.table, Key={"tenant_id": {"S": reservation.tenant_id}, "meter": {"S": reservation.meter}},
                    UpdateExpression=f"ADD {name}_used :d", ConditionExpression=f"{name}_ends = :e",
                    ExpressionAttributeValues={":d": {"N": str(delta)}, ":e": {"N": str(ends)}})
            except self.client.exceptions.ConditionalCheckFailedException:
                continue  # that window has ended and a new one has begun: the charge is not carried over
            except Exception as error:
                self._failed("settle", error)

    def release(self, reservation: Reservation) -> None:
        self.settle(reservation, 0)

    @staticmethod
    def _failed(step: str, error: BaseException) -> None:
        telemetry.note(limits_error=type(error).__name__)
        print(f"limits not checked ({step}): {type(error).__name__}: {str(error)[:200]}", file=sys.stderr, flush=True)


def make_limiter() -> Limiter | None:
    """The limiter of this deployment, or None when INDEXER_LIMITS_TABLE is not set (nothing is limited)."""
    if not LIMITS_TABLE:
        return None
    import boto3
    from botocore.config import Config

    client = boto3.client("dynamodb", region_name=LIMITS_REGION, config=Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 3, "mode": "standard"}))
    return Limiter(client)


def settle_turn(limiter: Limiter, reservation: Reservation, fields: dict, searched: bool | None = None) -> None:
    """Replace the estimate of a chat turn or a query by what the request really used, read from the request's telemetry `fields` (the router's tokens, the
    generator's tokens, whether the answer came from the cache or the stream was dropped). A search adds LIMIT_SEARCH_EXTRA for the embedding and rerank calls.
    `searched` overrides the field of that name (a query always searched). A stream that was dropped before the generator reported keeps the whole estimate:
    the model was probably still being paid."""
    router = int(fields.get("router_prompt_tokens") or 0) + int(fields.get("router_completion_tokens") or 0)
    if fields.get("cache") == "hit":  # nothing but the router was paid for
        return limiter.settle(reservation, router)
    if "prompt_tokens" in fields:
        searched = fields.get("searched") if searched is None else searched
        return limiter.settle(reservation, router + int(fields.get("prompt_tokens") or 0) + int(fields.get("completion_tokens") or 0)
                              + (LIMIT_SEARCH_EXTRA if searched else 0))
    if fields.get("client_gone"):
        return
    limiter.settle(reservation, router)  # it failed before there was an answer: only what was spent counts
