"""Part B of the chat quality evals (crawler_architecture.md 11.153, 11.204, 11.205): whole conversations on real pages, through the real chat engine.

The conversations are those of the A1 set (evals/chat_router_cases_a1.json: a golden question, then a follow-up of one kind, some with a third turn). Each turn is
answered by the real `ChatEngine` (router, search of the TEST tenant's namespace on Pinecone, rerank, generator), with the chat's own earlier answers as the history;
nothing is scripted but the user's messages. The chat store is a local simulation of DynamoDB (moto); the response cache is off. The real tenant is refused.

Measured without a judge: the router's decision against the label; whether the chunks the answer used hold the golden's evidence (turn 1, and the follow-up
searches about the same golden: "as often as the original question"); abstention; no sources on a no-search turn; a page named in a no-search answer that was not
held; time to the first token and in all; the generator's and the router's cost.
Judged (Claude Haiku 5.5, DeepEval, as the existing evals): faithfulness of every answer against the chunks it used plus the chat's earlier answers; correctness
against the golden's ideal answer on the turns that ask the golden question as it is (the first turn and a "new topic" turn).

WHAT LEAVES THIS MACHINE: questions and chunk texts to OpenRouter (router, generator; `data_collection: deny`), the question to the embedding and rerank models,
and, to Anthropic (the judge): the message, the answer, the chunk texts and the chat's earlier answers (goldens-based, approved 2026-12-23), and for correctness the
golden's ideal answer. Nothing else. DeepEval telemetry is off.

Run:  PYTHONPATH=src:. uv run python -W ignore -m evals.eval_chat_b [--runs 3] [--limit N] [--workers 4] [--no-judge] [--tag name] [--dry-run]
Writes data/eval/chat_b_results_<tag>.json after every run (rows with answers and the chunk texts' addresses; no keys).
"""
import argparse
import json
import os
import re
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "YES")  # before deepeval is imported anywhere

from evals.chat_cases import load_cases
from indexer import chat_context

ROOT = Path(__file__).resolve().parent.parent
CASES = ROOT / "evals" / "chat_router_cases_a1.json"
GOLDENS = ROOT / "data" / "goldens" / "retriever_goldens.json"
OUT_DIR = ROOT / "data" / "eval"
TEST_TENANT, REAL_TENANT = "t_bbbbbbbbbbbbbbbb", "t_aaaaaaaaaaaaaaaa"


def squash(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.lower())


def golden_for(conversation: dict, index: int, goldens: dict[str, dict]) -> dict | None:
    """The golden a turn is about: the first golden for the first turn and every follow-up of it, the second for a "new topic" turn (its message is that golden's question
    as it is), and again the first for a return to the earlier subject. None when the conversation has no golden."""
    ids = conversation.get("from_goldens") or []
    if not ids:
        return None
    kind = conversation["turns"][index].get("kind")
    return goldens[ids[1]] if kind == "new_topic" and len(ids) > 1 else goldens[ids[0]]


def asks_golden_as_it_is(conversation: dict, index: int, goldens: dict[str, dict]) -> bool:
    """True for the turns whose message is the golden's own question (the first turn and a new topic): only there is the golden's ideal answer the right comparison."""
    golden = golden_for(conversation, index, goldens)
    return golden is not None and conversation["turns"][index]["message"].strip() == golden["query"].strip()


def evidence_hit(golden: dict, chunk_texts: list[str]) -> bool:
    """True when every evidence quote of the golden (or of one of its `alternatives` groups) is in the chunks together (as eval_retriever.answered does)."""
    text = squash(" ".join(chunk_texts))
    groups = [golden["evidence"]] + list(golden.get("alternatives", []))
    return any(all(squash(quote) in text for quote in group) for group in groups)


def named_unheld(answer: str, known_titles: set[str], held_titles: set[str]) -> list[str]:
    """Titles of pages of the tenant that the answer names although the chat does not hold them (a title is the part after "category | ", at least 12 characters)."""
    held = {squash(t.split("|", 1)[-1]) for t in held_titles}
    text = answer.lower()
    found = []
    for title in sorted(known_titles):
        name = title.split("|", 1)[-1].strip()
        if len(name) >= 12 and name.lower() in text and squash(name) not in held:
            found.append(title)
    return found


def faithfulness_context(chunk_texts: list[str], earlier_answers: list[str]) -> list[str]:
    """What a claim may rest on: the chunks the answer used and the chat's own earlier answers (11.153)."""
    return list(chunk_texts) + [f"Earlier answer in this chat: {a}" for a in earlier_answers]


def mean(values: list[float]) -> float | None:
    return round(statistics.mean(values), 3) if values else None


