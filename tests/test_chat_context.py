"""Chat context assembly: history, held chunks, fetching by id inside the tenant, merging with a new search."""
import pytest

from indexer import chat_context as cc

A, B, C = "a" * 20, "b" * 20, "c" * 20
TENANT, OTHER = "t_" + "1" * 16, "t_" + "2" * 16


def turn(user, answer="ok", ids=(), titles=()):
    return {"user_message": user, "answer": answer, "chunk_ids": list(ids),
            "sources": [{"url": f"https://x/{t}", "title": t, "heading_path": "", "rerank_score": 0.5} for t in titles]}


class FakeIndex:
    def __init__(self, namespaces):
        self.namespaces, self.calls = namespaces, []  # namespace -> {id: fields}

    def for_namespace(self, namespace):
        self.calls.append(("namespace", namespace))
        index = self
        return type("Scoped", (), {"fetch": lambda s, ids, fields: index._fetch(namespace, ids, fields)})()

    def _fetch(self, namespace, ids, fields):
        self.calls.append(("fetch", namespace, list(ids), list(fields)))
        return {i: self.namespaces[namespace][i] for i in ids if i in self.namespaces.get(namespace, {})}


def doc(text, url="https://x/p", index=0, **extra):
    return {"text": text, "url": url, "title": "T", "category": "c", "heading_path": "h", "chunk_index": index, **extra}


def test_history_keeps_recent_turns_and_the_newest_even_when_too_long():
    turns = [turn(f"q{i}", f"a{i}") for i in range(10)]
    assert [h["user"] for h in cc.history_of(turns, keep=3)] == ["q7", "q8", "q9"]
    assert cc.history_of(turns, keep=3)[0] == {"user": "q7", "assistant": "a7"}
    assert [h["user"] for h in cc.history_of(turns, keep=3, max_chars=8)] == ["q8", "q9"]  # oldest dropped until it fits
    assert [h["user"] for h in cc.history_of([turn("q", "x" * 500)], max_chars=10)] == ["q"]
    assert cc.history_of(turns, keep=0) == [] and cc.history_of([]) == []


def test_held_is_the_newest_turn_that_kept_chunks_and_skips_abstained_ones():
    turns = [turn("q1", ids=[A, B], titles=["One", "One", "Two"]), turn("q2", answer="I don't have enough information")]
    assert cc.held(turns) == {"ids": [A, B], "titles": ["One", "Two"]}
    assert cc.held([turn("q")]) == {"ids": [], "titles": []}
    assert cc.held([turn("q", ids=[A, B, C])], limit=2)["ids"] == [A, B]
    no_title = {"user_message": "q", "answer": "a", "chunk_ids": [A], "sources": [{"url": "https://x/p"}]}
    assert cc.held([no_title])["titles"] == ["https://x/p"]


def test_fetch_reads_only_the_tenants_namespace_and_keeps_the_order():
    index = FakeIndex({TENANT: {A: doc("text a"), B: doc("text b", index=3)}, OTHER: {C: doc("secret")}})
    hits, missing = cc.fetch_held(index, TENANT, [B, A, C])
    assert [h["id"] for h in hits] == [B, A] and hits[0]["chunk_index"] == 3 and hits[0]["text"] == "text b"
    assert missing == [C]  # another tenant's id is not found, never read
    assert {call[1] for call in index.calls} == {TENANT}
    assert sum(1 for call in index.calls if call[0] == "fetch") == 1


def test_a_hidden_or_empty_chunk_counts_as_missing():
    index = FakeIndex({TENANT: {A: doc("text", pending=True), B: doc("")}})
    assert cc.fetch_held(index, TENANT, [A, B]) == ([], [A, B])
    assert cc.fetch_held(index, TENANT, []) == ([], []) and index.calls == [("namespace", TENANT), ("fetch", TENANT, [A, B], cc.FETCH_FIELDS)]


def test_a_bad_tenant_id_is_refused_before_any_request():
    index = FakeIndex({})
    with pytest.raises(ValueError):
        cc.fetch_held(index, "not-a-tenant", [A])
    assert index.calls == []


def test_merge_puts_new_results_first_and_drops_repeats_by_id_or_place():
    found = [{"id": A, "url": "u1", "chunk_index": 0}, {"id": "", "url": "u2", "chunk_index": 4}]
    carried = [{"id": A, "url": "u1", "chunk_index": 0}, {"id": B, "url": "u2", "chunk_index": 4},
               {"id": C, "url": "u3", "chunk_index": 1}, {"id": C, "url": "u3", "chunk_index": 1}]
    assert [h["id"] for h in cc.merge(found, carried)] == [A, "", C]
    assert cc.merge([], carried)[0]["id"] == A and cc.merge(found, []) == found


def test_option_a_only_the_first_message_writes_and_only_searching_turns_read():
    assert cc.cache_writes(first_message=True, searched=True) is True
    assert cc.cache_writes(first_message=False, searched=True) is False  # a follow-up's answer may lean on the chat
    assert cc.cache_writes(first_message=False, searched=False) is False
    assert cc.cache_reads(searched=True) is True and cc.cache_reads(searched=False) is False


def test_cited_pages_are_those_of_the_turns_the_history_still_holds():
    turns = [{"user_message": f"q{i}", "page_versions": {f"{i:016x}": "1"}} for i in range(8)]
    assert cc.cited_pages(turns, keep=3) == [f"{i:016x}" for i in (5, 6, 7)]
    assert cc.cited_pages([{"user_message": "q"}, {"user_message": "r", "page_versions": {"a" * 16: "2"}}]) == ["a" * 16]
    assert cc.cited_pages(turns, keep=0) == []


def test_a_cited_page_whose_counter_changed_makes_the_chat_search_again_and_an_unknown_one_never_blocks():
    page, other = "a" * 16, "b" * 16
    turns = [{"user_message": "q1", "page_versions": {page: "3"}}, {"user_message": "q2"}, {"user_message": "q3", "page_versions": {other: "0"}}]
    assert cc.pages_stale(turns, {page: "3", other: "0"}) is False
    assert cc.pages_stale(turns, {page: "4", other: "0"}) is True  # an older turn's page changed: its answer is still in the history
    assert cc.pages_stale(turns, {page: "3", other: "1"}) is True
    assert cc.pages_stale(turns, {page: "9"}, keep=1) is False  # a turn the history no longer holds is not checked
    assert cc.pages_stale(turns, None) is False  # Redis could not be read
    assert cc.pages_stale([{"user_message": "a turn from before the field"}], {page: "9"}) is False
