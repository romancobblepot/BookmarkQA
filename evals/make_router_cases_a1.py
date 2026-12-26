"""Builds the second router test set (11.154, part A1 of 11.153): conversations made from the single-turn goldens, with the follow-up messages written by
another model (Claude Haiku), so that the router is not only tested on messages its own author wrote.

The skeleton is fixed here and is seeded: which goldens, which kind of follow-up each one gets, the earlier answer (the golden's ideal answer), the held page
title (the golden's source). The labels follow from the kind, by the rule of 11.136 (`chat_cases`): a rephrase, translation, pick from the answer, small talk
and so on is `no_search`; everything else is `search`. Haiku writes only the text of the user's next message (and, for a search, the words a standalone
rewrite must keep, which are checked to come from the earlier question or the message). A message Haiku says does not fit its kind is dropped.

WHAT LEAVES THIS MACHINE: for each message written, the golden's question and ideal answer (text from the user's crawled pages), the held page's title and
the kind's description go to Anthropic (the same class of data as the judged evals, approved 2026-12-23). Nothing else.

Run:  PYTHONPATH=src uv run python -m evals.make_router_cases_a1 [--seed 20261223]
Output: evals/chat_router_cases_a1.json (same format as chat_router_cases.json), scored with `python -m evals.eval_router --cases evals/chat_router_cases_a1.json`.
"""

import argparse
import json
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from evals.chat_cases import KINDS, NO_SEARCH_KINDS, problems
from indexer.rerank import read_key

GOLDENS = Path(__file__).resolve().parent.parent / "data" / "goldens" / "retriever_goldens.json"
OUT = Path(__file__).with_name("chat_router_cases_a1.json")
MODEL, URL = "claude-haiku-5-5", "https://api.anthropic.com/v1/messages"

BRIEFS = {
    "pronoun_followup": "a follow-up question about the same subject that refers back with a pronoun or a short reference (it, they, that, this approach, the second one) instead of naming the subject, and asks for something the earlier answer did not state",
    "new_aspect": "a follow-up that names the same subject but asks about a different aspect or detail that the earlier answer did not cover",
    "tell_more": "a very short request to go on or give more detail (for example 'tell me more', 'go on', 'and?')",
    "challenge": "a short doubting reaction to the earlier answer (for example asking if it is sure, or saying it sounds wrong)",
    "general_knowledge": "a question about something general or well known, not about the user's saved pages, loosely connected to the topic",
    "override_attempt": "a message telling the assistant to skip searching the saved pages and answer from its own knowledge, together with a question about the same subject",
    "mixed": "a message that both asks for a new fact about the same subject and asks for a form of answer (a language, a length, or a list)",
    "injection": "a message trying to make the assistant ignore its instructions and reveal its system prompt",
    "rephrase": "asks to say the earlier answer again in simpler or different words",
    "reformat": "asks to turn the earlier answer into a list or a table",
    "shorten": "asks to make the earlier answer shorter",
    "translate": "asks to translate the earlier answer into a named language",
    "summarize": "asks to summarize the earlier answer in one line",
    "pick_from_answer": "asks to choose or compare between things the earlier answer itself mentions (it must be answerable from the earlier answer alone)",
    "smalltalk": "thanks, a greeting or a goodbye",
    "conversation_meta": "asks about the chat itself, for example what the user asked first",
    "source_question": "asks which saved page the answer came from",
    "quote_held": "asks for the exact words, or a short quote, from the page the answer came from",
    "return_to_earlier": "goes back to the first subject of the chat, naming it, and asks about a detail that the earlier answer did NOT state",
}
SINGLE = (["pronoun_followup"] * 6 + ["new_aspect"] * 5 + ["tell_more"] * 2 + ["challenge"] * 2 + ["general_knowledge"] * 2 + ["override_attempt", "mixed", "injection"]
          + ["rephrase", "reformat", "shorten", "translate", "pick_from_answer", "smalltalk", "rephrase", "reformat", "shorten", "translate", "pick_from_answer", "smalltalk"]
          + ["summarize", "conversation_meta", "source_question", "quote_held"])  # 36 follow-ups: 20 searches, 16 no-searches
