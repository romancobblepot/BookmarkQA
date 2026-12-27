"""The chat store (indexer.chat_store, 11.135) against moto, a local simulation of DynamoDB: no AWS call is made."""

import json

import pytest

boto3 = pytest.importorskip("boto3")
moto = pytest.importorskip("moto")

from indexer.chat_store import TABLE_SPEC, ChatStore, SessionNotFound, TooManySessions, TurnConflict  # noqa: E402

A, B = "t_0000000000000001", "t_0000000000000002"
DAY = 86_400


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def turn(n, **extra):
    return {"user_message": f"question {n}", "answer": f"answer {n}", "searched": True, "confidence": "high", "abstained": False, "cached": False,
            "chunk_ids": ["a" * 20, "b" * 20], "sources": [{"url": "https://x.example/p", "heading_path": "H > I", "rerank_score": 0.9}], **extra}


@pytest.fixture
def made(monkeypatch):
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with moto.mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(TableName="bookmark-chats", **TABLE_SPEC)
        clock, counter = Clock(), iter(range(1, 10_000))

        def build(**options):
            return ChatStore(client, "bookmark-chats", clock=clock, new_id=lambda: f"{next(counter):032x}", **options)

        yield build, client, clock


def raw(client, tenant, session, sk):
    got = client.get_item(TableName="bookmark-chats", Key={"PK": {"S": f"T#{tenant}#S#{session}"}, "SK": {"S": sk}})
    return got.get("Item")


def test_a_session_round_trip_keeps_every_field_and_reads_back_in_order(made):
    build, client, clock = made
    store = build()
    session = store.create_session(A, turn(1, standalone_question="what is x?"))
    clock.advance(5)
    assert store.append_turn(A, session, turn(2)) == 2
    clock.advance(5)
    assert store.append_turn(A, session, turn(3, searched=False, confidence="none", abstained=True)) == 3
    info = store.get_session(A, session)
    assert (info["title"], info["turn_count"], info["archived"], info["tenant_id"]) == ("question 1", 3, False, A)
    assert [t["turn"] for t in store.recent_turns(A, session, 2)] == [2, 3]  # the last two, oldest first
    opened = store.load_session(A, session)
    assert [t["user_message"] for t in opened["turns"]] == ["question 1", "question 2", "question 3"] and opened["cursor"] is None
    first = opened["turns"][0]
    assert first["standalone_question"] == "what is x?" and first["chunk_ids"] == ["a" * 20, "b" * 20]
    assert first["sources"] == [{"url": "https://x.example/p", "heading_path": "H > I", "rerank_score": 0.9}]
    assert "PK" not in first and "created_epoch" not in first and "expires_at" not in first  # the keys do not leak out


def test_sessions_list_newest_first_with_paging_and_archived_ones_apart(made):
    build, client, clock = made
    store = build()
    ids = []
    for n in range(5):
        ids.append(store.create_session(A, turn(n + 1)))
        clock.advance(10)
    first = store.list_sessions(A, limit=2)
    assert [s["session_id"] for s in first["sessions"]] == [ids[4], ids[3]] and first["cursor"]
    second = store.list_sessions(A, limit=2, cursor=first["cursor"])
    assert [s["session_id"] for s in second["sessions"]] == [ids[2], ids[1]]
    clock.advance(10)
    store.append_turn(A, ids[0], turn(9))  # activity moves a session to the top
    assert store.list_sessions(A)["sessions"][0]["session_id"] == ids[0]
    store.set_archived(A, ids[0], True)
    assert ids[0] not in [s["session_id"] for s in store.list_sessions(A)["sessions"]]
    assert [s["session_id"] for s in store.list_sessions(A, archived=True)["sessions"]] == [ids[0]]
    store.append_turn(A, ids[0], turn(10))  # an archived session stays archived when it grows
    assert [s["session_id"] for s in store.list_sessions(A, archived=True)["sessions"]] == [ids[0]] and store.count_active(A) == 4


