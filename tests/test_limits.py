"""Per-account budgets (crawler_architecture.md 11.211): fixed windows that start at the first charge, reserve then settle, fail open."""
import boto3
import moto
import pytest

from indexer import telemetry
from indexer.limits import TABLE_SPEC, Limiter, OverLimit, wait_text

TENANT = "t_0123456789abcdef"
OTHER = "t_fedcba9876543210"
LIMITS = {"tokens": {"hour": 5_000, "day": 12_000}, "uploads": {"hour": 3, "day": None}}


class Clock:
    def __init__(self, now: int = 1_800_000_000) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def made(monkeypatch):
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with moto.mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(TableName="bookmark-limits", **TABLE_SPEC)
        clock = Clock()
        yield Limiter(client, "bookmark-limits", LIMITS, clock), clock, client


def item(client, tenant=TENANT, meter="tokens") -> dict:
    return {k: int(v["N"]) for k, v in client.get_item(TableName="bookmark-limits", Key={"tenant_id": {"S": tenant}, "meter": {"S": meter}}).get("Item", {}).items()
            if "N" in v}


def test_the_windows_start_at_the_first_charge_and_run_their_full_length(made):
    limiter, clock, client = made
    r = limiter.reserve(TENANT, "tokens", 1_000)
    start = clock.now
    assert r.ends == {"hour": start + 3_600, "day": start + 86_400}
    clock.now += 1_800  # half an hour later: the same windows, not new ones
    limiter.reserve(TENANT, "tokens", 1_000)
    stored = item(client)
    assert (stored["hour_used"], stored["hour_ends"], stored["day_used"], stored["day_ends"]) == (2_000, start + 3_600, 2_000, start + 86_400)
    assert stored["expires"] == start + 86_400 + 3_600  # DynamoDB may delete the item an hour after both windows ended


def test_over_the_hour_nothing_is_added_and_the_wait_is_until_that_window_ends(made):
    limiter, clock, client = made
    limiter.reserve(TENANT, "tokens", 4_500)
    start = clock.now
    clock.now += 600
    with pytest.raises(OverLimit) as refused:
        limiter.reserve(TENANT, "tokens", 1_000)
    assert (refused.value.window, refused.value.retry_after, refused.value.resets_at) == ("hour", 3_000, start + 3_600)
    assert item(client)["hour_used"] == 4_500 and item(client)["day_used"] == 4_500  # the refused request charged neither window
    limiter.reserve(TENANT, "tokens", 500)  # exactly the limit is allowed
    with pytest.raises(OverLimit):
        limiter.reserve(TENANT, "tokens", 1)


def test_after_the_hour_ends_a_new_hour_starts_at_the_next_charge_and_the_day_keeps_counting(made):
    limiter, clock, client = made
    limiter.reserve(TENANT, "tokens", 5_000)
    clock.now += 3_600 + 50  # the hour is over; the day is not
    r = limiter.reserve(TENANT, "tokens", 5_000)
    assert r.ends["hour"] == clock.now + 3_600
    assert item(client)["hour_used"] == 5_000 and item(client)["day_used"] == 10_000
    clock.now += 3_600
    with pytest.raises(OverLimit) as refused:  # a new hour, but the day has only 2,000 left
        limiter.reserve(TENANT, "tokens", 3_000)
    assert refused.value.window == "day" and refused.value.retry_after == 86_400 - 2 * 3_600 - 50
    assert item(client)["hour_used"] == 5_000 and item(client)["day_used"] == 10_000 and item(client)["hour_ends"] == r.ends["hour"]  # the hour was not charged


def test_when_both_windows_are_full_the_longer_wait_is_told(made):
    limiter, clock, _ = made
    limiter.reserve(TENANT, "tokens", 5_000)
    limiter.reserve(TENANT, "tokens", 0)
    clock.now += 3_700
    limiter.reserve(TENANT, "tokens", 5_000)
    clock.now += 3_700
    limiter.reserve(TENANT, "tokens", 2_000)  # the day holds 12,000 now, the new hour 2,000
    with pytest.raises(OverLimit) as refused:
        limiter.reserve(TENANT, "tokens", 4_000)  # the hour would pass 5,000 (wait ~3,500) and so would the day
    assert refused.value.window == "day"


