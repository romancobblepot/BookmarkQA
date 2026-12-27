"""The chat turn and its routes (indexer.chat_service, indexer.service, 11.146): the streamed events, what a turn stores, the rules for the cache and for
a forced search, and the HTTP layer. A real chat store on moto (no AWS call), fakes for the models and Pinecone."""
import json
import threading
import urllib.error
import urllib.request

import pytest

boto3 = pytest.importorskip("boto3")
moto = pytest.importorskip("moto")

from indexer import service, tenants  # noqa: E402
from indexer.cache import ResponseCache, page_id  # noqa: E402
from indexer.chat_service import ChatBusy, ChatEngine, MessageIdReused  # noqa: E402
from indexer.chat_store import TABLE_SPEC, ChatStore, SessionNotFound, TooManySessions  # noqa: E402
from indexer.generate import ABSTAIN, ApiGenerator  # noqa: E402
from indexer.rag import RagPipeline  # noqa: E402

A, B = "t_0000000000000001", "t_0000000000000002"
ONE, TWO = "https://x.example/one", "https://x.example/two"
ID1, ID2, ID3 = "a" * 20, "b" * 20, "c" * 20


def chunk(chunk_id, url, title, text="relevant text"):
    return {"id": chunk_id, "text": text, "url": url, "title": title, "category": "", "heading_path": "H", "chunk_index": 0}


class FakeRedis:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, ex=None):
        self.values[key] = value

    def incr(self, key):
        self.values[key] = str(int(self.values.get(key, 0)) + 1)
        return int(self.values[key])

    def mget(self, keys):
        return [self.values.get(key) for key in keys]