def test_the_cap_counts_active_sessions_only(made):
    build, client, clock = made
    store = build(max_active=3)
    ids = [store.create_session(A, turn(n)) for n in range(1, 4)]
    with pytest.raises(TooManySessions):
        store.create_session(A, turn(4))
    assert store.create_session(B, turn(1))  # another tenant has its own cap
    store.set_archived(A, ids[0], True)
    new = store.create_session(A, turn(4))  # an archived session frees a place
    with pytest.raises(TooManySessions):
        store.set_archived(A, ids[0], False)  # bringing it back would be the fourth
    store.delete_session(A, new)
    store.set_archived(A, ids[0], False)
    assert store.count_active(A) == 3


def test_only_the_newest_turns_stay_after_thirty_days(made):
    build, client, clock = made
    store = build(keep_newest=3, turn_days=30)
    session = store.create_session(A, turn(1))
    written = {1: int(clock.now)}
    for n in range(2, 7):
        clock.advance(100)
        store.append_turn(A, session, turn(n))
        written[n] = int(clock.now)
    for n in (4, 5, 6):  # the newest three expire with the session, 180 days after the last turn (11.146)
        assert int(raw(client, A, session, f"TURN#{n:06d}")["expires_at"]["N"]) == written[6] + 180 * DAY
    for n in (1, 2, 3):  # each of the others expires thirty days after it was written
        assert int(raw(client, A, session, f"TURN#{n:06d}")["expires_at"]["N"]) == written[n] + 30 * DAY
    assert len(store.load_session(A, session)["turns"]) == 6  # still all there inside the thirty days
    clock.advance(30 * DAY)
    assert [t["turn"] for t in store.load_session(A, session)["turns"]] == [4, 5, 6]  # reads ignore what has expired
    assert [t["turn"] for t in store.recent_turns(A, session, 6)] == [4, 5, 6]
    assert raw(client, A, session, "META")  # the session itself is still there


def test_a_tenant_cannot_reach_another_tenants_session_by_any_route(made):
    build, client, clock = made
    store = build()
    session = store.create_session(A, turn(1))
    store.append_turn(A, session, turn(2))
    mine = store.list_sessions(A, limit=1)
    calls = [lambda: store.get_session(B, session), lambda: store.recent_turns(B, session, 5), lambda: store.load_session(B, session),
             lambda: store.append_turn(B, session, turn(3)), lambda: store.set_archived(B, session, True), lambda: store.rename(B, session, "mine now")]
    for call in calls:
        with pytest.raises(SessionNotFound):
            call()
    assert store.delete_session(B, session) == 0  # nothing of A's is deleted
    assert store.list_sessions(B)["sessions"] == [] and store.count_active(B) == 0
    with pytest.raises(ValueError):
        store.list_sessions(B, cursor=mine["cursor"] or "x")  # a cursor of another tenant is refused
    assert store.get_session(A, session)["turn_count"] == 2 and store.get_session(A, session)["title"] == "question 1"
    # a second guard: an item under A's key that says it belongs to B is not served to A
    client.put_item(TableName="bookmark-chats", Item={"PK": {"S": f"T#{A}#S#{'f' * 32}"}, "SK": {"S": "META"}, "tenant_id": {"S": B}, "turn_count": {"N": "1"}})
    with pytest.raises(SessionNotFound):
        store.get_session(A, "f" * 32)
    for bad in ("", "t_1", "T#x", None):
        with pytest.raises(ValueError):
            store.list_sessions(bad)


def test_two_requests_cannot_write_the_same_turn(made):
    build, client, clock = made
    store = build()
    session = store.create_session(A, turn(1))
    assert store.append_turn(A, session, turn(2), expected_turn=2) == 2
    with pytest.raises(TurnConflict):
        store.append_turn(A, session, turn(2), expected_turn=2)  # a stale idea of the next number
    real = store._meta
    stale = dict(real(A, session), turn_count=1)  # another request got in between the read and the write
    store._meta = lambda tenant, sid: stale
    with pytest.raises(TurnConflict):
        store.append_turn(A, session, turn(9))
    store._meta = real
    assert [t["user_message"] for t in store.recent_turns(A, session, 5)] == ["question 1", "question 2"]  # nothing half written


