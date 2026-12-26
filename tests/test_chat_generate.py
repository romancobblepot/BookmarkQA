"""The multi-turn generator (`ApiGenerator.generate_chat`): what it sends. No network: a fake client records the call."""
import pytest

from indexer.generate import ABSTAIN, CHAT_PROMPT, LABELLED_PROMPT, LOW_CONFIDENCE_PROMPT, SYSTEM_PROMPT, ApiGenerator

HISTORY = [{"user": "What is a Bloom filter?", "assistant": "A compact set structure."},
           {"user": "Is a false negative possible?", "assistant": "No."}]


class FakeClient:
    def __init__(self, text="an answer"):
        self.text, self.sent = text, []

    def post(self, url, json=None, headers=None):
        self.sent.append(json)
        body = {"provider": "ModelRun", "choices": [{"message": {"content": self.text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 5, "cost": 0.0001}}
        return type("R", (), {"status_code": 200, "headers": {}, "json": lambda self: body})()


@pytest.fixture(autouse=True)
def no_key(monkeypatch):
    monkeypatch.setattr("indexer.rerank.read_key", lambda name: "test-key")


def generator(text="an answer"):
    client = FakeClient(text)
    return ApiGenerator(client=client), client


def test_nothing_to_answer_from_means_abstain_with_no_call():
    g, client = generator()
    assert g.generate_chat("q", [], []) == ABSTAIN
    assert client.sent == []


def test_earlier_turns_are_real_messages_and_the_last_one_holds_context_and_question():
    g, client = generator("The answer.")
    assert g.generate_chat("What is the false positive rate?", HISTORY, ["chunk one", "chunk two"]) == "The answer."
    messages = client.sent[0]["messages"]
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "user", "assistant", "user"]
    assert messages[0]["content"] == SYSTEM_PROMPT + CHAT_PROMPT
    assert messages[1]["content"] == "What is a Bloom filter?" and messages[4]["content"] == "No."
    last = messages[-1]["content"]
    assert "<CONTEXT>\nchunk one\n\n---\n\nchunk two\n</CONTEXT>" in last
    assert "<QUESTION>\nWhat is the false positive rate?\n</QUESTION>" in last and "USER_MESSAGE" not in last
    assert client.sent[0]["temperature"] == 0 and client.sent[0]["provider"]["data_collection"] == "deny"


def test_without_chunks_the_model_is_told_to_use_its_earlier_answers():
    g, client = generator()
    g.generate_chat("Say it shorter", HISTORY, [])
    assert "<CONTEXT>\n(none: answer from your earlier answers in this chat)\n</CONTEXT>" in client.sent[0]["messages"][-1]["content"]


def test_the_typed_message_is_added_only_when_it_differs_from_the_question():
    g, client = generator()
    g.generate_chat("What is X?", HISTORY, ["c"], user_message="What is X?  ")
    g.generate_chat("What is X?", HISTORY, ["c"], user_message="in French, what is it?")
    assert "USER_MESSAGE" not in client.sent[0]["messages"][-1]["content"]
    assert "<USER_MESSAGE>\nin French, what is it?\n</USER_MESSAGE>" in client.sent[1]["messages"][-1]["content"]


def test_labels_and_low_confidence_apply_only_when_there_are_chunks():
    g, client = generator()
    labels = [{"page": "A", "part": 1}]
    g.generate_chat("q", HISTORY, ["c"], labels=labels, confidence="low")
    g.generate_chat("q", HISTORY, [], labels=[], confidence="low")
    with_chunks, without = (c["messages"][0]["content"] for c in client.sent)
    assert LABELLED_PROMPT in with_chunks and LOW_CONFIDENCE_PROMPT in with_chunks
    assert LABELLED_PROMPT not in without and LOW_CONFIDENCE_PROMPT not in without
    assert "[Chunk 1 of 1 | page A, part 1]\nc" in client.sent[0]["messages"][-1]["content"]


def test_usage_is_counted_like_the_single_turn_call():
    g, _ = generator()
    g.generate_chat("q", HISTORY, ["c"])
    assert g.usage["requests"] == 1 and g.usage["prompt_tokens"] == 50 and g.last["provider"] == "ModelRun"