class FakeGenerator:
    def __init__(self):
        self.calls, self.fail_after, self.reply = [], None, None

    def _pieces(self, text):
        pieces = [text[: len(text) // 2], text[len(text) // 2:]]
        for number, piece in enumerate(pieces):
            if self.fail_after == number:
                raise RuntimeError("model down")
            yield piece

    def stream_generate(self, query, context, labels=None, confidence=None):
        self.calls.append(("generate", query, list(context), labels, confidence))
        return self._pieces(self.reply or f"Answer to {query}.")

    def stream_chat(self, question, history, context, labels=None, confidence=None, user_message=None):
        self.calls.append(("chat", question, list(context), list(history), user_message))
        return self._pieces(self.reply or (ABSTAIN if not context and not history else f"Chat answer to {question}."))


class FakeReranker:
    def __init__(self):
        self.seen = []

    def score(self, query, texts):
        self.seen.append(list(texts))
        return [0.0 if "irrelevant" in text else 0.9 for text in texts]


class FakeRouter:
    def __init__(self):
        self.decisions, self.calls, self.last = [], [], {}

    def decide(self, message, history, held, keep_turns=6, force_search=False):
        self.calls.append({"message": message, "history": history, "held": held, "force": force_search})
        if not history:
            return {"search": True, "question": message, "decided_by": "rule"}
        decision = self.decisions.pop(0) if self.decisions else {"search": True, "question": message}
        if force_search and not decision["search"]:
            decision = {"search": True, "question": message}
        return {"decided_by": "model", **decision}


class FakeIndex:
    def __init__(self):
        self.chunks, self.namespaces = {}, []

    def for_namespace(self, namespace):
        outer = self

        class Scoped:
            def fetch(self, ids, fields):
                outer.namespaces.append(namespace)
                return {i: {k: v for k, v in outer.chunks[i].items() if k != "id"} for i in ids if i in outer.chunks}

        return Scoped()


class FakePipeline:
    def __init__(self, redis):
        self.generator, self.reranker, self.index = FakeGenerator(), FakeReranker(), FakeIndex()
        self.cache = ResponseCache(lambda: redis, version="v")
        self.rag = RagPipeline(k=5, generator=self.generator, reranker=self.reranker, confidence=True, min_rerank_score=0.3)
        self.found = [chunk(ID1, ONE, "Page One"), chunk(ID2, TWO, "Page Two", "other text")]
        self.searched = []

    def candidates_for(self, tenant_id):
        def candidates(query):
            self.searched.append((tenant_id, query))
            return list(self.found)

        return candidates


@pytest.fixture
def world(monkeypatch):
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with moto.mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(TableName="bookmark-chats", **TABLE_SPEC)
        counter = iter(range(1, 10_000))
        store = ChatStore(client, "bookmark-chats", new_id=lambda: f"{next(counter):032x}")
        redis = FakeRedis()
        pipeline, router = FakePipeline(redis), FakeRouter()
        yield type("World", (), {"store": store, "redis": redis, "pipeline": pipeline, "router": router, "client": client,
                                 "engine": ChatEngine(store, pipeline, router)})


def run(engine, tenant, session, message):
    turn = engine.open(tenant, session, message)
    return list(engine.run(turn))


def names(events):
    return [name for name, _ in events]


def text_of(events):
    return "".join(data["text"] for name, data in events if name == "delta")


def test_a_first_message_streams_meta_deltas_and_done_and_is_stored_and_cached(world):
    events = run(world.engine, A, None, "What is one?")
    assert names(events) == ["meta", "delta", "delta", "done"] and events[0][1] == {"turn": 1, "searched": True}
    done = events[-1][1]
    assert text_of(events) == done["answer"] == "Answer to What is one?."
    assert done["turn"] == 1 and done["searched"] and done["cached"] is False and done["confidence"] == "high"
    assert [s["title"] for s in done["sources"]] == ["Page One", "Page Two"]
    assert world.pipeline.generator.calls[0][0] == "generate"  # the first message is answered as /query answers it, not with the chat prompt
    turn = world.store.load_session(A, done["session_id"])["turns"][0]
    assert turn["chunk_ids"] == [ID1, ID2] and turn["searched"] and turn["standalone_question"] == "What is one?" and turn["pipeline_version"]
    assert set(turn["page_versions"]) == {page_id(ONE), page_id(TWO)}
    key = world.pipeline.cache.key(A, "What is one?")
    assert world.pipeline.cache.get(key)["answer"] == done["answer"]  # a first message writes the shared cache


def test_the_same_first_message_again_is_one_piece_from_the_cache_and_calls_no_model(world):
    run(world.engine, A, None, "What is one?")
    world.pipeline.generator.calls.clear()
    events = run(world.engine, A, None, "What is one?")
    assert names(events) == ["meta", "delta", "done"] and events[-1][1]["cached"] is True
    assert world.pipeline.generator.calls == []
    other = run(world.engine, B, None, "What is one?")  # another tenant has its own cache entry
    assert other[-1][1]["cached"] is False


def test_a_search_follow_up_uses_the_chat_prompt_merges_held_chunks_and_does_not_write_the_cache(world):
    session = run(world.engine, A, None, "What is one?")[-1][1]["session_id"]
    world.pipeline.index.chunks[ID1] = chunk(ID1, ONE, "Page One", "held text one")
    world.pipeline.index.chunks[ID2] = chunk(ID2, TWO, "Page Two", "held text two")
    world.pipeline.found = [{**chunk(ID3, ONE, "Page One", "new text"), "chunk_index": 7}]  # another place on the page: a different chunk
    world.router.decisions.append({"search": True, "question": "What does page one say about more?"})
    events = run(world.engine, A, session, "and more?")
    done = events[-1][1]
    assert done["turn"] == 2 and done["searched"] and done["session_id"] == session
    kind, question, context, history, user_message = world.pipeline.generator.calls[-1]
    assert kind == "chat" and question == "What does page one say about more?" and user_message == "and more?"
    assert history == [{"user": "What is one?", "assistant": "Answer to What is one?."}]
    assert {"new text", "held text one", "held text two"} <= set(context)  # the held chunks joined the search results before the rerank
    assert {"new text", "held text one", "held text two"} <= set(world.pipeline.reranker.seen[-1])
    assert world.pipeline.cache.get(world.pipeline.cache.key(A, "What does page one say about more?")) is None  # option A: a follow-up never writes the cache
    assert world.router.calls[-1]["held"] == ["Page One", "Page Two"]


def test_a_turn_that_does_not_search_answers_from_held_chunks_returns_no_sources_and_keeps_what_was_held(world):
    session = run(world.engine, A, None, "What is one?")[-1][1]["session_id"]
    world.pipeline.index.chunks[ID1] = chunk(ID1, ONE, "Page One", "held text one")
    world.pipeline.index.chunks[ID2] = chunk(ID2, TWO, "Page Two", "held text two")
    world.router.decisions.append({"search": False})
    events = run(world.engine, A, session, "shorten that")
    assert events[0][1] == {"turn": 2, "searched": False}
    done = events[-1][1]
    assert done["searched"] is False and done["sources"] == [] and "confidence" not in done
    assert world.pipeline.generator.calls[-1][:3] == ("chat", "shorten that", ["held text one", "held text two"])
    assert len(world.pipeline.searched) == 1  # only the first message searched
    turn = world.store.load_session(A, session)["turns"][1]
    assert turn["searched"] is False and turn["chunk_ids"] == [] and turn["sources"] == [] and turn["page_versions"] == {}
    world.router.decisions.append({"search": False})
    run(world.engine, A, session, "thanks")
    assert world.pipeline.generator.calls[-1][2] == ["held text one", "held text two"]  # the turn without chunks did not wipe what the chat holds


def test_a_turn_that_answers_from_held_chunks_still_links_the_page_numbers_it_wrote(world):
    session = run(world.engine, A, None, "What is one?")[-1][1]["session_id"]
    world.pipeline.index.chunks[ID1] = chunk(ID1, ONE, "Page One", "held text one")
    world.pipeline.index.chunks[ID2] = chunk(ID2, TWO, "Page Two", "held text two")
    world.router.decisions.append({"search": False})
    world.pipeline.generator.reply = "The second page says so [2][9]."
    done = run(world.engine, A, session, "which page says it?")[-1][1]
    assert done["answer"] == "The second page says so [2](https://x.example/two)." and done["sources"] == []  # numbers of the held chunks; [9] is no page


def test_a_changed_page_or_a_missing_held_chunk_forces_a_search(world):
    session = run(world.engine, A, None, "What is one?")[-1][1]["session_id"]
    world.pipeline.index.chunks.update({ID1: chunk(ID1, ONE, "Page One"), ID2: chunk(ID2, TWO, "Page Two")})
    world.router.decisions += [{"search": False}, {"search": False}, {"search": False}]
    run(world.engine, A, session, "thanks")
    assert world.router.calls[-1]["force"] is False
    world.pipeline.cache.page_changed(A, TWO)  # a page the chat cited was changed
    events = run(world.engine, A, session, "shorten that")
    assert world.router.calls[-1]["force"] is True and events[0][1]["searched"] is True
    del world.pipeline.index.chunks[ID1]  # a held chunk is gone (the page was indexed again)
    run(world.engine, A, session, "again")
    assert world.router.calls[-1]["force"] is True


def test_a_failing_read_of_the_held_chunks_or_of_redis_does_not_stop_the_turn(world, monkeypatch):
    session = run(world.engine, A, None, "What is one?")[-1][1]["session_id"]
    world.router.decisions.append({"search": False})

    def broken(*args, **kwargs):
        raise ConnectionError("pinecone down")

    monkeypatch.setattr("indexer.chat_context.fetch_held", broken)
    events = run(world.engine, A, session, "thanks")
    assert world.router.calls[-1]["force"] is True and names(events)[-1] == "done"  # unreadable held chunks: search instead


def test_nothing_good_enough_is_an_abstention_that_holds_and_caches_nothing(world):
    world.pipeline.found = [chunk(ID3, ONE, "Page One", "irrelevant words")]
    events = run(world.engine, A, None, "Something not here?")
    done = events[-1][1]
    assert done["answer"] == ABSTAIN and done["sources"] == [] and done["confidence"] == "none" and names(events).count("delta") == 1
    assert world.pipeline.generator.calls == []  # no call
    turn = world.store.load_session(A, done["session_id"])["turns"][0]
    assert turn["abstained"] and turn["chunk_ids"] == [] and turn["page_versions"] == {}
    assert world.pipeline.cache.get(world.pipeline.cache.key(A, "Something not here?")) is None


def test_busy_unknown_foreign_and_too_many_sessions_are_refused_before_the_stream(world):
    session = run(world.engine, A, None, "What is one?")[-1][1]["session_id"]
    first = world.engine.open(A, session, "second")
    with pytest.raises(ChatBusy):
        world.engine.open(A, session, "third")
    list(world.engine.run(first))  # finishing releases the session
    world.engine.open(A, session, "fourth").release()
    with pytest.raises(SessionNotFound):
        world.engine.open(B, session, "mine now")  # another tenant's session looks like none
    with pytest.raises(SessionNotFound):
        world.engine.open(A, "f" * 32, "x")
    world.engine.open(A, session, "again").release()  # and a refusal did not leave the session locked
    for n in range(9):
        run(world.engine, A, None, f"question number {n}")
    with pytest.raises(TooManySessions):
        world.engine.open(A, None, "one too many")


def test_a_client_that_goes_away_stores_nothing_and_frees_the_session(world):
    session = run(world.engine, A, None, "What is one?")[-1][1]["session_id"]
    turn = world.engine.open(A, session, "and more?")
    events = world.engine.run(turn)
    assert next(events)[0] == "meta" and next(events)[0] == "delta"
    events.close()  # the connection dropped
    assert world.store.get_session(A, session)["turn_count"] == 1
    world.engine.open(A, session, "again").release()


def test_failures_after_the_stream_started_are_error_events_and_store_nothing(world):
    world.pipeline.generator.fail_after = 1
    events = run(world.engine, A, None, "What is one?")
    assert names(events) == ["meta", "delta", "error"] and events[-1][1] == {"error": "internal error"}
    assert world.store.list_sessions(A)["sessions"] == []
    world.pipeline.generator.fail_after = None
    session = run(world.engine, A, None, "What is one?")[-1][1]["session_id"]
    opened = world.engine.open(A, session, "next")  # read while the table is there ...
    world.client.delete_table(TableName="bookmark-chats")  # ... gone before the answer is stored
    events = list(world.engine.run(opened))
    assert events[-1] == ("error", {"error": "could not save the turn"}) and "done" not in names(events) and "delta" in names(events)


def lapse_lease(world, tenant, session):
    """The lease of a turn that ran past CHAT_LEASE_SECONDS (here: removed), so that a second task can start."""
    world.client.delete_item(TableName="bookmark-chats", Key={"PK": {"S": f"T#{tenant}#S#{session}"}, "SK": {"S": "LOCK"}})


def test_two_messages_opened_together_in_different_processes_one_is_a_conflict_event(world):
    session = run(world.engine, A, None, "What is one?")[-1][1]["session_id"]
    other = ChatEngine(world.store, world.pipeline, world.router)  # another task of the service
    one = world.engine.open(A, session, "first")
    with pytest.raises(ChatBusy):
        other.open(A, session, "second")  # the lease: refused before any work (11.152)
    lapse_lease(world, A, session)  # only a turn that outlived its lease can race: the conditional write still refuses the second
    two = other.open(A, session, "second")
    assert names(list(world.engine.run(one)))[-1] == "done"
    events = list(other.run(two))
    assert events[-1] == ("error", {"error": "conflict"})
    assert world.store.get_session(A, session)["turn_count"] == 2


# ---- a resent message (11.149) ----

def run_id(engine, tenant, session, message, message_id):
    turn = engine.open(tenant, session, message, message_id)
    return list(engine.run(turn))


def test_a_resent_first_message_replays_the_stored_answer_without_a_model_call_or_a_second_session(world):
    first = run_id(world.engine, A, None, "What is one?", "msg-first-0001")
    world.pipeline.generator.calls.clear()
    world.pipeline.searched.clear()
    again = run_id(world.engine, A, None, "What is one?", "msg-first-0001")
    assert names(again) == ["meta", "delta", "done"] and again[1][1]["text"] == first[-1][1]["answer"]
    assert again[-1][1] == {**first[-1][1], "replayed": True} and "replayed" not in first[-1][1]
    assert world.pipeline.generator.calls == [] and world.pipeline.searched == []  # nothing was searched or generated
    assert len(world.store.list_sessions(A)["sessions"]) == 1 and world.store.get_session(A, first[-1][1]["session_id"])["turn_count"] == 1


def test_a_resent_follow_up_replays_even_while_the_session_is_busy_and_stores_no_second_turn(world):
    session = run(world.engine, A, None, "What is one?")[-1][1]["session_id"]
    world.router.decisions.append({"search": False})
    first = run_id(world.engine, A, session, "shorten that", "msg-second-002")
    busy = world.engine.open(A, session, "another message")  # the session is being answered
    again = run_id(world.engine, A, session, "shorten that", "msg-second-002")
    assert again[-1][1] == {**first[-1][1], "replayed": True} and again[-1][1]["turn"] == 2
    busy.release()
    assert world.store.get_session(A, session)["turn_count"] == 2
    assert world.engine._busy == set() and world.engine._sending == set()  # the replay held nothing


def test_the_same_id_for_other_text_or_another_session_is_refused_and_another_tenant_does_not_see_it(world):
    run_id(world.engine, A, None, "What is one?", "msg-reused-003")
    with pytest.raises(MessageIdReused):
        world.engine.open(A, None, "What is two?", "msg-reused-003")
    other = run(world.engine, A, None, "something else")[-1][1]["session_id"]
    with pytest.raises(MessageIdReused):
        world.engine.open(A, other, "What is one?", "msg-reused-003")  # the id belongs to another session
    assert world.engine._sending == set()  # refusals left nothing locked
    fresh = run_id(world.engine, B, None, "What is one?", "msg-reused-003")  # the same id in another tenant is a new message
    assert "replayed" not in fresh[-1][1]


def test_a_try_that_stored_nothing_is_run_again_by_a_resend(world):
    world.pipeline.generator.fail_after = 1
    failed = run_id(world.engine, A, None, "What is one?", "msg-retry-0004")
    assert failed[-1][0] == "error" and world.store.find_message(A, "msg-retry-0004") is None
    world.pipeline.generator.fail_after = None
    again = run_id(world.engine, A, None, "What is one?", "msg-retry-0004")
    assert again[-1][0] == "done" and "replayed" not in again[-1][1] and len(world.store.list_sessions(A)["sessions"]) == 1
    gone = world.engine.open(A, None, "What is one?", "msg-gone-00005")
    events = world.engine.run(gone)
    next(events)
    events.close()  # the client went away: nothing stored, and the id is free again
    assert world.engine._sending == set() and world.store.find_message(A, "msg-gone-00005") is None


def test_the_same_message_still_running_here_is_a_busy_refusal_and_a_race_between_tasks_replays_the_winner(world):
    one = world.engine.open(A, None, "What is one?", "msg-race-00006")
    with pytest.raises(ChatBusy):
        world.engine.open(A, None, "What is one?", "msg-race-00006")  # the first try is still running in this process
    other = ChatEngine(world.store, world.pipeline, world.router)  # another task of the service
    two = other.open(A, None, "What is one?", "msg-race-00006")  # it saw no marker yet
    won = list(world.engine.run(one))
    lost = list(other.run(two))
    assert won[-1][0] == "done" and "replayed" not in won[-1][1]
    assert lost[-1][0] == "done" and lost[-1][1] == {**won[-1][1], "replayed": True}  # not an error: the first try's answer
    assert len(world.store.list_sessions(A)["sessions"]) == 1
    follow = world.engine.open(A, won[-1][1]["session_id"], "again", "msg-race-00007")
    with pytest.raises(ChatBusy):
        other.open(A, won[-1][1]["session_id"], "again", "msg-race-00007")  # a resend in another task while the first runs: the lease refuses it, it waits and gets the replay
    lapse_lease(world, A, won[-1][1]["session_id"])  # a turn that outlived its lease: the marker still turns the race into a replay
    other_follow = other.open(A, won[-1][1]["session_id"], "again", "msg-race-00007")
    first_done = list(world.engine.run(follow))[-1]
    second = list(other.run(other_follow))[-1]
    assert second[1] == {**first_done[1], "replayed": True} and world.store.get_session(A, won[-1][1]["session_id"])["turn_count"] == 2


def test_a_marker_whose_session_was_deleted_is_dropped_and_the_message_is_handled_as_new(world):
    first = run_id(world.engine, A, None, "What is one?", "msg-stale-00008")
    world.store.delete_session(A, first[-1][1]["session_id"])
    again = run_id(world.engine, A, None, "What is one?", "msg-stale-00008")
    assert again[-1][0] == "done" and "replayed" not in again[-1][1] and again[-1][1]["session_id"] != first[-1][1]["session_id"]


def test_a_message_without_an_id_is_handled_as_before_and_a_bad_id_is_a_400(server):
    call = server.call
    plain = server.events(call("POST", "/chat", {"message": "What is one?"}, raw=True)[1])[-1][1]
    assert "replayed" not in plain
    again = server.events(call("POST", "/chat", {"message": "What is one?"}, raw=True)[1])[-1][1]
    assert again["session_id"] != plain["session_id"]  # no id: nothing recognises a resend
    for bad in ("short", "has space in it", 12345678, "x" * 65, "semi;colon-id", ""):
        assert call("POST", "/chat", {"message": "x", "message_id": bad})[0] == 400, bad
    body = {"message": "What is two?", "message_id": "web-uuid-0000-0001"}
    one = server.events(call("POST", "/chat", body, raw=True)[1])[-1][1]
    status, text, _ = call("POST", "/chat", body, raw=True)
    assert status == 200 and server.events(text)[-1][1] == {**one, "replayed": True}
    status, reply, _ = call("POST", "/chat", {**body, "message": "What is three?"})
    assert status == 409 and "different message" in reply["error"]
    held = server.engine.open(tenants_id(server), None, "What is four?", "web-uuid-0000-0002")
    status, reply, _ = call("POST", "/chat", {"message": "What is four?", "message_id": "web-uuid-0000-0002"})
    assert status == 409 and "still answering" in reply["error"]
    held.release()
    assert call("POST", "/chat", {"message": "What is four?", "message_id": "web-uuid-0000-0002"}, raw=True)[0] == 200


# ---- the lease on a session (11.152) ----

def locks(world, tenant, session):
    got = world.client.get_item(TableName="bookmark-chats", Key={"PK": {"S": f"T#{tenant}#S#{session}"}, "SK": {"S": "LOCK"}})
    return got.get("Item")


def test_a_follow_up_holds_the_session_until_its_turn_ends_and_another_task_is_refused_at_once(world):
    session = run(world.engine, A, None, "What is one?")[-1][1]["session_id"]
    assert locks(world, A, session) is None  # a first message takes no lease, and a finished turn gives it back
    other = ChatEngine(world.store, world.pipeline, world.router)
    held = world.engine.open(A, session, "second")
    assert locks(world, A, session) is not None
    calls = len(world.pipeline.generator.calls)
    for engine in (other, world.engine):
        with pytest.raises(ChatBusy):
            engine.open(A, session, "third")  # another task through the lease, this one through its own set
    assert len(world.pipeline.generator.calls) == calls and world.router.calls[-1]["message"] != "third"  # no model call, nothing read
    assert names(list(world.engine.run(held)))[-1] == "done" and locks(world, A, session) is None
    assert names(list(other.run(other.open(A, session, "third"))))[-1] == "done"  # free again
    assert world.store.get_session(A, session)["turn_count"] == 3


def test_a_refused_or_failed_open_and_an_abandoned_stream_leave_no_lease_behind(world):
    session = run(world.engine, A, None, "What is one?")[-1][1]["session_id"]
    with pytest.raises(SessionNotFound):
        world.engine.open(A, "f" * 32, "x")
    with pytest.raises(SessionNotFound):
        world.engine.open(B, session, "x")  # another tenant's session: refused before any lease is written
    assert locks(world, B, session) is None and locks(world, A, "f" * 32) is None
    events = world.engine.run(world.engine.open(A, session, "second"))
    next(events)
    events.close()  # the client went away
    assert locks(world, A, session) is None
    world.pipeline.generator.fail_after = 0
    assert list(world.engine.run(world.engine.open(A, session, "second")))[-1][0] == "error"  # an error event
    assert locks(world, A, session) is None


def test_a_resend_of_a_stored_message_replays_even_while_another_task_holds_the_lease(world):
    session = run(world.engine, A, None, "What is one?")[-1][1]["session_id"]
    first = run_id(world.engine, A, session, "second", "msg-lease-0009")
    other = ChatEngine(world.store, world.pipeline, world.router)
    held = world.engine.open(A, session, "a different message")
    again = run_id(other, A, session, "second", "msg-lease-0009")
    assert again[-1][1] == {**first[-1][1], "replayed": True}
    held.release()


# ---- the HTTP layer ----

@pytest.fixture
def server(world, tmp_path):
    path = tmp_path / "tenants.json"
    alice_id, alice = tenants.create("alice", path)
    bob_id, bob = tenants.create("bob", path)
    world.tokens = {"alice": (alice_id, alice), "bob": (bob_id, bob)}
    on = service.make_server(lambda q, t: {"answer": "x", "sources": []}, port=0, tenants_file=path, cache=world.pipeline.cache, chat=world.engine)
    off = service.make_server(lambda q, t: {"answer": "x", "sources": []}, port=0, tenants_file=path)
    for item in (on, off):
        threading.Thread(target=item.serve_forever, daemon=True).start()

    def call(method, url, body=None, token="alice", server=on, raw=False):
        data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
        headers = {"Authorization": f"Bearer {world.tokens[token][1] if token in world.tokens else token}"} if token else {}
        request = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}{url}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                payload = response.read().decode()
                return response.status, (payload if raw else json.loads(payload) if payload else None), dict(response.headers)
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode() or "null"), dict(error.headers)

    def events(text):
        out = []
        for block in text.strip().split("\n\n"):
            lines = dict(line.split(": ", 1) for line in block.split("\n"))
            out.append((lines["event"], json.loads(lines["data"])))
        return out

    world.call, world.events, world.off = call, events, off
    yield world
    for item in (on, off):
        item.shutdown()
        item.server_close()