def test_settle_replaces_the_estimate_by_the_real_count_and_release_gives_it_back(made):
    limiter, _, client = made
    r = limiter.reserve(TENANT, "tokens", 3_000)
    limiter.settle(r, 3_400)
    assert item(client)["hour_used"] == 3_400 and item(client)["day_used"] == 3_400
    limiter.settle(r, 100)  # a reservation is settled once: a second settle or a release after it does nothing
    limiter.release(r)
    assert item(client)["hour_used"] == 3_400
    limiter.settle(limiter.reserve(TENANT, "tokens", 400), 0)
    limiter.settle(limiter.reserve(TENANT, "tokens", 400), 0)
    limiter.settle(limiter.reserve(TENANT, "tokens", 400), 0)
    assert item(client)["hour_used"] == 3_400
    r2 = limiter.reserve(TENANT, "tokens", 1_000)
    limiter.release(r2)
    assert item(client)["hour_used"] == 3_400 and item(client)["day_used"] == 3_400


def test_a_settle_after_the_window_ended_does_not_touch_the_new_window(made):
    limiter, clock, client = made
    r = limiter.reserve(TENANT, "tokens", 2_000)
    clock.now += 3_700
    limiter.reserve(TENANT, "tokens", 1_000)  # a new hour has begun with 1,000
    limiter.settle(r, 4_000)  # the old hour is gone: only the day (still the same window) takes the extra
    assert item(client)["hour_used"] == 1_000 and item(client)["day_used"] == 3_000 + 2_000


def test_accounts_and_meters_do_not_share_budgets(made):
    limiter, _, _ = made
    limiter.reserve(TENANT, "tokens", 5_000)
    limiter.reserve(OTHER, "tokens", 5_000)
    for _ in range(3):
        limiter.reserve(TENANT, "uploads", 1)
    with pytest.raises(OverLimit) as refused:
        limiter.reserve(TENANT, "uploads", 1)
    assert refused.value.meter == "uploads" and refused.value.window == "hour"


def test_a_meter_without_a_day_limit_keeps_no_day_window(made):
    limiter, _, client = made
    limiter.reserve(TENANT, "uploads", 2)
    assert set(item(client, meter="uploads")) == {"v", "hour_used", "hour_ends", "expires"}


def test_an_amount_that_can_never_fit_waits_a_whole_window(made):
    limiter, _, _ = made
    with pytest.raises(OverLimit) as refused:
        limiter.reserve(TENANT, "tokens", 5_001)
    assert refused.value.window == "hour" and refused.value.retry_after == 3_600


def test_a_write_that_loses_to_another_request_reads_again_and_never_loses_a_charge(made):
    limiter, _, client = made
    real, tricks = client.get_item, []

    def get_item(**kwargs):
        got = real(**kwargs)
        if not tricks:  # between this read and the write, another request charges 1,000
            tricks.append(1)
            Limiter(client, "bookmark-limits", LIMITS, limiter.clock).reserve(TENANT, "tokens", 1_000)
        return got

    client.get_item = get_item
    limiter.reserve(TENANT, "tokens", 2_000)
    client.get_item = real
    assert item(client)["hour_used"] == 3_000 and item(client)["day_used"] == 3_000


def test_a_request_that_loses_many_times_waits_a_little_each_time_and_is_still_charged(made):
    limiter, clock, client = made
    waits = []
    limiter.sleep = waits.append
    real, losses = client.get_item, []

    def get_item(**kwargs):
        got = real(**kwargs)
        if len(losses) < 12:  # twelve other requests each get in between this read and the write
            losses.append(1)
            client.get_item = real  # the other request reads without this trick
            Limiter(client, "bookmark-limits", LIMITS, clock).reserve(TENANT, "tokens", 10)
            client.get_item = get_item
        return got

    client.get_item = get_item
    limiter.reserve(TENANT, "tokens", 100)
    client.get_item = real
    assert item(client)["hour_used"] == 12 * 10 + 100
    assert len(waits) == 12 and all(0 <= wait <= 0.04 for wait in waits)


def test_storage_failures_let_the_request_through_and_are_noted(made, capsys):
    limiter, _, client = made
    client.get_item = lambda **kwargs: (_ for _ in ()).throw(RuntimeError("table gone"))
    trace = telemetry.start("test")
    r = limiter.reserve(TENANT, "tokens", 1_000)
    assert r.charged is False and r.ends == {}
    assert trace.fields["limits_error"] == "RuntimeError"
    limiter.settle(r, 9_999)  # nothing was charged, so nothing is settled
    assert "limits not checked (reserve)" in capsys.readouterr().err


def test_a_table_that_does_not_exist_is_a_storage_failure_too(made):
    limiter, _, client = made
    client.delete_table(TableName="bookmark-limits")
    assert limiter.reserve(TENANT, "tokens", 1_000).charged is False


