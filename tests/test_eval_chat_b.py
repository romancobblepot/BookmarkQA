"""The pure parts of the Part B runner (evals/eval_chat_b.py, 11.205): which golden a turn is about, the evidence check, the page-name check, the summary."""
from evals import eval_chat_b as b

GOLDENS = {
    "g1": {"id": "g1", "query": "What is x?", "evidence": ["X is a Y.", "It has two parts."], "ideal_answer": "x is a y"},
    "g2": {"id": "g2", "query": "What is z?", "evidence": ["Z is a W."], "alternatives": [["Z means W."]], "ideal_answer": "z is a w"},
}
CONVERSATION = {"id": "c", "from_goldens": ["g1", "g2"], "turns": [
    {"message": "What is x?", "kind": "first", "expect": "search"},
    {"message": "and it?", "kind": "pronoun_followup", "expect": "search"},
    {"message": "What is z?", "kind": "new_topic", "expect": "search"},
    {"message": "back to the first thing, what else?", "kind": "return_to_earlier", "expect": "search"}]}


def test_a_turn_is_about_the_first_golden_except_a_new_topic_which_is_the_second():
    assert [b.golden_for(CONVERSATION, i, GOLDENS)["id"] for i in range(4)] == ["g1", "g1", "g2", "g1"]
    assert b.golden_for({"id": "c", "turns": CONVERSATION["turns"]}, 0, GOLDENS) is None


def test_only_the_turns_that_ask_the_golden_question_as_it_is_get_the_ideal_answer():
    assert [b.asks_golden_as_it_is(CONVERSATION, i, GOLDENS) for i in range(4)] == [True, False, True, False]


def test_the_evidence_is_found_in_the_chunks_together_ignoring_case_and_punctuation_or_by_an_alternative_group():
    assert b.evidence_hit(GOLDENS["g1"], ["x is a y", "IT HAS: two parts"])
    assert not b.evidence_hit(GOLDENS["g1"], ["x is a y"])  # one quote is missing
    assert b.evidence_hit(GOLDENS["g2"], ["...Z means W..."])  # the alternative group
    assert not b.evidence_hit(GOLDENS["g2"], [])


def test_a_page_named_in_an_answer_that_the_chat_does_not_hold_is_found():
    known = {"Docs | 10 minutes to pandas", "Articles | Loop Engineering", "Docs | short"}
    answer = "As described in 10 Minutes to pandas, and also in Loop Engineering."
    assert b.named_unheld(answer, known, {"Articles | Loop Engineering"}) == ["Docs | 10 minutes to pandas"]
    assert b.named_unheld(answer, known, {"Articles | Loop Engineering", "Docs | 10 minutes to pandas"}) == []
    assert b.named_unheld("it is short", known, set()) == []  # too short a title to count


def test_a_claim_may_rest_on_the_chunks_and_on_the_chats_earlier_answers():
    assert b.faithfulness_context(["chunk"], ["first answer"]) == ["chunk", "Earlier answer in this chat: first answer"]


def row(turn, searched, **extra):
    return {"conversation": "c", "turn": turn, "searched": searched, "right": True, "abstained": False, "sources": ["s"] if searched else [], "unheld_named": [], "seconds": 1.0,
            "first_token_s": 0.5, "golden_turn": turn == 1, **extra}


def test_the_summary_counts_each_measure_separately():
    rows = [row(1, True, evidence_hit=True, faithfulness=1.0, correctness=0.9),
            row(2, True, evidence_hit=False, faithfulness=0.5),
            row(3, False, right=False, faithfulness=0.8, unheld_named=["T"]),
            row(4, False, sources=["leak"])]
    summary = b.summarise(rows)
    assert summary["router_right"] == [2, 3]
    assert summary["evidence_first_turn"] == [1, 1] and summary["evidence_follow_up_searches"] == [0, 1]
    assert summary["no_search_turns"] == 2 and summary["no_search_with_sources"] == 1 and summary["unheld_pages_named"] == 1
    assert summary["faithfulness_mean"] == 0.767 and summary["faithfulness_below_0.7"] == 1 and summary["faithfulness_judged"] == 3
    assert summary["correctness_judged"] == 1 and summary["abstained_on_golden_turns"] == [0, 1]
