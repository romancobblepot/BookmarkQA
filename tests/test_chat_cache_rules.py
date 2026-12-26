"""The response-cache rules for chats (11.140, 11.141): chunk ids in the cached value, the page counter, the router's override and form rule."""
import json
import threading
import urllib.request

import pytest

from indexer import service, tenants
from indexer.cache import ResponseCache, page_id
from indexer.chat import ROUTER_PROMPT, Router, router_user_message
from indexer.chat_store import clean_turn

TENANT = "t_0123456789abcdef"
IDS = ["a" * 20, "b" * 20]


class FakeRedis:
    def __init__(self):
        self.values, self.down = {}, False

    def _call(self):
        if self.down:
            raise ConnectionError("down")

    def get(self, key):
        self._call()
        return self.values.get(key)

    def set(self, key, value, ex=None):
        self._call()
        self.values[key] = value

    def incr(self, key):
        self._call()
        self.values[key] = str(int(self.values.get(key, 0)) + 1)
        return int(self.values[key])

    def mget(self, keys):
        self._call()
        return [self.values.get(key) for key in keys]


def test_the_cached_value_holds_chunk_ids_and_titles_and_never_text():
    cache = ResponseCache(lambda: FakeRedis(), version="v")
    key = cache.key(TENANT, "What is x?")
    sources = [{"url": "u", "title": "A page", "heading_path": "", "rerank_score": 0.5}]
    cache.set(key, {"answer": "a", "sources": sources, "confidence": "high", "chunk_ids": IDS, "context": ["not stored"]})
    assert cache.get(key) == {"answer": "a", "sources": sources, "confidence": "high", "chunk_ids": IDS}
    other = cache.key(TENANT, "What is y?")
    cache.set(other, {"answer": "b", "sources": [], "chunk_ids": ["a" * 20, ""]})  # a hit with no id (the local evals): no ids kept at all
    assert "chunk_ids" not in cache.get(other)


def test_each_page_has_its_own_counter_and_the_tenant_counter_stays_as_a_flush():
    redis = FakeRedis()
    cache = ResponseCache(lambda: redis, version="v")
    one, two = "https://x.example/one", "https://x.example/two?utm_source=mail"
    assert cache.page_versions(TENANT, [one, two]) == {page_id(one): "0", page_id(two): "0"}
    assert cache.page_changed(TENANT, one) and cache.page_changed(TENANT, one)
    assert cache.page_versions(TENANT, [one, two]) == {page_id(one): "2", page_id(two): "0"}
    assert page_id(two) == page_id("https://x.example/two")  # tracking parameters do not make another page
    assert any(key == f"rag:{{{TENANT}}}:page:{page_id(one)}" for key in redis.values)  # the tenant in braces: one cluster slot
    from redis.cluster import key_slot

    assert key_slot(cache._page_key(TENANT, page_id(one)).encode()) == key_slot(cache._page_key(TENANT, page_id(two)).encode())  # one cluster slot: one MGET works
    assert cache.page_versions(TENANT, []) == {} and cache.versions_by_id(TENANT, []) == {}
    before = cache.key(TENANT, "q")
    assert cache.pages_changed(TENANT) and cache.key(TENANT, "q") != before  # the old whole-tenant flush still works
    with pytest.raises(ValueError):
        cache.page_changed("not-a-tenant", one)
    with pytest.raises(ValueError):
        cache.versions_by_id("not-a-tenant", [page_id(one)])
    redis.down = True
    assert cache.page_versions(TENANT, [one]) is None and cache.page_changed(TENANT, one) is False


def test_an_entry_is_served_only_while_every_page_it_used_is_unchanged():
    redis = FakeRedis()
    cache = ResponseCache(lambda: redis, version="v")
    one, two = "https://x.example/one", "https://x.example/two"
    key = cache.key(TENANT, "q")
    cache.set(key, {"answer": "a", "sources": [], "chunk_ids": IDS, "pages": cache.page_versions(TENANT, [one, two])})
    assert cache.get_fresh(TENANT, key)["answer"] == "a"
    cache.page_changed(TENANT, "https://x.example/unrelated")
    assert cache.get_fresh(TENANT, key) is not None  # another page changing does not touch it: the blast radius is the page
    cache.page_changed(TENANT, two)
    assert cache.get_fresh(TENANT, key) is None
    cache.set(key, {"answer": "again", "sources": [], "pages": cache.page_versions(TENANT, [one, two])})
    assert cache.get_fresh(TENANT, key)["answer"] == "again"
    cache.set("rag:old", {"answer": "no pages recorded", "sources": []})
    assert cache.get_fresh(TENANT, "rag:old") is None and cache.get_fresh(TENANT, "rag:missing") is None
    redis.down = True
    assert cache.get_fresh(TENANT, key) is None


def test_an_answer_made_while_its_page_changes_is_never_served():
    redis = FakeRedis()
    cache = ResponseCache(lambda: redis, version="v")
    url = "https://x.example/one"
    key = cache.key(TENANT, "q")
    seen = cache.page_versions(TENANT, [url])  # the pipeline reads this after retrieval, before generating
    cache.page_changed(TENANT, url)  # the page is re-indexed while the answer is being written
    cache.set(key, {"answer": "from the old page", "sources": [], "pages": seen})
    assert cache.get_fresh(TENANT, key) is None