def test_the_wait_is_told_in_words_that_round_up():
    assert [wait_text(s) for s in (5, 60, 61, 300, 5_400, 5_401, 10_000, 86_400)] == [
        "under a minute", "under a minute", "2 minutes", "5 minutes", "90 minutes", "about 2 hours", "about 3 hours", "about 24 hours"]
    assert OverLimit("tokens", "hour", 720, 0).message() == "You have reached your hourly limit. Try again in 12 minutes."
    assert OverLimit("tokens", "day", 11_000, 0).message() == "You have reached your daily limit. Try again in about 4 hours."


def test_the_deployment_files_match_what_the_code_uses():
    import json
    from pathlib import Path

    from indexer.limits import TTL_ATTRIBUTE

    deploy = Path(__file__).parent.parent / "deploy"
    table = json.loads((deploy / "dynamodb" / "limits-table.json").read_text())["Resources"]["LimitsTable"]["Properties"]
    assert table["TableName"] == "bookmark-limits" and table["TimeToLiveSpecification"] == {"AttributeName": TTL_ATTRIBUTE, "Enabled": True}
    for key in ("AttributeDefinitions", "KeySchema", "BillingMode"):
        assert table[key] == TABLE_SPEC[key]
    arn = "arn:aws:dynamodb:us-east-1:579432667635:table/bookmark-limits"
    rules = [next(r for r in json.loads((deploy / "iam" / "ingest-api-policy.json").read_text())["Statement"] if r["Sid"] == "KeepTheAccountBudgets"),
             *json.loads((deploy / "iam" / "query-service-limits-policy.json").read_text())["Statement"]]
    for rule in rules:  # only these two calls: the limiter reads the item and updates it, never scans, queries or deletes
        assert rule["Resource"] == [arn] and set(rule["Action"]) == {"dynamodb:GetItem", "dynamodb:UpdateItem"}
    for name in ("ingest-api", "query-service"):
        env = {e["name"]: e["value"] for e in json.loads((deploy / f"{name}.json").read_text())["containerDefinitions"][0]["environment"]}
        assert env["INDEXER_LIMITS_TABLE"] == "bookmark-limits"


def test_the_limiter_and_the_ingestion_api_load_without_httpx():
    """The ingestion API's image has no httpx (11.202): nothing the limiter imports may need it."""
    import subprocess
    import sys

    code = "import sys; sys.modules['httpx'] = None; import indexer.limits, indexer.ingest_service; print('ok')"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={**__import__("os").environ, "PYTHONPATH": "src"})
    assert done.stdout.strip() == "ok", done.stderr[-400:]


def test_usage_shows_what_is_used_and_when_each_window_renews_and_changes_nothing(made):
    limiter, clock, client = made
    now = clock.now
    assert limiter.usage(TENANT) == {"now": now, "meters": {"tokens": {"hour": {"used": 0, "limit": 5_000, "resets_at": None}, "day": {"used": 0, "limit": 12_000, "resets_at": None}},
                                                            "uploads": {"hour": {"used": 0, "limit": 3, "resets_at": None}}}}  # nothing charged: no window has started
    assert item(client) == {}  # reading started no window and wrote nothing
    limiter.settle(limiter.reserve(TENANT, "tokens", 1_000), 800)
    clock.now += 600
    seen = limiter.usage(TENANT)
    assert seen["now"] == now + 600
    assert seen["meters"]["tokens"] == {"hour": {"used": 800, "limit": 5_000, "resets_at": now + 3600}, "day": {"used": 800, "limit": 12_000, "resets_at": now + 86_400}}
    assert seen["meters"]["uploads"]["hour"]["used"] == 0 and "day" not in seen["meters"]["uploads"]  # a meter shows only the windows that have a limit
    before = item(client)
    limiter.usage(TENANT)
    assert item(client) == before  # read only
    clock.now = now + 3601  # the hour has ended, the day has not
    after = limiter.usage(TENANT)["meters"]["tokens"]
    assert after["hour"] == {"used": 0, "limit": 5_000, "resets_at": None} and after["day"]["used"] == 800
    assert limiter.usage(OTHER)["meters"]["tokens"]["day"]["used"] == 0  # another account's counters are its own


def test_usage_raises_when_the_table_cannot_be_read(made):
    limiter, _clock, _client = made
    limiter.table = "no-such-table"
    with pytest.raises(Exception):
        limiter.usage(TENANT)