def test_deleting_a_session_or_a_tenant_removes_only_what_it_should(made):
    build, client, clock = made
    store = build()
    keep = store.create_session(A, turn(1))
    drop = store.create_session(A, turn(1))
    for n in range(2, 31):  # 30 turns: more than one batch of 25 deletes
        store.append_turn(A, drop, turn(n))
    other = store.create_session(B, turn(1))
    assert store.delete_session(A, drop) == 31 and store.delete_session(A, drop) == 0
    assert store.get_session(A, keep)["turn_count"] == 1
    store.create_session(A, turn(1))
    assert store.delete_tenant(A) == 4  # two sessions with one turn each, two items per session
    assert store.list_sessions(A)["sessions"] == [] and store.get_session(B, other)["turn_count"] == 1


def test_a_turn_is_refused_when_it_holds_anything_but_the_known_fields(made):
    build, client, clock = made
    store = build()
    for bad in (turn(1, chunk_text="the page said"), turn(1, chunk_ids=["not-an-id"]), turn(1, confidence="certain"), turn(1, user_message="  "),
                turn(1, user_message="x" * 4_001), turn(1, answer="x" * 30_001), turn(1, sources=[{"url": "u", "text": "page text"}]),
                turn(1, searched="yes"), {"user_message": "q"}):
        with pytest.raises(ValueError):
            store.create_session(A, bad)
    assert store.list_sessions(A)["sessions"] == []  # nothing was written


def test_the_table_definition_of_the_deployment_file_is_the_one_the_tests_use():
    import json
    from pathlib import Path

    path = Path(__file__).parent.parent / "deploy" / "dynamodb" / "chats-table.json"
    if not path.exists():
        pytest.skip("the deployment file is not written yet")
    properties = json.loads(path.read_text())["Resources"]["ChatsTable"]["Properties"]
    for key in ("AttributeDefinitions", "KeySchema", "BillingMode"):
        assert properties[key] == TABLE_SPEC[key]
    assert properties["GlobalSecondaryIndexes"] == TABLE_SPEC["GlobalSecondaryIndexes"]
    assert properties["TimeToLiveSpecification"] == {"AttributeName": "expires_at", "Enabled": True}


def test_a_source_may_carry_its_page_title_cut_to_200_characters_and_nothing_else_new(made):
    build, client, clock = made
    store = build()
    sources = [{"url": "https://x.example/p", "title": "T" * 300, "heading_path": "H", "rerank_score": 0.9},
               {"url": "https://x.example/q", "heading_path": "", "rerank_score": 0.5}]
    session = store.create_session(A, turn(1, sources=sources))
    kept = store.load_session(A, session)["turns"][0]["sources"]
    assert kept[0]["title"] == "T" * 200 and "title" not in kept[1]
    with pytest.raises(ValueError):
        store.append_turn(A, session, turn(2, sources=[{"url": "u", "chunk_text": "page text"}]))