def summarise(rows: list[dict]) -> dict:
    decided = [r for r in rows if r["turn"] > 1]
    searches = [r for r in rows if r["searched"] and r.get("evidence_hit") is not None]
    firsts, follow = [r for r in searches if r["turn"] == 1], [r for r in searches if r["turn"] > 1]
    nosearch = [r for r in rows if not r["searched"]]
    faith = [r["faithfulness"] for r in rows if isinstance(r.get("faithfulness"), (int, float))]
    correct = [r["correctness"] for r in rows if isinstance(r.get("correctness"), (int, float))]
    first_token = sorted(r["first_token_s"] for r in rows if r.get("first_token_s") is not None)
    return {
        "turns": len(rows), "conversations": len({r["conversation"] for r in rows}),
        "router_right": [sum(r["right"] for r in decided), len(decided)],
        "evidence_first_turn": [sum(r["evidence_hit"] for r in firsts), len(firsts)],
        "evidence_follow_up_searches": [sum(r["evidence_hit"] for r in follow), len(follow)],
        "abstained_on_golden_turns": [sum(r["abstained"] for r in rows if r.get("golden_turn")), sum(1 for r in rows if r.get("golden_turn"))],
        "no_search_turns": len(nosearch), "no_search_with_sources": sum(bool(r["sources"]) for r in nosearch),
        "unheld_pages_named": sum(bool(r["unheld_named"]) for r in nosearch),
        "faithfulness_mean": mean(faith), "faithfulness_below_0.7": sum(f < 0.7 for f in faith), "faithfulness_judged": len(faith),
        "faithfulness_no_search_mean": mean([r["faithfulness"] for r in nosearch if isinstance(r.get("faithfulness"), (int, float))]),
        "correctness_mean": mean(correct), "correctness_below_0.7": sum(c < 0.7 for c in correct), "correctness_judged": len(correct),
        "first_token_median_s": round(statistics.median(first_token), 2) if first_token else None,
        "first_token_p95_s": round(first_token[int(0.95 * (len(first_token) - 1))], 2) if first_token else None,
        "seconds_total_median": round(statistics.median(r["seconds"] for r in rows), 2) if rows else None,
    }


def make_engine():
    """A chat engine over the real pipeline (embedding, Pinecone, rerank, generator), the real router, a simulated DynamoDB and no response cache."""
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        os.environ[name] = "testing"  # moto only: no AWS call is made
    os.environ["AWS_DEFAULT_REGION"] = "us-east-1"
    import boto3
    import moto

    from indexer.chat import Router
    from indexer.chat_service import ChatEngine
    from indexer.chat_store import TABLE_SPEC, ChatStore
    from indexer.service import Pipeline

    mock = moto.mock_aws()
    mock.start()
    client = boto3.client("dynamodb", region_name="us-east-1")
    client.create_table(TableName="bookmark-chats", **TABLE_SPEC)
    pipeline = Pipeline()
    pipeline.cache = None
    store = ChatStore(client, "bookmark-chats", max_active=1000)
    return ChatEngine(store, pipeline, Router(client=pipeline.client)), pipeline, mock


def tenant_titles(pipeline) -> set[str]:
    """The titles of every page of the test tenant (the first chunk of each)."""
    index = pipeline.index.for_namespace(TEST_TENANT)
    dimension = index.describe()["schema"]["fields"]["embedding"]["dimension"]
    found = index.search({"type": "dense_vector", "fields": ["embedding"], "values": [1.0] + [0.0] * (dimension - 1)}, 10000, ["title"], filter={"chunk_index": {"$eq": 0}})
    return {m["title"] for m in found if m.get("title")}