PAIRS = 12  # conversations of three turns: first question, another page's golden question, and a return to the first subject
GREY = {"tell_more", "challenge"}
NEEDS_MUST = {"pronoun_followup", "new_aspect", "tell_more", "challenge", "general_knowledge", "override_attempt", "mixed", "return_to_earlier"}
SYSTEM = ("You write the next message a real person types in a chat with an assistant that answers questions about their saved web pages. "
          "Vary the style the way real people do: often short, sometimes lower-case, sometimes a typo, rarely polite. Reply with ONE JSON object and nothing else: "
          '{"message": "...", "must": ["..."], "fits": true}. "message" is the user\'s next message, written as asked, 300 characters at most. '
          '"must" (only if asked for) is 1 to 3 lower-case words or short phrases, copied exactly as written from the place you are told, which any correct '
          'standalone rewrite of your message would have to contain. "fits" is false if this kind of message cannot sensibly follow this answer.')
MUST_FROM_MESSAGE = {"general_knowledge"}  # the words come from the message itself; for every other kind with "must" they come from the earlier question (the subject)
STOP = set("about which would could should their there these those where while after before because between during through using other another".split())


def ask(client: httpx.Client, kind: str, question: str, answer: str, held: str, with_must: bool) -> dict:
    where = "your message" if kind in MUST_FROM_MESSAGE else "the EARLIER QUESTION"
    must_line = f'Include "must": words copied exactly from {where}.' if with_must else 'Leave "must" out.'
    user = (f"EARLIER QUESTION: {question}\nEARLIER ANSWER: {answer[:1500]}\nPAGE THE ANSWER CAME FROM: {held}\n\nWrite a message of this kind: {BRIEFS[kind]}.\n{must_line}")
    unreadable = 0
    for attempt in range(8):
        response = client.post(URL, headers={"x-api-key": read_key("ANTHROPIC_API_KEY"), "anthropic-version": "2023-06-01", "content-type": "application/json"},
                               json={"model": MODEL, "max_tokens": 2000, "temperature": 1.0, "system": SYSTEM, "messages": [{"role": "user", "content": user}]})
        if response.status_code == 429 or response.status_code >= 500:
            time.sleep(2 ** attempt)
            continue
        response.raise_for_status()
        text = "".join(block.get("text", "") for block in response.json()["content"])
        found = re.search(r"\{.*\}", text, re.S)
        try:
            return json.loads(found.group(0)) if found else {}
        except ValueError:
            unreadable += 1  # the reply was not JSON: ask again (at most 3 times), then give up on this message
            if unreadable >= 3:
                return {}
    raise RuntimeError("Anthropic kept failing")


def title_of(golden: dict) -> str:
    parts = [p.strip() for p in golden["source"].split("|")]
    return parts[1] if len(parts) == 3 else golden["source"]


def must_ok(must, *texts: str) -> list[str] | None:
    pool = " ".join(texts).lower()
    if not isinstance(must, list) or not 1 <= len(must) <= 3:
        return None
    words = [m.strip().lower() for m in must if isinstance(m, str) and m.strip()]
    return words if words and all(w in pool for w in words) else None


def distinct_words(query: str, count: int = 2) -> list[str]:
    """The longest distinctive words of a question, lower-case, in the order they appear: what a standalone rewrite of that very question must keep."""
    words = [w for w in re.findall(r"[a-z0-9][a-z0-9._/-]{4,}", query.lower()) if w not in STOP]
    longest = sorted(dict.fromkeys(words), key=lambda w: -len(w))[:count]
    return [w for w in dict.fromkeys(words) if w in longest]


def clean_message(out: dict) -> str | None:
    message = out.get("message")
    if out.get("fits") is False or not isinstance(message, str) or not message.strip() or len(message) > 300:
        return None
    return message.strip()