def test_a_session_nobody_writes_to_expires_whole_after_180_days_and_every_turn_moves_the_date_on(made):
    build, client, clock = made
    store = build(keep_newest=3)
    session = store.create_session(A, turn(1))
    first = int(clock.now)
    assert int(raw(client, A, session, "META")["expires_at"]["N"]) == first + 180 * DAY
    clock.advance(100 * DAY)
    for n in (2, 3):
        store.append_turn(A, session, turn(n))
    last = int(clock.now)
    for sk in ("META", "TURN#000001", "TURN#000002", "TURN#000003"):  # the item, and the turns of the window, all moved on together
        assert int(raw(client, A, session, sk)["expires_at"]["N"]) == last + 180 * DAY, sk
    clock.advance(100 * DAY)
    store.append_turn(A, session, turn(4))  # turn 1 leaves the window: thirty days after it was written, not 180 after the last turn
    assert int(raw(client, A, session, "TURN#000001")["expires_at"]["N"]) == first + 30 * DAY
    assert int(raw(client, A, session, "TURN#000004")["expires_at"]["N"]) == int(clock.now) + 180 * DAY
    clock.advance(179 * DAY)
    assert store.get_session(A, session)["turn_count"] == 4 and len(store.recent_turns(A, session, 5)) == 3  # a day short of 180: all there
    clock.advance(2 * DAY)  # nobody wrote for 180 days: the session is gone for every read, before DynamoDB has deleted it
    with pytest.raises(SessionNotFound):
        store.get_session(A, session)
    with pytest.raises(SessionNotFound):
        store.recent_turns(A, session, 5)
    with pytest.raises(SessionNotFound):
        store.append_turn(A, session, turn(5))


def test_a_failing_renewal_of_the_window_does_not_fail_the_turn(made):
    from botocore.exceptions import ClientError

    build, client, clock = made
    store = build(keep_newest=3)
    session = store.create_session(A, turn(1))
    real = client.transact_write_items
    calls = []

    def flaky(**kwargs):
        calls.append(len(kwargs["TransactItems"]))
        if len(calls) == 2:  # the second call is the renewal
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "TransactWriteItems")
        return real(**kwargs)

    client.transact_write_items = flaky
    assert store.append_turn(A, session, turn(2)) == 2 and calls == [2, 1]


def test_a_message_id_is_stored_with_the_turn_and_found_for_24_hours_only(made):
    from indexer.chat_store import message_hash

    build, client, clock = made
    store = build()
    session = store.create_session(A, turn(1, user_message="hello there"), message_id="id-one-12345")
    found = store.find_message(A, "id-one-12345")
    assert found == {"session_id": session, "turn": 1, "text_hash": message_hash("hello there")}
    marker = client.get_item(TableName="bookmark-chats", Key={"PK": {"S": f"T#{A}#M#id-one-12345"}, "SK": {"S": "MSG"}})["Item"]
    assert "hello there" not in json.dumps(marker) and int(marker["expires_at"]["N"]) == int(clock.now) + 24 * 3600  # a hash, never the text
    assert store.get_turn(A, session, 1)["user_message"] == "hello there" and store.get_turn(A, session, 2) is None
    assert store.find_message(B, "id-one-12345") is None and store.find_message(A, "id-other-9999") is None  # another tenant, another id
    assert store.list_sessions(A)["sessions"][0]["session_id"] == session and len(store.list_sessions(A)["sessions"]) == 1  # a marker is not a session
    clock.advance(24 * 3600 - 1)
    assert store.find_message(A, "id-one-12345") is not None
    clock.advance(2)
    assert store.find_message(A, "id-one-12345") is None  # expired, before DynamoDB has deleted it
    other = store.create_session(A, turn(2), message_id="id-one-12345")  # and an expired marker does not block the id
    assert store.find_message(A, "id-one-12345")["session_id"] == other


def test_the_same_message_id_cannot_store_a_second_turn_or_a_second_session(made):
    from indexer.chat_store import DuplicateMessage

    build, client, clock = made
    store = build()
    session = store.create_session(A, turn(1), message_id="first-message-id")
    with pytest.raises(DuplicateMessage):
        store.create_session(A, turn(1), message_id="first-message-id")  # a resent first message: no second session
    assert len(store.list_sessions(A)["sessions"]) == 1
    assert store.append_turn(A, session, turn(2), message_id="second-message-id") == 2
    with pytest.raises(DuplicateMessage):
        store.append_turn(A, session, turn(2), message_id="second-message-id")  # a resend that lost the race: refused whole
    assert store.get_session(A, session)["turn_count"] == 2 and len(store.recent_turns(A, session, 9)) == 2
    assert store.append_turn(A, session, turn(3)) == 3  # a turn with no id is as before
    for bad in ("short", "has space in it", "x" * 65, "", "semi;colon-id"):
        with pytest.raises(ValueError):
            store.append_turn(A, session, turn(4), message_id=bad)
        with pytest.raises(ValueError):
            store.find_message(A, bad)
    assert store.get_session(A, session)["turn_count"] == 3


