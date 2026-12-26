"""Scores the chat router against the test set of conversations (evals/chat_router_cases.json, 11.136, 11.137).

For every turn after the first (the first always searches, decided by code) the router is given the earlier turns with the reference answers,
the held page titles and the message. Scored: the decision (search / no_search), and for turns it sends to search whether the standalone
question holds the words the case requires (`must`; "a|b" = either). Sends only the made-up test text to OpenRouter.

Run: PYTHONPATH=src uv run python -m evals.eval_router [--runs 3] [--tag name]
Writes data/eval/router_results_<tag>.json (decisions, rewrites, latency, tokens, cost; no keys).
"""
import argparse
import collections
import json
import statistics
import time
from pathlib import Path

from evals.chat_cases import load_cases, router_input
from indexer.chat import Router
from indexer.config import CHAT_CONTEXT_TURNS

OUT_DIR = Path(__file__).resolve().parent.parent / "data" / "eval"


def must_passes(question: str, must: list[str]) -> bool:
    text = question.lower()
    return all(any(option in text for option in word.split("|")) for word in must)


def run_once(router: Router, cases: list[dict]) -> list[dict]:
    rows = []
    for conversation in cases:
        for index, turn in enumerate(conversation["turns"]):
            if index == 0:
                continue
            seen = router_input(conversation, index)
            started = time.perf_counter()
            decision = router.decide(seen["message"], seen["history"], seen["held"], keep_turns=CHAT_CONTEXT_TURNS)
            seconds = time.perf_counter() - started
            got = "search" if decision["search"] else "no_search"
            row = {"conversation": conversation["id"], "turn": index + 1, "kind": turn["kind"], "grey": bool(turn.get("grey")),
                   "expect": turn["expect"], "got": got, "decided_by": decision["decided_by"], "seconds": round(seconds, 3),
                   "question": decision["question"], "right": got == turn["expect"] or bool(turn.get("either")), "either": bool(turn.get("either"))}
            if turn.get("must") and decision["search"]:
                row["must_ok"] = must_passes(decision["question"], turn["must"])
            rows.append(row)
    return rows


def summarise(rows: list[dict]) -> dict:
    searched = [r for r in rows if r["expect"] == "search"]
    skipped = [r for r in rows if r["expect"] == "no_search"]
    rewrites = [r for r in rows if "must_ok" in r]
    seconds = sorted(r["seconds"] for r in rows)
    by_kind = collections.defaultdict(lambda: [0, 0])
    for r in rows:
        by_kind[r["kind"]][0] += r["right"]
        by_kind[r["kind"]][1] += 1
    return {
        "turns": len(rows), "right": sum(r["right"] for r in rows),
        "search_turns_right": [sum(r["right"] for r in searched), len(searched)],
        "no_search_turns_right": [sum(r["right"] for r in skipped), len(skipped)],
        "grey_right": [sum(r["right"] for r in rows if r["grey"]), sum(1 for r in rows if r["grey"])],
        "rewrites_ok": [sum(r["must_ok"] for r in rewrites), len(rewrites)],
        "fallbacks": sum(r["decided_by"] == "fallback" for r in rows),
        "seconds_median": round(statistics.median(seconds), 2), "seconds_p95": round(seconds[int(0.95 * (len(seconds) - 1))], 2),
        "by_kind": {k: v for k, v in sorted(by_kind.items())},
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--tag", default="")
    parser.add_argument("--cases", default=None, help="a test set other than the default (for example evals/chat_router_cases_a1.json)")
    args = parser.parse_args()
    cases, router, runs = load_cases(args.cases), Router(), []
    for number in range(1, args.runs + 1):
        rows = run_once(router, cases)
        summary = summarise(rows)
        runs.append({"summary": summary, "rows": rows})
        print(f"run {number}: decisions {summary['right']}/{summary['turns']}  search {summary['search_turns_right']}  no_search "
              f"{summary['no_search_turns_right']}  grey {summary['grey_right']}  rewrites {summary['rewrites_ok']}  fallbacks "
              f"{summary['fallbacks']}  median {summary['seconds_median']}s p95 {summary['seconds_p95']}s")
        for r in rows:
            if not r["right"] or r.get("must_ok") is False:
                print(f"   {'WRONG ' if not r['right'] else 'REWRITE'} {r['conversation']} t{r['turn']} [{r['kind']}] expected {r['expect']}, got {r['got']}"
                      f"{'' if not r['question'] else ' | ' + r['question']}")
    print("tokens and cost:", router.usage)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / f"router_results_{args.tag or time.strftime('%Y%m%d_%H%M%S')}.json"
    path.write_text(json.dumps({"model": router.name, "context_turns": CHAT_CONTEXT_TURNS, "usage": router.usage, "runs": runs}, indent=1))
    print("saved", path)


if __name__ == "__main__":
    main()