def test_post_chat_streams_server_sent_events_and_every_early_failure_is_a_status(server):
    status, text, headers = server.call("POST", "/chat", {"message": "What is one?"}, raw=True)
    assert status == 200 and headers["Content-Type"].startswith("text/event-stream") and headers["Cache-Control"] == "no-store"
    parsed = server.events(text)
    assert [n for n, _ in parsed] == ["meta", "delta", "delta", "done"] and parsed[-1][1]["turn"] == 1
    session = parsed[-1][1]["session_id"]
    status, text, _ = server.call("POST", "/chat", {"message": "next", "session_id": session}, raw=True)
    assert status == 200 and server.events(text)[-1][1]["turn"] == 2
    call = server.call
    assert call("POST", "/chat", {"message": "x"}, token="wrong")[0] == 401 and call("POST", "/chat", {"message": "x"}, token=None)[0] == 401
    for bad in ({}, {"message": ""}, {"message": "  "}, {"message": 5}, {"message": "x" * 2001}, {"message": "x", "tenant_id": B}, {"message": "x", "session_id": 5}, b"not json"):
        assert call("POST", "/chat", bad)[0] == 400, bad
    assert call("POST", "/chat", {"message": "x", "session_id": "f" * 32})[0] == 404 and call("POST", "/chat", {"message": "x", "session_id": "nope"})[0] == 404
    assert call("POST", "/chat", {"message": "x", "session_id": session}, token="bob")[0] == 404  # another tenant's session
    assert call("POST", "/chat?x=1", {"message": "x"})[0] == 404
    assert call("POST", "/chat", {"message": "x"}, server=server.off)[0] == 404  # no chat table: no /chat
    held = server.engine.open(tenants_id(server), session, "busy")
    status, body, headers = call("POST", "/chat", {"message": "x", "session_id": session})
    assert status == 409 and "answering" in body["error"] and headers["Retry-After"] == "2"
    held.release()