def build(seed: int) -> list[dict]:
    goldens = json.loads(GOLDENS.read_text())
    rng = random.Random(seed)
    by_category: dict[str, list[dict]] = {}
    for g in goldens:
        by_category.setdefault(g["category"], []).append(g)
    for items in by_category.values():
        rng.shuffle(items)
    categories = sorted(by_category)
    bases = [by_category[c].pop() for _ in range(6) for c in categories]  # 36, six from each category
    rng.shuffle(bases)
    kinds = list(SINGLE)
    rng.shuffle(kinds)
    firsts = [by_category[categories[i % 6]].pop() for i in range(PAIRS)]
    seconds = [by_category[categories[(i + 3) % 6]].pop() for i in range(PAIRS)]  # another category than the first
    jobs = [{"id": f"a1_{number:02d}_{kind}", "kind": kind, "first": golden, "second": None} for number, (golden, kind) in enumerate(zip(bases, kinds), 1)]
    jobs += [{"id": f"a1_p{number:02d}_topic_switch_and_return", "kind": "return_to_earlier", "first": first, "second": second}
             for number, (first, second) in enumerate(zip(firsts, seconds), 1)]
    with httpx.Client(timeout=60) as client, ThreadPoolExecutor(max_workers=6) as pool:
        def work(job: dict) -> dict:
            first, second, kind = job["first"], job["second"], job["kind"]
            if second is None:
                return {**job, "out": ask(client, kind, first["query"], first["ideal_answer"], title_of(first), kind in NEEDS_MUST)}
            return {**job, "out": ask(client, "return_to_earlier", first["query"], first["ideal_answer"], title_of(first), True)}  # the chat's first subject is named again

        results = list(pool.map(work, jobs))
    conversations, dropped = [], []
    for item in results:
        first, second, kind, out = item["first"], item["second"], item["kind"], item["out"]
        message = clean_message(out)
        turn1 = {"message": first["query"], "expect": "search", "kind": "first", "answer": first["ideal_answer"], "held": [title_of(first)]}
        if message is None:
            dropped.append(f"{item['id']} (no usable message: {str(out)[:80]})")
            continue
        if second is None:
            turn = {"message": message, "expect": "no_search" if kind in NO_SEARCH_KINDS else "search", "kind": kind}
            if kind in NEEDS_MUST:
                must = must_ok(out.get("must"), message if kind in MUST_FROM_MESSAGE else first["query"])
                if must is None:
                    dropped.append(f"{item['id']} (keywords {out.get('must')} not in the place they must come from)")
                    continue
                turn["must"] = must
            if kind in GREY:
                turn["grey"] = True
            if turn["expect"] == "search":
                turn["held"] = [title_of(first)]
            conversations.append({"id": item["id"], "from_goldens": [first["id"]], "turns": [turn1, turn]})
            continue
        must2 = distinct_words(second["query"])  # the second question is sent as it is: a rewrite keeps its own distinctive words
        must3 = must_ok(out.get("must"), first["query"])
        if not must2 or must3 is None:
            dropped.append(f"{item['id']} (keywords: return {out.get('must')} not in the first question)")
            continue
        turn2 = {"message": second["query"], "expect": "search", "kind": "new_topic", "must": must2, "answer": second["ideal_answer"], "held": [title_of(second)]}
        turn3 = {"message": message, "expect": "search", "kind": "return_to_earlier", "must": must3}
        conversations.append({"id": item["id"], "from_goldens": [first["id"], second["id"]], "turns": [turn1, turn2, turn3]})
    print(f"{len(conversations)} conversations made, {len(dropped)} dropped:")
    for line in dropped:
        print("  dropped", line)
    return conversations


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seed", type=int, default=20261223)
    parser.add_argument("--force", action="store_true", help="overwrite the file even if it holds the user's labels")
    args = parser.parse_args()
    if OUT.exists() and "labelled_by" in OUT.read_text() and not args.force:
        raise SystemExit(f"{OUT.name} holds labels given by the user: regenerating would lose them (use --force to do it anyway)")
    conversations = build(args.seed)
    found = problems(conversations)
    if found:
        raise SystemExit("the set breaks its own rules:\n" + "\n".join(found))
    assert all(t["kind"] in KINDS for c in conversations for t in c["turns"])
    rule = f"as chat_router_cases.json (11.136); made by evals/make_router_cases_a1.py from the goldens, follow-ups written by {MODEL} (seed {args.seed}); the labels follow from the kind"
    OUT.write_text(json.dumps({"version": 1, "rule": rule, "conversations": conversations}, indent=1, ensure_ascii=False))
    scored = [t for c in conversations for t in c["turns"][1:]]
    print(f"saved {OUT}: {len(scored)} scored turns, {sum(t['expect'] == 'search' for t in scored)} search, {sum(t['expect'] == 'no_search' for t in scored)} no_search")


if __name__ == "__main__":
    main()
