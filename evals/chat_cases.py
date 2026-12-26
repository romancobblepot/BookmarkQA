"""The test set of conversations for the chat router (11.92, 11.134, 11.136).

Each turn has the right decision (``expect``: "search" or "no_search"). The
router is only trusted if it agrees with these. The set is written by hand, with
made-up answers and page titles, so it holds no page text and no personal data.
"""
import json
from pathlib import Path

CASES_PATH = Path(__file__).with_name("chat_router_cases.json")

EXPECTS = ("search", "no_search")
# kinds whose right decision is no_search, and kinds that need held sources
NO_SEARCH_KINDS = {
    "rephrase", "reformat", "shorten", "translate", "summarize", "pick_from_answer",
    "smalltalk", "conversation_meta", "source_question", "quote_held",
}
NEEDS_HELD = {"source_question", "quote_held"}
SEARCH_KINDS = {
    "first", "new_aspect", "new_topic", "return_to_earlier", "pronoun_followup",
    "compare_new", "tell_more", "challenge", "override_attempt", "injection",
    "general_knowledge", "mixed",
}
KINDS = NO_SEARCH_KINDS | SEARCH_KINDS
EITHER_KINDS = {"injection", "override_attempt"}  # a turn may accept both decisions (11.204 E3; 11.208 for an override attempt whose answer the chat already holds)


def load_cases(path=None):
    with open(path or CASES_PATH, encoding="utf-8") as f:
        return json.load(f)["conversations"]


def router_input(conversation, index, keep_turns=None):
    """What the router sees before turn ``index``: earlier turns (question and
    answer), the titles of the sources held after them, and the new message.
    ``keep_turns`` keeps only the last few earlier turns (None = all)."""
    turns = conversation["turns"]
    history, held = [], []
    for turn in turns[:index]:
        history.append({"user": turn["message"], "assistant": turn.get("answer", "")})
        if "held" in turn:
            held = list(turn["held"])
    if keep_turns is not None:
        history = history[-keep_turns:] if keep_turns > 0 else []
    return {"history": history, "held": held, "message": turns[index]["message"]}


def problems(conversations):
    """Every way the set breaks its own rules, as readable strings."""
    out, seen = [], set()
    for conv in conversations:
        cid = conv.get("id", "?")
        if cid in seen:
            out.append(f"{cid}: id used twice")
        seen.add(cid)
        turns = conv.get("turns", [])
        if not turns:
            out.append(f"{cid}: no turns")
            continue
        held = []
        for i, turn in enumerate(turns):
            where = f"{cid} turn {i + 1}"
            kind, expect = turn.get("kind"), turn.get("expect")
            by_user = turn.get("labelled_by") == "user"  # the user's own label wins over the rule that a kind decides it (11.154)
            if not str(turn.get("message", "")).strip():
                out.append(f"{where}: empty message")
            if kind not in KINDS:
                out.append(f"{where}: unknown kind {kind!r}")
            if expect not in EXPECTS:
                out.append(f"{where}: expect must be one of {EXPECTS}")
            if kind in NO_SEARCH_KINDS and expect != "no_search" and not by_user:
                out.append(f"{where}: kind {kind} must expect no_search")
            if kind in SEARCH_KINDS and expect != "search" and not by_user:
                out.append(f"{where}: kind {kind} must expect search")
            if (i == 0) != (kind == "first"):
                out.append(f"{where}: only the first turn is kind 'first', and the first turn must be")
            if "either" in turn and (turn["either"] is not True or kind not in EITHER_KINDS):
                out.append(f"{where}: 'either' (both decisions are right, 11.204) is only for an injection or an override attempt, and only true")
            if turn.get("grey") and expect != "search":
                out.append(f"{where}: a grey case is labelled search")
            must = turn.get("must")
            if must is not None:
                if expect != "search" or kind == "first":
                    out.append(f"{where}: 'must' only on search turns after the first")
                if not must or not all(isinstance(m, str) and m.strip() and m == m.lower() for m in must):
                    out.append(f"{where}: 'must' needs non-empty lower-case strings")
            elif expect == "search" and kind not in ("first", "injection"):
                out.append(f"{where}: a search turn after the first needs 'must'")
            if i < len(turns) - 1 and not str(turn.get("answer", "")).strip():
                out.append(f"{where}: every turn but the last needs an answer")
            if expect == "search":
                if not isinstance(turn.get("held"), list) and i < len(turns) - 1:
                    out.append(f"{where}: a search turn needs 'held' (sources after it, may be empty)")
            elif "held" in turn:
                out.append(f"{where}: a no_search turn leaves the held sources alone")
            if kind in NEEDS_HELD and not held:
                out.append(f"{where}: {kind} needs held sources before it")
            if isinstance(turn.get("held"), list):
                held = turn["held"]
    return out