def tenants_id(server):
    return server.tokens["alice"][0]


def test_the_sessions_can_be_listed_opened_renamed_archived_and_deleted_by_their_owner_only(server):
    call = server.call
    ids = []
    for question in ("What is one?", "What is two?"):
        ids.append(server.events(call("POST", "/chat", {"message": question}, raw=True)[1])[-1][1]["session_id"])
    status, body, _ = call("GET", "/chat/sessions")
    assert status == 200 and [s["session_id"] for s in body["sessions"]] == ids[::-1] and set(body["sessions"][0]) == {"session_id", "title", "archived", "pinned", "turn_count", "created_at", "updated_at"}
    status, body, _ = call("GET", f"/chat/sessions/{ids[0]}")
    turn = body["turns"][0]
    assert status == 200 and body["session"]["title"] == "What is one?" and turn["searched"] and turn["sources"][0]["title"] == "Page One"
    assert not {"chunk_ids", "page_versions", "pipeline_version", "tenant_id", "cached"} & set(turn)
    assert call("GET", "/chat/sessions", token="bob")[1]["sessions"] == []
    for method, body in (("GET", None), ("PATCH", {"title": "mine"}), ("DELETE", None)):
        assert call(method, f"/chat/sessions/{ids[0]}", body, token="bob")[0] == 404  # another tenant's session is a 404 whatever the route
    assert call("PATCH", f"/chat/sessions/{ids[0]}", {"title": "  Renamed  "})[1]["title"] == "Renamed"
    assert call("PATCH", f"/chat/sessions/{ids[0]}", {"archived": True})[1]["archived"] is True
    assert [s["session_id"] for s in call("GET", "/chat/sessions")[1]["sessions"]] == [ids[1]]
    assert [s["session_id"] for s in call("GET", "/chat/sessions?archived=true")[1]["sessions"]] == [ids[0]]
    for bad in ({}, {"title": ""}, {"title": 5}, {"archived": "yes"}, {"other": 1}, {"title": "x", "tenant_id": B}):
        assert call("PATCH", f"/chat/sessions/{ids[1]}", bad)[0] == 400, bad
    for url in ("/chat/sessions?archived=maybe", "/chat/sessions?limit=0", "/chat/sessions?limit=51", "/chat/sessions?cursor=junk", f"/chat/sessions/{ids[0]}?limit=x"):
        assert call("GET", url)[0] == 400, url
    assert call("GET", "/chat/sessions", token="wrong")[0] == 401 and call("GET", "/chat/sessions", token=None)[0] == 401
    assert call("POST", "/chat/sessions", {}, token="alice")[0] == 404 and call("DELETE", "/chat/sessions")[0] == 404 and call("GET", "/chat/sessions/short")[0] == 404
    assert call("GET", "/chat/sessions", server=server.off)[0] == 404
    assert call("DELETE", f"/chat/sessions/{ids[0]}")[0] == 200 and call("GET", f"/chat/sessions/{ids[0]}")[0] == 404 and call("DELETE", f"/chat/sessions/{ids[0]}")[0] == 404