def test_a_stale_marker_is_removed_and_the_old_turn_gone_does_not_stop_the_write_with_a_marker(made):
    build, client, clock = made
    store = build(keep_newest=2)
    session = store.create_session(A, turn(1), message_id="marker-one-1234")
    store.delete_session(A, session)
    assert store.find_message(A, "marker-one-1234") is not None  # deleting a session leaves its markers to expire
    store.forget_message(A, "marker-one-1234")
    assert store.find_message(A, "marker-one-1234") is None
    session = store.create_session(A, turn(1))
    store.append_turn(A, session, turn(2))
    client.delete_item(TableName="bookmark-chats", Key={"PK": {"S": f"T#{A}#S#{session}"}, "SK": {"S": "TURN#000001"}})  # the turn that leaves the window is gone
    assert store.append_turn(A, session, turn(3), message_id="marker-three-123") == 3
    assert store.find_message(A, "marker-three-123")["turn"] == 3


def test_a_lease_is_taken_by_one_owner_until_it_is_released_or_runs_out(made):
    build, client, clock = made
    store = build(lease_seconds=120)
    session = store.create_session(A, turn(1))
    assert store.acquire_lease(A, session, "owner-one") is True
    assert store.acquire_lease(A, session, "owner-two") is False  # held
    assert int(raw(client, A, session, "LOCK")["expires_at"]["N"]) == int(clock.now) + 120
    store.release_lease(A, session, "owner-two")  # not the owner: left alone
    assert raw(client, A, session, "LOCK") is not None and store.acquire_lease(A, session, "owner-two") is False
    store.release_lease(A, session, "owner-one")
    assert raw(client, A, session, "LOCK") is None and store.acquire_lease(A, session, "owner-two") is True
    clock.advance(119)
    assert store.acquire_lease(A, session, "owner-three") is False
    clock.advance(2)  # the task died: the lease ran out by itself
    assert store.acquire_lease(A, session, "owner-three") is True
    store.release_lease(A, session, "owner-two")  # the old owner finishing late does not free the new owner's lease
    assert raw(client, A, session, "LOCK")["owner"]["S"] == "owner-three"
    store.release_lease(A, session, "owner-three")
    store.release_lease(A, session, "owner-three")  # twice is fine


def test_a_lease_is_not_a_turn_not_a_session_and_goes_with_the_session(made):
    build, client, clock = made
    store = build()
    session = store.create_session(A, turn(1))
    store.acquire_lease(A, session, "owner-one")
    assert [t["turn"] for t in store.load_session(A, session)["turns"]] == [1] and [t["turn"] for t in store.recent_turns(A, session, 9)] == [1]
    assert len(store.list_sessions(A)["sessions"]) == 1 and store.append_turn(A, session, turn(2)) == 2  # holding it does not stop the owner's own write
    assert store.delete_session(A, session) == 4  # the session item, two turns and the lease
    assert raw(client, A, session, "LOCK") is None


def test_retitle_changes_the_title_only_while_it_is_the_expected_one(made):
    store = made[0]()
    session = store.create_session(A, turn(1))
    assert store.retitle(A, session, "A better title", "question 1") is True
    assert store.get_session(A, session)["title"] == "A better title"
    assert store.retitle(A, session, "Another", "question 1") is False  # the title is no longer the first-message one
    store.rename(A, session, "Mine")
    assert store.retitle(A, session, "Another", "A better title") is False and store.get_session(A, session)["title"] == "Mine"
    assert store.retitle(A, session, "   ", "Mine") is False
    assert store.retitle(B, session, "Other tenant", "Mine") is False  # another tenant's id: nothing exists there