def run_conversation(engine, conversation: dict, goldens: dict[str, dict], titles: set[str]) -> list[dict]:
    """The conversation through the engine, turn by turn; one row per turn (decisions, answers, the chunks used, timings)."""
    session, rows = None, []
    for index, turn in enumerate(conversation["turns"]):
        started, first_token, done = time.perf_counter(), None, None
        for event, data in engine.run(engine.open(TEST_TENANT, session, turn["message"])):
            if event == "delta" and first_token is None:
                first_token = time.perf_counter() - started
            elif event == "done":
                done = data
            elif event == "error":
                raise RuntimeError(f"{conversation['id']} turn {index + 1}: {data}")
        session = done["session_id"]
        rows.append({"conversation": conversation["id"], "turn": index + 1, "kind": turn["kind"], "message": turn["message"], "expect": turn["expect"],
                     "either": bool(turn.get("either")), "searched": done["searched"], "answer": done["answer"], "sources": done["sources"],
                     "confidence": done.get("confidence"), "first_token_s": round(first_token, 3) if first_token is not None else None,
                     "seconds": round(time.perf_counter() - started, 3)})
    stored = engine.store.recent_turns(TEST_TENANT, session, limit=20)
    for index, (row, item) in enumerate(zip(rows, stored)):
        before = chat_context.held(stored[:index])
        used = item["chunk_ids"] if item["searched"] and not item["abstained"] else before["ids"]
        hits, _missing = chat_context.fetch_held(engine.pipeline.index, TEST_TENANT, used)
        texts = [h["text"] for h in hits]
        golden = golden_for(conversation, index, goldens)
        row.update({"standalone_question": item["standalone_question"], "abstained": item["abstained"], "chunk_ids": used, "pages": sorted({h["url"] for h in hits}),
                    "context": texts, "earlier_answers": [r["answer"] for r in rows[:index]], "golden": golden["id"] if golden else None,
                    "golden_turn": asks_golden_as_it_is(conversation, index, goldens),
                    "right": index == 0 or row["searched"] == (row["expect"] == "search") or row["either"],
                    "evidence_hit": evidence_hit(golden, texts) if golden and row["searched"] and not item["abstained"] else None,
                    "unheld_named": [] if row["searched"] else named_unheld(row["answer"], titles, set(before["titles"]))})
    engine.store.delete_session(TEST_TENANT, session)
    return rows


def judge_rows(rows: list[dict], goldens: dict[str, dict], judge: str, workers: int) -> None:
    from evals.eval_generation import judge_correctness, judge_faithfulness
    from evals.eval_judged import load_keys_from_env_file

    load_keys_from_env_file()

    def one(row: dict) -> None:
        if row["abstained"] or not row["context"]:
            return  # the abstention sentence holds no claim; nothing was held to judge against
        case = {"input": row["message"], "context": faithfulness_context(row["context"], row["earlier_answers"])}
        try:
            row["faithfulness"], row["faithfulness_reason"] = judge_faithfulness(case, row["answer"], judge)
            if row["golden_turn"] and row["searched"]:
                row["correctness"], row["correctness_reason"] = judge_correctness({"input": row["message"], "expected": goldens[row["golden"]]["ideal_answer"]}, row["answer"], judge)
        except Exception as error:  # recorded, not counted
            row["judge_error"] = f"{type(error).__name__}: {error}"[:300]

    with ThreadPoolExecutor(workers) as pool:
        list(pool.map(one, rows))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--limit", type=int, help="the first N conversations only (a cheap smoke test)")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--no-judge", action="store_true")
    parser.add_argument("--judge-model", default=None)
    parser.add_argument("--tag", default="")
    parser.add_argument("--dry-run", action="store_true", help="count the conversations and turns, call nothing")
    args = parser.parse_args()
    if TEST_TENANT == REAL_TENANT:
        sys.exit("the test tenant must not be the real one")
    conversations = load_cases(CASES)[: args.limit]
    goldens = {g["id"]: g for g in json.loads(GOLDENS.read_text(encoding="utf-8"))}
    turns = sum(len(c["turns"]) for c in conversations)
    print(f"{len(conversations)} conversations, {turns} turns per run, {args.runs} runs")
    if args.dry_run:
        return
    from evals.eval_judged import JUDGE_MODEL

    judge = args.judge_model or JUDGE_MODEL
    engine, pipeline, mock = make_engine()
    titles = tenant_titles(pipeline)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / f"chat_b_results_{args.tag or time.strftime('%Y%m%d_%H%M%S')}.json"
    runs, lock = [], threading.Lock()
    try:
        for number in range(1, args.runs + 1):
            rows, errors = [], []

            def one(conversation: dict) -> None:
                try:
                    done = run_conversation(engine, conversation, goldens, titles)
                except Exception as error:
                    with lock:
                        errors.append(f"{conversation['id']}: {type(error).__name__}: {str(error)[:200]}")
                    return
                with lock:
                    rows.extend(done)

            with ThreadPoolExecutor(args.workers) as pool:
                list(pool.map(one, conversations))
            rows.sort(key=lambda r: (r["conversation"], r["turn"]))
            if not args.no_judge:
                judge_rows(rows, goldens, judge, args.workers)
            summary = summarise(rows)
            runs.append({"summary": summary, "errors": errors, "rows": rows})
            print(f"run {number}: {json.dumps(summary)}")
            for error in errors:
                print("   ERROR", error)
            path.write_text(json.dumps({"judge": judge, "generator_usage": pipeline.generator.usage, "router_usage": engine.router.usage, "runs": runs}, indent=1, ensure_ascii=False),
                            encoding="utf-8")
    finally:
        mock.stop()
    print("generator usage:", pipeline.generator.usage, "| router usage:", engine.router.usage)
    print("saved", path)


if __name__ == "__main__":
    main()