def test_the_eleventh_active_chat_is_a_409_until_one_is_archived(server):
    call, ids = server.call, []
    for n in range(10):
        ids.append(server.events(call("POST", "/chat", {"message": f"question {n}"}, raw=True)[1])[-1][1]["session_id"])
    status, body, _ = call("POST", "/chat", {"message": "one more"})
    assert status == 409 and "archive or delete" in body["error"]
    assert call("PATCH", f"/chat/sessions/{ids[0]}", {"archived": True})[0] == 200
    assert call("POST", "/chat", {"message": "one more"}, raw=True)[0] == 200
    assert call("PATCH", f"/chat/sessions/{ids[0]}", {"archived": False})[0] == 409  # bringing it back would be the eleventh


def test_a_store_that_cannot_be_read_is_a_503_before_the_stream(server):
    session = server.events(server.call("POST", "/chat", {"message": "What is one?"}, raw=True)[1])[-1][1]["session_id"]
    server.client.delete_table(TableName="bookmark-chats")
    status, body, _ = server.call("POST", "/chat", {"message": "next", "session_id": session})
    assert status == 503 and body == {"error": "chat storage unavailable"}
    assert server.call("GET", "/chat/sessions")[0] == 503 and server.call("GET", f"/chat/sessions/{session}")[0] == 503
    assert server.engine._busy == set()  # the failed open did not leave the session locked