def test_query_answers_carry_titles_and_the_cache_keeps_ids_and_pages_but_the_client_sees_neither(tmp_path):
    cache = ResponseCache(lambda: FakeRedis(), version="v")
    path = tmp_path / "tenants.json"
    tenant, token = tenants.create("t", path)
    urls = {"what is x": "https://x.example/x", "what is y": "https://x.example/y"}
    asked = []

    def answer(question, tenant_id):
        asked.append(question)
        sources = [{"url": urls[question], "title": "A page", "heading_path": "", "rerank_score": 0.9}]
        return {"answer": "x", "sources": sources, "confidence": "high", "chunk_ids": IDS, "pages": cache.page_versions(tenant_id, [urls[question]])}

    server = service.make_server(answer, port=0, tenants_file=path, cache=cache)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def ask(question):
        request = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/query", data=json.dumps({"question": question}).encode(),
                                         headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.headers["X-Cache"], json.loads(response.read())

    try:
        first, second, other = ask("what is x"), ask("what is x"), ask("what is y")
        assert [first[0], second[0], other[0]] == ["miss", "hit", "miss"]
        assert first[1] == second[1] and set(first[1]) == {"answer", "sources", "confidence"}  # no chunk_ids, no pages: on a miss or a hit
        assert first[1]["sources"][0]["title"] == "A page"
        entry = cache.get(cache.key(tenant, "what is x"))
        assert entry["chunk_ids"] == IDS and entry["pages"] == cache.page_versions(tenant, [urls["what is x"]])
        cache.page_changed(tenant, urls["what is x"])  # one page changes: only the answers that used it stop being served
        assert [ask("what is x")[0], ask("what is y")[0]] == ["miss", "hit"]
    finally:
        server.shutdown()
        server.server_close()
    assert asked == ["what is x", "what is y", "what is x"]


def test_an_answer_with_no_recorded_pages_is_not_cached(tmp_path):
    cache = ResponseCache(lambda: FakeRedis(), version="v")
    path = tmp_path / "tenants.json"
    tenant, token = tenants.create("t", path)
    server = service.make_server(lambda q, t: {"answer": "x", "sources": [], "confidence": "high"}, port=0, tenants_file=path, cache=cache)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        request = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/query", data=b'{"question": "q"}', headers={"Authorization": f"Bearer {token}"})
        urllib.request.urlopen(request, timeout=10).read()
    finally:
        server.shutdown()
        server.server_close()
    assert cache.get(cache.key(tenant, "q")) is None


def test_the_pipeline_reads_the_pages_counters_after_retrieval_and_before_generating():
    from indexer.rag import RagPipeline

    order = []

    class Generator:
        def generate(self, query, context, *args, **kwargs):
            order.append("generate")
            return "an answer"

    class Reranker:
        def score(self, query, texts):
            return [0.9] * len(texts)

    found = [{"id": "a" * 20, "text": "t1", "url": "https://x.example/one", "title": "One", "chunk_index": 0, "heading_path": ""},
             {"id": "b" * 20, "text": "t2", "url": "https://x.example/two", "title": "Two", "chunk_index": 1, "heading_path": ""}]

    def versions(urls):
        order.append(("versions", sorted(urls)))
        return {"p1": "3"}

    pipeline = RagPipeline(k=2, generator=Generator(), reranker=Reranker(), confidence=True)
    result = pipeline.invoke("q", candidates=lambda q: found, page_versions=versions)
    assert order == [("versions", ["https://x.example/one", "https://x.example/two"]), "generate"]
    assert result["pages"] == {"p1": "3"} and result["chunk_ids"] == ["a" * 20, "b" * 20]
    assert [s["title"] for s in result["sources"]] == ["One", "Two"]
    assert "pages" not in pipeline.invoke("q", candidates=lambda q: found)  # no cache, nothing recorded


class FakeResponse:
    status_code, headers = 200, {}

    def __init__(self, text):
        self._body = {"choices": [{"message": {"content": text}, "finish_reason": "stop"}], "usage": {}}

    def json(self):
        return self._body


class FakeClient:
    def __init__(self, text):
        self.text, self.sent = text, []

    def post(self, url, json=None, headers=None):
        self.sent.append(json)
        return FakeResponse(self.text)


@pytest.fixture(autouse=True)
def no_key(monkeypatch):
    monkeypatch.setattr("indexer.rerank.read_key", lambda name: "test-key")


def test_a_forced_search_overrides_no_search_and_asks_the_model_for_the_question():
    history = [{"user": "What is a Bloom filter?", "assistant": "A set structure."}]
    client = FakeClient('{"search": false}')
    assert Router(client=client).decide("thanks", history, ["Bloom filter"], force_search=True) == \
        {"search": True, "question": "thanks", "decided_by": "model"}
    assert "A search is required for this message" in client.sent[0]["messages"][1]["content"]
    asked = FakeClient('{"search": true, "question": "What is the false positive rate of a Bloom filter?"}')
    assert Router(client=asked).decide("and its rate?", history, [], force_search=True)["question"] == "What is the false positive rate of a Bloom filter?"
    plain = FakeClient('{"search": false}')
    assert Router(client=plain).decide("thanks", history, [])["search"] is False
    assert "A search is required" not in plain.sent[0]["messages"][1]["content"]
    assert "A search is required" not in router_user_message("m", history, [])


def test_the_router_keeps_the_form_of_the_answer_inside_the_question():
    assert "keep any instruction about the form of the answer" in ROUTER_PROMPT and "inside the question" in ROUTER_PROMPT


def test_a_turn_may_record_the_counters_of_the_pages_it_cited_and_nothing_else():
    base = {"user_message": "q", "answer": "a", "searched": True}
    assert clean_turn({**base, "page_versions": {"a" * 16: "17"}})["page_versions"] == {"a" * 16: "17"}
    for bad in ({"a" * 16: 17}, {"a" * 16: "x"}, {"not-a-page": "1"}, {"a" * 16: "1" * 30}, {format(i, "016x"): "1" for i in range(51)}):
        with pytest.raises(ValueError):
            clean_turn({**base, "page_versions": bad})
    with pytest.raises(ValueError):
        clean_turn({**base, "page_version": "17"})  # the old single counter is gone