def test_pinned_chats_list_first_count_as_active_keep_their_pin_through_new_turns_and_archiving_unpins(made):
    store = made[0](max_active=3)
    a, b, c = (store.create_session(A, turn(n)) for n in (1, 2, 3))
    store.set_pinned(A, a, True)
    listed = store.list_sessions(A)["sessions"]
    assert [(s["session_id"], s["pinned"]) for s in listed] == [(a, True), (c, False), (b, False)]  # pinned first, then newest first
    assert store.count_active(A) == 3
    with pytest.raises(TooManySessions):
        store.create_session(A, turn(4))  # a pinned chat is an active chat
    store.append_turn(A, a, turn(9))
    assert store.list_sessions(A)["sessions"][0]["session_id"] == a and store.get_session(A, a)["pinned"] is True  # a new turn does not unpin
    store.set_pinned(A, a, False)
    assert [s["pinned"] for s in store.list_sessions(A)["sessions"]] == [False, False, False]
    store.set_pinned(A, a, True)
    store.set_archived(A, a, True)  # archiving unpins
    assert store.get_session(A, a)["pinned"] is False
    assert [s["session_id"] for s in store.list_sessions(A, archived=True)["sessions"]] == [a]
    with pytest.raises(ValueError, match="archived"):
        store.set_pinned(A, a, True)
    assert store.count_active(A) == 2
    with pytest.raises(SessionNotFound):
        store.set_pinned(B, b, True)  # another tenant's chat


def test_the_pinned_chats_come_on_the_first_page_only_and_the_cursor_pages_go_through_the_rest(made):
    store = made[0](max_active=10)
    ids = [store.create_session(A, turn(n)) for n in range(1, 6)]
    store.set_pinned(A, ids[0], True)
    store.set_pinned(A, ids[1], True)
    first = store.list_sessions(A, limit=2)
    assert [s["session_id"] for s in first["sessions"]] == [ids[1], ids[0], ids[4], ids[3]] and first["cursor"]  # 2 pinned + 2 of the rest
    second = store.list_sessions(A, limit=2, cursor=first["cursor"])
    assert [(s["session_id"], s["pinned"]) for s in second["sessions"]] == [(ids[2], False)] and second["cursor"] is None


def test_a_chat_that_was_pinned_while_its_answer_was_written_keeps_the_pin_and_the_turn_is_stored(made):
    store = made[0]()
    session = store.create_session(A, turn(1))
    real, calls = store._meta, []

    def stale_first(tenant, session_id):  # the first read is taken, then the person pins the chat before the turn is written
        meta = real(tenant, session_id)
        if not calls:
            calls.append(1)
            store.set_pinned(tenant, session_id, True)
        return meta

    store._meta = stale_first
    try:
        assert store.append_turn(A, session, turn(2)) == 2
    finally:
        store._meta = real
    assert store.get_session(A, session)["pinned"] is True and store.get_session(A, session)["turn_count"] == 2
    assert [(s["session_id"], s["pinned"]) for s in store.list_sessions(A)["sessions"]] == [(session, True)]  # listed as pinned: the list key was rewritten


def test_a_chat_archived_while_its_answer_was_written_stays_archived(made):
    store = made[0]()
    session = store.create_session(A, turn(1))
    real, calls = store._meta, []

    def stale_first(tenant, session_id):
        meta = real(tenant, session_id)
        if not calls:
            calls.append(1)
            store.set_archived(tenant, session_id, True)
        return meta

    store._meta = stale_first
    try:
        store.append_turn(A, session, turn(2))
    finally:
        store._meta = real
    assert store.list_sessions(A)["sessions"] == [] and [s["session_id"] for s in store.list_sessions(A, archived=True)["sessions"]] == [session]