def test_query_still_works_beside_the_chat(server):
    status, body, _ = server.call("POST", "/query", {"question": "q"})
    assert status == 200 and body["answer"] == "x"


# ---- the streamed generator ----

class StreamResponse:
    def __init__(self, status, lines, headers=None):
        self.status_code, self._lines, self.headers, self.text = status, lines, headers or {}, "".join(lines)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_lines(self):
        yield from self._lines

    def read(self):
        return b""


class StreamClient:
    def __init__(self, *responses):
        self.responses, self.sent = list(responses), []

    def stream(self, method, url, json=None, headers=None):
        self.sent.append(json)
        return self.responses.pop(0)


def chunk_line(text=None, **extra):
    body = {"choices": [{"delta": {"content": text} if text is not None else {}, "finish_reason": extra.pop("finish", None)}], **extra}
    return "data: " + json.dumps(body)


@pytest.fixture(autouse=True)
def no_key(monkeypatch):
    monkeypatch.setattr("indexer.rerank.read_key", lambda name: "test-key")
    monkeypatch.setattr("indexer.generate.time.sleep", lambda s: None)


def test_the_stream_gives_out_the_text_as_it_arrives_skips_comments_and_counts_usage():
    lines = [": OPENROUTER PROCESSING", "", chunk_line(""), chunk_line("  Hel"), "", chunk_line("lo"), chunk_line(" world", provider="ModelRun"),
             chunk_line(None, finish="stop", usage={"prompt_tokens": 40, "completion_tokens": 3, "cost": 0.0002}), "data: [DONE]"]
    client = StreamClient(StreamResponse(200, lines))
    generator = ApiGenerator(client=client)
    pieces = list(generator.stream_generate("q", ["context"]))
    assert pieces == ["Hel", "lo", " world"]  # nothing before the first word, and the first piece has no leading space
    assert client.sent[0]["stream"] is True and client.sent[0]["messages"][-1]["content"].count("<QUESTION>\nq\n") == 1
    assert generator.last["prompt_tokens"] == 40 and generator.last["provider"] == "ModelRun" and generator.usage["requests"] == 1 and generator.usage["cost"] == 0.0002


