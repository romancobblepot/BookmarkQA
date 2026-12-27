"""The token budget on POST /chat and POST /query (crawler_architecture.md 11.211): a 429 before any work, the estimate replaced by the real count, and what is
never charged (a resend, a cache hit)."""
import json
import threading
import urllib.error
import urllib.request

import pytest

from indexer import service, telemetry, tenants
from indexer.limits import TABLE_SPEC, Limiter, settle_turn
from test_chat_service import world  # noqa: F401  (the fixture: moto chat table, fake models, fake Redis)

LIMITS = {"tokens": {"hour": 10_000, "day": 60_000}}


def item(world, tenant) -> dict:
    got = world.client.get_item(TableName="bookmark-limits", Key={"tenant_id": {"S": tenant}, "meter": {"S": "tokens"}}).get("Item", {})
    return {k: int(v["N"]) for k, v in got.items() if "N" in v}


@pytest.fixture
def limited(world, tmp_path):  # noqa: F811
    world.client.create_table(TableName="bookmark-limits", **TABLE_SPEC)
    world.limiter = Limiter(world.client, "bookmark-limits", LIMITS, lambda: 1_800_000_000)
    path = tmp_path / "tenants.json"
    alice_id, alice = tenants.create("alice", path)
    bob_id, bob = tenants.create("bob", path)
    world.ids, world.tokens = {"alice": alice_id, "bob": bob_id}, {"alice": alice, "bob": bob}

    def paid(query, tenant):  # the answer function of /query: it pays 2,000 + 100 tokens like the generator does
        telemetry.note(prompt_tokens=2_000, completion_tokens=100)
        return {"answer": "x", "sources": []}

    world.query_calls = []
    world.on = service.make_server(lambda q, t: (world.query_calls.append(q), paid(q, t))[1], port=0, tenants_file=path, cache=world.pipeline.cache, chat=world.engine,
                                   limiter=world.limiter)
    threading.Thread(target=world.on.serve_forever, daemon=True).start()
    real = world.pipeline.generator.stream_chat

    def stream_chat(*args, **kwargs):  # the real generator notes its tokens on the request: do the same, when the stream ends
        for piece in real(*args, **kwargs):
            yield piece
        telemetry.note(prompt_tokens=2_000, completion_tokens=100)

    world.pipeline.generator.stream_chat = stream_chat
    real_generate = world.pipeline.generator.stream_generate

    def stream_generate(*args, **kwargs):
        for piece in real_generate(*args, **kwargs):
            yield piece
        telemetry.note(prompt_tokens=2_000, completion_tokens=100)

    world.pipeline.generator.stream_generate = stream_generate

    def call(path_, body, token="alice", raw=False):
        request = urllib.request.Request(f"http://127.0.0.1:{world.on.server_address[1]}{path_}", data=json.dumps(body).encode(),
                                         headers={"Authorization": f"Bearer {world.tokens[token]}"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                text = response.read().decode()
                return response.status, text if raw else json.loads(text), dict(response.headers)
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode() or "null"), dict(error.headers)

    world.call = call
    yield world
    world.on.shutdown()
    world.on.server_close()


def test_a_chat_message_reserves_then_pays_the_real_count_until_the_hour_is_used_up(limited):
    first = limited.call("/chat", {"message": "What is one?"}, raw=True)
    assert first[0] == 200
    assert item(limited, limited.ids["alice"])["hour_used"] == 2_100 + 1_000  # the real tokens + the flat extra of a search: not the 6,000 reserved
    session = json.loads(first[1].strip().split("\n\n")[-1].split("data: ", 1)[1])["session_id"]
    assert limited.call("/chat", {"message": "and two?", "session_id": session}, raw=True)[0] == 200  # 3,100 + 6,000 reserved fits in 10,000
    assert item(limited, limited.ids["alice"])["hour_used"] == 6_200
    status, body, headers = limited.call("/chat", {"message": "and three?", "session_id": session})
    assert status == 429 and body["error"].startswith("You have reached your hourly limit. Try again in ")
    assert body["retry_after"] == 3_600 and body["resets_at"] == 1_800_000_000 + 3_600 and headers["Retry-After"] == "3600"
    assert item(limited, limited.ids["alice"])["hour_used"] == 6_200  # the refused message charged nothing
    assert limited.call("/chat", {"message": "What is one?"}, token="bob", raw=True)[0] == 200  # another account has its own budget


def test_a_refused_chat_message_starts_no_work_and_stores_no_turn(limited):
    limited.limiter.reserve(limited.ids["alice"], "tokens", 5_000)
    limited.limiter.reserve(limited.ids["alice"], "tokens", 5_000)  # the hour is full
    searched_before = len(limited.pipeline.searched)
    status, body, _ = limited.call("/chat", {"message": "What is one?"})
    assert status == 429 and len(limited.pipeline.searched) == searched_before and limited.router.calls == []
    assert limited.call("/chat", {"message": "hi"}, token="alice")[0] == 429


def test_a_resend_of_a_stored_message_is_not_charged_again(limited):
    body = {"message": "What is one?", "message_id": "msg-resend-0001"}
    assert limited.call("/chat", body, raw=True)[0] == 200
    used = item(limited, limited.ids["alice"])["hour_used"]
    again = limited.call("/chat", {**body}, raw=True)
    assert again[0] == 200 and '"replayed": true' in again[1] and item(limited, limited.ids["alice"])["hour_used"] == used


def test_a_query_is_charged_and_a_cache_hit_is_not(limited):
    assert limited.call("/query", {"question": "What is one?"})[0] == 200
    assert limited.query_calls == ["What is one?"]
    assert item(limited, limited.ids["alice"])["hour_used"] == 2_100 + 1_000


def test_the_chat_and_query_share_one_budget(limited):
    limited.limiter.reserve(limited.ids["alice"], "tokens", 5_000)
    limited.limiter.reserve(limited.ids["alice"], "tokens", 4_000)
    status, body, headers = limited.call("/query", {"question": "What is one?"})
    assert status == 429 and "Retry-After" in headers and limited.query_calls == []
    assert limited.call("/chat", {"message": "What is one?"})[0] == 429


def test_a_failing_limits_table_lets_the_chat_through(limited):
    limited.client.delete_table(TableName="bookmark-limits")
    assert limited.call("/chat", {"message": "What is one?"}, raw=True)[0] == 200
    assert limited.call("/query", {"question": "What is one?"})[0] == 200


def test_the_limits_do_not_stop_a_service_without_a_limiter(world, tmp_path):  # noqa: F811
    path = tmp_path / "tenants.json"
    _, token = tenants.create("carol", path)
    plain = service.make_server(lambda q, t: {"answer": "x", "sources": []}, port=0, tenants_file=path)
    threading.Thread(target=plain.serve_forever, daemon=True).start()
    request = urllib.request.Request(f"http://127.0.0.1:{plain.server_address[1]}/query", data=b'{"question": "q"}', headers={"Authorization": f"Bearer {token}"}, method="POST")
    with urllib.request.urlopen(request, timeout=20) as response:
        assert response.status == 200
    plain.shutdown()
    plain.server_close()


@pytest.fixture
def one(limited):
    limited.reservation = limited.limiter.reserve(limited.ids["alice"], "tokens", 6_000)
    return limited


@pytest.mark.parametrize("fields,paid", [
    ({"searched": True, "prompt_tokens": 3_000, "completion_tokens": 100, "router_prompt_tokens": 700, "router_completion_tokens": 30}, 3_000 + 100 + 730 + 1_000),
    ({"searched": False, "prompt_tokens": 800, "completion_tokens": 50, "router_prompt_tokens": 700, "router_completion_tokens": 30}, 800 + 50 + 730),  # no search: no extra
    ({"searched": True, "cache": "hit", "router_prompt_tokens": 700, "router_completion_tokens": 30}, 730),  # only the router was paid for
    ({"searched": True, "cache": "hit"}, 0),
    ({"searched": True, "client_gone": True, "router_prompt_tokens": 700}, 6_000),  # dropped before the generator reported: the estimate stays
    ({"searched": True, "error": "RuntimeError", "router_prompt_tokens": 700, "router_completion_tokens": 30}, 730),  # failed before an answer: what was spent
    ({"searched": True, "error": "RuntimeError"}, 0),
])
def test_what_a_request_really_used_replaces_the_estimate(one, fields, paid):
    settle_turn(one.limiter, one.reservation, fields)
    assert item(one, one.ids["alice"])["hour_used"] == paid


def test_a_query_counts_as_a_search_whatever_the_fields_say(one):
    settle_turn(one.limiter, one.reservation, {"prompt_tokens": 2_000, "completion_tokens": 100}, searched=True)
    assert item(one, one.ids["alice"])["hour_used"] == 3_100


def lines(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{"event": "request"')]


def test_a_refused_request_counts_as_limited_and_a_failing_table_as_a_limits_error(limited, capsys):
    limited.limiter.reserve(limited.ids["alice"], "tokens", 5_000)
    limited.limiter.reserve(limited.ids["alice"], "tokens", 5_000)
    capsys.readouterr()
    assert limited.call("/chat", {"message": "What is one?"})[0] == 429
    (refused,) = lines(capsys)
    assert refused["Limited"] == 1 and refused["Rejected"] == 1 and "LimitsError" not in refused and refused["limited"] == "tokens_hour"
    assert {"Name": "Limited", "Unit": "Count"} in refused["_aws"]["CloudWatchMetrics"][0]["Metrics"]
    limited.client.delete_table(TableName="bookmark-limits")
    assert limited.call("/query", {"question": "another question"})[0] == 200
    (let_through,) = lines(capsys)
    assert let_through["LimitsError"] == 1 and "Limited" not in let_through
    limited.client.create_table(TableName="bookmark-limits", **TABLE_SPEC)
    assert limited.call("/chat", {"message": "What is one?"}, token="bob", raw=True)[0] == 200
    (normal,) = lines(capsys)
    assert "Limited" not in normal and "LimitsError" not in normal  # a request that was neither carries neither metric


def get(world, path_, token="alice"):
    headers = {"Authorization": f"Bearer {world.tokens[token]}"} if token else {}
    try:
        with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{world.on.server_address[1]}{path_}", headers=headers), timeout=20) as response:
            return response.status, json.loads(response.read()), dict(response.headers)
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}"), dict(error.headers)


def test_get_usage_shows_the_accounts_counters_without_charging_and_only_to_its_owner(limited):
    world = limited
    status, before, _ = get(world, "/usage")
    assert status == 200 and before["now"] == 1_800_000_000 and before["meters"] == {"tokens": {"hour": {"used": 0, "limit": 10_000, "resets_at": None},
                                                                                                 "day": {"used": 0, "limit": 60_000, "resets_at": None}}}
    world.limiter.settle(world.limiter.reserve(world.ids["alice"], "tokens", 2_100), 2_100)
    mine = get(world, "/usage")[1]["meters"]["tokens"]
    assert mine["hour"] == {"used": 2_100, "limit": 10_000, "resets_at": 1_800_000_000 + 3600} and mine["day"]["used"] == 2_100
    assert get(world, "/usage", token="bob")[1]["meters"]["tokens"]["hour"]["used"] == 0  # another account sees its own
    for _ in range(3):
        get(world, "/usage")
    assert get(world, "/usage")[1]["meters"]["tokens"]["hour"]["used"] == 2_100  # asking never charges
    assert get(world, "/usage", token=None)[0] == 401
    world.limiter.table = "no-such-table"
    assert get(world, "/usage")[0] == 503 and get(world, "/usage")[1] == {"error": "usage unavailable"}


def test_get_usage_is_a_404_when_nothing_is_limited(world, tmp_path):  # noqa: F811
    path = tmp_path / "tenants.json"
    _, token = tenants.create("alice", path)
    server = service.make_server(lambda q, t: {}, port=0, tenants_file=path)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/usage", headers={"Authorization": f"Bearer {token}"}), timeout=20)
        assert error.value.code == 404
    finally:
        server.shutdown()