def test_nothing_to_answer_from_is_one_abstain_piece_and_no_call():
    client = StreamClient()
    generator = ApiGenerator(client=client)
    assert list(generator.stream_generate("q", [])) == [ABSTAIN] and list(generator.stream_chat("q", [], [])) == [ABSTAIN] and client.sent == []


def test_a_chat_stream_sends_the_same_messages_the_whole_answer_call_does():
    history = [{"user": "earlier", "assistant": "answer"}]
    whole, streamed = StreamClient(), StreamClient(StreamResponse(200, [chunk_line("ok"), "data: [DONE]"]))
    whole.post = lambda url, json=None, headers=None: type("R", (), {"status_code": 200, "headers": {}, "json": lambda s: {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}})() if whole.sent.append(json) is None else None
    ApiGenerator(client=whole).generate_chat("q", history, ["ctx"], None, "low", "typed")
    list(ApiGenerator(client=streamed).stream_chat("q", history, ["ctx"], None, "low", "typed"))
    assert streamed.sent[0]["messages"] == whole.sent[0]["messages"] and streamed.sent[0]["stream"] is True and "stream" not in whole.sent[0]


def test_a_rate_limit_before_the_first_piece_is_retried_and_a_failure_after_it_is_raised():
    ok = StreamResponse(200, [chunk_line("done"), "data: [DONE]"])
    assert list(ApiGenerator(client=StreamClient(StreamResponse(429, [], {"retry-after": "0"}), StreamResponse(503, []), ok)).stream_generate("q", ["c"])) == ["done"]
    with pytest.raises(RuntimeError, match="HTTP 400"):
        list(ApiGenerator(client=StreamClient(StreamResponse(400, ["bad"]))).stream_generate("q", ["c"]))
    with pytest.raises(RuntimeError, match="still failing"):
        list(ApiGenerator(client=StreamClient(*[StreamResponse(503, [])] * 3), retries=2).stream_generate("q", ["c"]))
    halfway = StreamResponse(200, [chunk_line("part"), 'data: {"error": {"message": "x"}}'])
    seen = []
    with pytest.raises(RuntimeError, match="while streaming"):
        for piece in ApiGenerator(client=StreamClient(halfway)).stream_generate("q", ["c"]):
            seen.append(piece)
    assert seen == ["part"]  # what was given out stays given out; the caller sees the error
    with pytest.raises(RuntimeError, match="no text"):
        list(ApiGenerator(client=StreamClient(StreamResponse(200, [chunk_line(""), "data: [DONE]"]))).stream_generate("q", ["c"]))


# -- the model-written title after the first answer (11.271) ---------------------------------------------------------------------------
class FakeTitler:
    def __init__(self, title="Speculative decoding explained", fail=False, between=None):
        self.title_text, self.fail, self.between, self.calls, self.last = title, fail, between, [], {"prompt_tokens": 90, "completion_tokens": 6, "cost": 0.00002}

    def title(self, message, answer=""):
        self.calls.append((message, answer))
        if self.fail:
            raise RuntimeError("the model is down")
        if self.between:
            self.between()
        return self.title_text


def titled(world, titler):
    return ChatEngine(world.store, world.pipeline, world.router, titler)


def test_the_first_answer_of_a_chat_gets_a_model_title_after_done_and_it_is_stored(world):
    titler = FakeTitler()
    events = run(titled(world, titler), A, None, "What is one?")
    assert names(events) == ["meta", "delta", "delta", "done", "title"]  # the title comes after the complete answer
    done, title = events[3][1], events[4][1]
    assert title == {"session_id": done["session_id"], "title": "Speculative decoding explained"}
    assert world.store.get_session(A, done["session_id"])["title"] == "Speculative decoding explained"
    assert titler.calls == [("What is one?", done["answer"])]


def test_a_follow_up_a_replay_and_a_chat_without_a_titler_get_no_title_call(world):
    titler = FakeTitler()
    engine = titled(world, titler)
    first = run(engine, A, None, "What is one?")
    session = first[3][1]["session_id"]
    follow = run(engine, A, session, "and two?")
    assert "title" not in names(follow) and len(titler.calls) == 1
    assert "title" not in names(run(world.engine, A, None, "A different question?"))  # the plain engine has no titler


def test_a_failing_title_call_keeps_the_first_message_title_and_the_chat_still_works(world):
    events = run(titled(world, FakeTitler(fail=True)), A, None, "What is one?")
    assert names(events) == ["meta", "delta", "delta", "done"]
    assert world.store.get_session(A, events[3][1]["session_id"])["title"] == "What is one?"


def test_a_rename_made_before_the_title_arrives_is_kept(world):
    holder = {}
    titler = FakeTitler(between=lambda: world.store.rename(A, holder["id"], "My own name"))
    engine = titled(world, titler)
    turn = engine.open(A, None, "What is one?")
    events = []
    for event in engine.run(turn):
        events.append(event)
        if event[0] == "done":
            holder["id"] = event[1]["session_id"]
    assert "title" not in names(events)
    assert world.store.get_session(A, holder["id"])["title"] == "My own name"


def test_an_abstained_first_answer_sends_the_model_the_message_only(world):
    world.pipeline.found = []
    titler = FakeTitler()
    run(titled(world, titler), A, None, "Something I never saved?")
    assert titler.calls == [("Something I never saved?", "")]


def test_a_chat_can_be_pinned_and_unpinned_and_pinned_chats_come_first_and_an_archived_chat_cannot_be_pinned(server):
    call, ids = server.call, []
    for question in ("What is one?", "What is two?", "What is three?"):
        ids.append(server.events(call("POST", "/chat", {"message": question}, raw=True)[1])[-1][1]["session_id"])
    assert [s["pinned"] for s in call("GET", "/chat/sessions")[1]["sessions"]] == [False, False, False]
    assert call("PATCH", f"/chat/sessions/{ids[0]}", {"pinned": True})[1]["pinned"] is True
    listed = call("GET", "/chat/sessions")[1]["sessions"]
    assert [(s["session_id"], s["pinned"]) for s in listed] == [(ids[0], True), (ids[2], False), (ids[1], False)]  # pinned first, then newest first
    follow = server.events(call("POST", "/chat", {"message": "and more?", "session_id": ids[0]}, raw=True)[1])[-1][1]
    assert follow["turn"] == 2 and call("GET", "/chat/sessions")[1]["sessions"][0]["session_id"] == ids[0]  # a new turn keeps it pinned
    assert call("GET", f"/chat/sessions/{ids[0]}")[1]["session"]["pinned"] is True
    assert call("PATCH", f"/chat/sessions/{ids[0]}", {"pinned": False})[1]["pinned"] is False
    assert call("PATCH", f"/chat/sessions/{ids[0]}", {"pinned": True, "title": "Kept"})[1]["title"] == "Kept"
    assert call("PATCH", f"/chat/sessions/{ids[0]}", {"archived": True})[1]["pinned"] is False  # archiving unpins
    assert call("PATCH", f"/chat/sessions/{ids[0]}", {"pinned": True})[0] == 400  # an archived chat cannot be pinned
    assert call("PATCH", f"/chat/sessions/{ids[1]}", {"archived": True, "pinned": True})[0] == 400
    assert call("PATCH", f"/chat/sessions/{ids[0]}", {"archived": False, "pinned": True})[1]["pinned"] is True  # back from the archive, and pinned
    for bad in ({"pinned": "yes"}, {"pinned": 1}, {"pinned": None}):
        assert call("PATCH", f"/chat/sessions/{ids[1]}", bad)[0] == 400, bad
    assert call("PATCH", f"/chat/sessions/{ids[0]}", {"pinned": True}, token="bob")[0] == 404  # another tenant's chat
    assert [s["pinned"] for s in call("GET", "/chat/sessions", token="bob")[1]["sessions"]] == []
