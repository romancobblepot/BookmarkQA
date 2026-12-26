"""Judged generation evals: DeepEval Faithfulness and a GEval Correctness, on the main (180) and mini (86) goldens.

  faithfulness  the generator answers each question from the golden's `ideal_context` (the right passages, so retrieval cannot be
                the cause of a bad answer); the judge extracts the answer's claims and checks them against that context.
                Goldens: faithfulness_dataset.json. Tests the generator alone.
  correctness   the whole pipeline answers each question (hybrid search, rerank, generator); the judge compares the answer with the
                golden's `ideal_answer` and scores only whether its claims are true (omissions are not penalised). The scoring steps
                and rubric are the reference project's (`rag_eval_project/evals/eval_application.py`).
                Goldens: correctness_goldens.json. Tests the pipeline.
  faithfulness_saved  the faithfulness of the pipeline's own answers: the answers a correctness run saved are judged against the chunks that
                run retrieved for them (nothing is generated or retrieved again; only the judge is called). Select the run with the same
                --order, --format and --run as the correctness eval.

WHAT LEAVES THIS MACHINE: the question and chunk texts go to the generator (OpenRouter); then the question, the answer, the context
(or the ideal answer) go to the judge (Anthropic for the default `claude-haiku-5-5`). For correctness the search also sends the
question and candidate chunk texts to the embedding and rerank models. Nothing else. DeepEval telemetry is off and
`deepeval.evaluate()` is not used.

Results are saved after every case in data/eval/generation_<metric>.json (one file per metric, so the two metrics can run as two
processes at once). A case holds the answer and the context it was judged on, so a case that failed at the judge is retried without
paying for the generator (and the retrieval) again. A case is keyed by judge, setting label and golden id.

Run: PYTHONPATH=src uv run python -W ignore -m evals.eval_generation --metric faithfulness|correctness [--set main|mini|both]
     [--per-category 2] [--dry-run]
"""

import argparse
import json
import os
import statistics
import sys
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "YES")  # before deepeval is imported anywhere

from indexer import rerank
from indexer.config import (CONTEXT_FORMAT, CONTEXT_ORDER, EMBEDDING_MODEL, GENERATE_MODEL, GENERATE_REASONING, RERANK_MODEL, RERANK_TIE_GAP, ROOT,
                            RRF_K_BM25, RRF_K_FINAL, RRF_K_VECTOR, STRATEGIES)
from indexer.embed import make_embedder
from evals.eval_judged import JUDGE_MODEL, THRESHOLD, key_name, load_keys_from_env_file, make_judge, pick
from indexer.generate import ABSTAIN, chunk_labels, make_generator
from indexer.rag import order_context

SETS = {"main": ROOT / "data" / "goldens", "mini": ROOT / "data" / "goldens_mini"}
FILES = {"faithfulness": "faithfulness_dataset.json", "correctness": "correctness_goldens.json"}
RESULTS = {metric: ROOT / "data" / "eval" / f"generation_{metric}.json" for metric in [*FILES, "faithfulness_saved"]}

CORRECTNESS_STEPS = [
    "Compare only the factual claims in the actual output against the expected output.",
    "A claim is wrong only if it CONTRADICTS the expected output or is factually false. Judge truth, not completeness.",
    "A factually accurate answer must score at least 0.9 even if it is shorter or covers fewer points than the expected output.",
    "Do NOT deduct for brevity, missing elaboration, or omitted points --- omissions are not errors here.",
    "Additional correct information must NEVER lower the score.",
]


def load_items(metric: str, which: str) -> list[dict]:
    """The goldens of one set in one shape: id, set, category, input (the question) and, for faithfulness, `context` (the ideal
    context passages) or, for correctness, `expected` (the ideal answer)."""
    items = []
    for golden in json.loads((SETS[which] / FILES[metric]).read_text(encoding="utf-8")):
        base = {"id": golden["id"], "set": which, "category": golden["category"]}
        if metric == "faithfulness":
            items.append({**base, "input": golden["query"], "context": golden["ideal_context"]})
        else:
            items.append({**base, "input": golden["question"], "expected": golden["ideal_answer"], "evidence": golden["evidence"]})
    return items


def make_label(metric: str, generator: str, rerank_model: str = RERANK_MODEL, k: int = 5, k_vector: int = RRF_K_VECTOR,
               k_bm25: int = RRF_K_BM25, pool: int = RRF_K_FINAL, embedding_model: str = EMBEDDING_MODEL,
               context: str = "retrieved", order: str = "rank", tie_gap: float = RERANK_TIE_GAP,
               context_format: str = "plain", run: int = 1) -> str:
    """The setting a case is saved under, so a score is never reused for another setting. Faithfulness depends only on the
    generator; correctness also on the search (embedding model, reranker, candidate and cut sizes), unless `context` is "golden":
    then the generator is given the golden's evidence passages and no search runs, so only the generator counts."""
    think = "-reasoning" if GENERATE_REASONING else ""
    if metric == "faithfulness":
        return f"gen-{generator}{think}"
    if context == "golden":
        return f"goldctx-{generator}{think}"
    # chunks given in page order (11.60), in rank order with near-ties in page order (11.61); without a suffix: by reranker score (11.56)
    after = {"page": "-pageorder", "ties": f"-tieorder{tie_gap}"}.get(order, "")
    return f"rag-{generator}{think}-{embedding_model}-{rerank_model}-k{k}-{k_vector}-{k_bm25}-p{pool}{after}{'-labelled' if context_format == 'labelled' else ''}{f'-run{run}' if run > 1 else ''}"  # -labelled: header lines (11.62); -runN: repeat N (11.63)


def case_key(judge: str, label: str, golden_id: str) -> str:
    return f"{judge}|{label}|{golden_id}"


def judge_faithfulness(case: dict, answer: str, judge: str) -> tuple[float, str]:
    from deepeval.metrics import FaithfulnessMetric
    from deepeval.test_case import LLMTestCase

    test_case = LLMTestCase(input=case["input"], actual_output=answer, retrieval_context=case["context"])
    metric = FaithfulnessMetric(threshold=THRESHOLD, model=make_judge(judge), include_reason=True, async_mode=False)
    metric.measure(test_case)
    return metric.score, metric.reason


def judge_correctness(case: dict, answer: str, judge: str) -> tuple[float, str]:
    from deepeval.metrics import GEval
    from deepeval.metrics.g_eval import Rubric
    from deepeval.test_case import LLMTestCase, LLMTestCaseParams

    test_case = LLMTestCase(input=case["input"], actual_output=answer, expected_output=case["expected"])
    metric = GEval(
        name="Correctness", evaluation_steps=CORRECTNESS_STEPS,
        rubric=[Rubric(score_range=(9, 10), expected_outcome="All stated claims are factually correct and consistent. No contradictions. Brevity is fine."),
                Rubric(score_range=(5, 8), expected_outcome="Mostly correct but one minor inaccuracy."),
                Rubric(score_range=(0, 4), expected_outcome="Contains a clear factual error or a claim that contradicts the expected output.")],
        evaluation_params=[LLMTestCaseParams.INPUT, LLMTestCaseParams.ACTUAL_OUTPUT, LLMTestCaseParams.EXPECTED_OUTPUT],
        threshold=THRESHOLD, model=make_judge(judge), strict_mode=False, async_mode=False)
    metric.measure(test_case)
    return metric.score, metric.reason


def run_case(case: dict, metric: str, judge: str, generator_spec: str) -> dict:
    """Generate the answer (unless the case already has one), then judge it. Runs in a worker thread. A judge failure is returned as
    a record with the answer and an `error`, so the retry does not generate again; a generator failure is raised."""
    out = {key: case[key] for key in ("id", "set", "category", "label")}
    out["judge"] = judge
    answer, gen = case.get("answer"), case.get("gen")
    if answer is None:
        generator = make_generator(generator_spec)
        answer, gen = generator.generate(case["input"], case["context"], case.get("labels")), generator.last
    out.update({"answer": answer, "gen": gen, "context": case["context"], "sources": case.get("sources", []),
                "rerank_scores": case.get("rerank_scores"), "chunk_indexes": case.get("chunk_indexes"), "labels": case.get("labels")})
    try:
        out["score"], out["reason"] = (judge_faithfulness if metric == "faithfulness" else judge_correctness)(case, answer, judge)
    except Exception as error:  # recorded and retried on the next run, not counted in the means
        out["error"] = f"{type(error).__name__}: {error}"[:300]
    return out


def summarize(results: list[dict]) -> dict:
    """Mean score, the share of cases at or above the threshold, and the number of errors."""
    ok = [r for r in results if "error" not in r and r.get("score") is not None]
    if not ok:
        return {"cases": 0, "errors": len(results)}
    return {"cases": len(ok), "errors": len(results) - len(ok), "mean": statistics.mean(r["score"] for r in ok),
            "pass": statistics.mean(r["score"] >= THRESHOLD for r in ok)}


def load_saved(metric: str) -> dict:
    path = RESULTS[metric]
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def faithfulness_saved(args: argparse.Namespace) -> None:
    """Faithfulness of the answers a correctness run saved, against the chunks that run retrieved for them (select the run with the same
    --order, --format and --run as the correctness eval). Nothing is generated or retrieved again: only the judge is called, with the
    question, the saved answer and the saved chunk texts. An answer that is the abstain sentence makes no claims, so it scores 1.0; it is
    counted apart."""
    source_label = make_label("correctness", args.generate_model, args.rerank_model, args.k, args.k_vector, args.k_bm25, args.pool,
                              order=args.order, tie_gap=args.tie_gap, context_format=args.context_format, run=args.run)
    sets = ["mini", "main"] if args.which == "both" else [args.which]
    questions = {item["id"]: item["input"] for which in sets for item in load_items("correctness", which)}
    source, saved = load_saved("correctness"), load_saved("faithfulness_saved")
    cases = [v for v in source.values() if v.get("label") == source_label and v.get("judge") == args.judge_model and v.get("set") in sets
             and "answer" in v and "error" not in v]
    todo = []
    for v in cases:
        key = case_key(args.judge_model, source_label, v["id"])
        old = saved.get(key)
        if old and "error" not in old:
            continue
        todo.append({"key": key, "id": v["id"], "set": v["set"], "category": v["category"], "input": questions[v["id"]],
                     "context": v["context"], "answer": v["answer"]})
    print(f"faithfulness_saved: {len(cases)} saved answers in {args.which}, {len(cases) - len(todo)} already judged, {len(todo)} to run "
          f"(correctness label {source_label}).")
    print(f"Question, answer and chunk text for the judge: about {sum(len(c['input']) + len(c['answer']) + sum(map(len, c['context'])) for c in todo):,} characters.")
    if args.dry_run or not todo:
        return
    load_keys_from_env_file()
    if not os.environ.get(key_name(args.judge_model)):
        sys.exit(f"{key_name(args.judge_model)} is not set, so the judge cannot be called. Nothing was sent.")

    def judge_one(case: dict) -> dict:
        out = {key: case[key] for key in ("id", "set", "category")}
        out.update(label=source_label, judge=args.judge_model, abstained=case["answer"].startswith(ABSTAIN))
        try:
            out["score"], out["reason"] = judge_faithfulness(case, case["answer"], args.judge_model)
        except Exception as error:  # recorded and retried on the next run
            out["error"] = f"{type(error).__name__}: {error}"[:300]
        return out

    lock, done = threading.Lock(), 0
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {executor.submit(judge_one, c): c for c in todo}
        for future in as_completed(futures):
            with lock:
                saved[futures[future]["key"]] = future.result()
                RESULTS["faithfulness_saved"].parent.mkdir(parents=True, exist_ok=True)
                RESULTS["faithfulness_saved"].write_text(json.dumps(saved, indent=1), encoding="utf-8")
                done += 1
                if done % 40 == 0 or done == len(todo):
                    print(f"  judged {done}/{len(todo)}", flush=True)

    print(f"\nJudge {args.judge_model}. Faithfulness of the pipeline's answers against the chunks it retrieved (mean score, share at or "
          f"above {THRESHOLD}):")
    for which in sets:
        mine = [r for r in saved.values() if r.get("label") == source_label and r.get("judge") == args.judge_model and r.get("set") == which]
        every, claims = summarize(mine), summarize([r for r in mine if not r.get("abstained")])
        abstained = sum(bool(r.get("abstained")) for r in mine)
        if every["cases"]:
            print(f"  {which:5} all {every['cases']} answers: mean {every['mean']:.3f} ({every['pass']:.3f}), errors {every['errors']} | "
                  f"{abstained} abstained | the {claims['cases']} that make claims: mean {claims['mean']:.3f} ({claims['pass']:.3f})")
        by_category: dict[str, list[dict]] = defaultdict(list)
        for r in mine:
            if not r.get("abstained"):
                by_category[r["category"]].append(r)
        for category, rows in sorted(by_category.items()):
            part = summarize(rows)
            if part["cases"]:
                print(f"        {category:20} {part['mean']:.3f} ({part['pass']:.2f})  cases {part['cases']} errors {part['errors']}")
    low = [r for r in saved.values() if r.get("label") == source_label and r.get("judge") == args.judge_model and r.get("set") in sets
           and r.get("score") is not None and r["score"] < THRESHOLD]
    print(f"\n  below {THRESHOLD}: {len(low)}")
    for r in sorted(low, key=lambda r: (r["score"], r["id"])):
        print(f"    {r['id']:7} {r['score']:.2f}  {' '.join(r['reason'].split())[:170]}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--metric", choices=[*FILES, "faithfulness_saved"], required=True,
                        help="faithfulness_saved: judge the answers a correctness run saved against the chunks it retrieved (no generation)")
    parser.add_argument("--set", choices=["main", "mini", "both"], default="both", dest="which", help="mini runs first, then main")
    parser.add_argument("--per-category", type=int, help="the first N goldens of each category only (a cheap smoke test)")
    parser.add_argument("--context", choices=["retrieved", "golden"], default="retrieved",
                        help="correctness: give the generator the chunks the pipeline retrieves, or the golden's evidence passages (no search)")
    parser.add_argument("--order", choices=["page", "rank", "ties"], default=CONTEXT_ORDER,
                        help="correctness: the order the generator reads the retrieved chunks in (page order, reranker score, or "
                             "reranker score with near-ties in page order)")
    parser.add_argument("--format", choices=["plain", "labelled"], default=CONTEXT_FORMAT, dest="context_format",
                        help="correctness: chunk texts only, or each chunk behind a header line (page letter and part) with the system prompt explaining it")
    parser.add_argument("--run", type=int, default=1, help="correctness: the number of this repeat of the same setting (run 1 has no suffix, "
                                                           "runs 2 and up are saved apart, so the same eval can be repeated to see its noise)")
    parser.add_argument("--tie-gap", type=float, default=RERANK_TIE_GAP, help="correctness, --order ties: the score gap of a near-tie")
    parser.add_argument("--strategy", choices=list(STRATEGIES), default="B", help="correctness: the chunking strategy searched")
    parser.add_argument("--k", type=int, default=5, help="correctness: chunks given to the generator")
    parser.add_argument("--pool", type=int, default=RRF_K_FINAL, help="correctness: hybrid candidates the reranker reads")
    parser.add_argument("--k-vector", type=int, default=RRF_K_VECTOR)
    parser.add_argument("--k-bm25", type=int, default=RRF_K_BM25)
    parser.add_argument("--rerank-model", default=RERANK_MODEL)
    parser.add_argument("--generate-model", default=GENERATE_MODEL)
    parser.add_argument("--judge-model", default=JUDGE_MODEL)
    parser.add_argument("--workers", type=int, default=5)
    parser.add_argument("--dry-run", action="store_true", help="count what would be sent, call nothing")
    args = parser.parse_args()
    metric = args.metric
    if metric == "faithfulness_saved":
        return faithfulness_saved(args)

    golden_context = metric == "correctness" and args.context == "golden"
    label = make_label(metric, args.generate_model, args.rerank_model, args.k, args.k_vector, args.k_bm25, args.pool,
                       context=args.context, order=args.order, tie_gap=args.tie_gap,
                       context_format=args.context_format, run=args.run)
    if golden_context and args.context_format == "labelled":
        sys.exit("--format labelled needs retrieved chunks (the golden evidence quotes have no page position); use --context retrieved.")
    saved = load_saved(metric)
    sets = ["mini", "main"] if args.which == "both" else [args.which]
    cases, total = [], 0
    for which in sets:
        items = pick(load_items(metric, which), args.per_category)
        total += len(items)
        for item in items:
            case = {**item, "label": label, "key": case_key(args.judge_model, label, item["id"])}
            if golden_context:
                case["context"], case["sources"] = item["evidence"], []
            old = saved.get(case["key"])
            if old and "error" not in old:
                continue  # judged already
            if old and "answer" in old:  # failed at the judge: keep the answer and the context, judge again
                case.update({k: old[k] for k in ("answer", "gen", "context", "sources", "rerank_scores", "chunk_indexes", "labels") if k in old})
            cases.append(case)
    chars = sum(len(c["input"]) + len(c.get("expected", "")) + sum(len(t) for t in c.get("context", [])) for c in cases)
    print(f"{metric}: {total} goldens in {args.which}, {total - len(cases)} already judged, {len(cases)} to run (label {label}).")
    print(f"Question and context text for the generator and the judge: about {chars:,} characters"
          f"{' (the correctness context is not retrieved yet, so it is not counted)' if metric == 'correctness' and not golden_context else ''}.")
    if args.dry_run or not cases:
        return
    load_keys_from_env_file()
    if not os.environ.get(key_name(args.judge_model)):
        sys.exit(f"{key_name(args.judge_model)} is not set, so the judge cannot be called. Nothing was sent.")

    if metric == "correctness" and not golden_context:  # retrieve first, one question at a time, so the 70 / 30 query-embedding picks are repeatable (seed 0)
        embedder = make_embedder(**({"seed": 0} if EMBEDDING_MODEL.startswith("mix:") else {}))
        reranker = rerank.make_reranker(args.rerank_model)
        for number, case in enumerate((c for c in cases if "context" not in c), 1):
            hits = order_context(rerank.search(case["input"], args.strategy, args.k, args.pool, args.k_vector, args.k_bm25,
                                               embedder=embedder, reranker=reranker), args.order, args.tie_gap)
            case["context"], case["sources"] = [h["text"] for h in hits], [h["url"] for h in hits]
            case["rerank_scores"], case["chunk_indexes"] = [h["rerank_score"] for h in hits], [h["chunk_index"] for h in hits]
            if args.context_format == "labelled":
                case["labels"] = chunk_labels(case["sources"], case["chunk_indexes"])
            if number % 25 == 0:
                print(f"  retrieved {number}", flush=True)

    lock, done = threading.Lock(), 0

    def save() -> None:
        RESULTS[metric].parent.mkdir(parents=True, exist_ok=True)
        RESULTS[metric].write_text(json.dumps(saved, indent=1), encoding="utf-8")

    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {executor.submit(run_case, c, metric, args.judge_model, args.generate_model): c for c in cases}
        for future in as_completed(futures):
            case = futures[future]
            try:
                result = future.result()
            except Exception as error:  # the generator failed: nothing to keep but the error
                result = {"id": case["id"], "set": case["set"], "category": case["category"], "label": case["label"],
                          "judge": args.judge_model, "error": f"{type(error).__name__}: {error}"[:300]}
            with lock:
                saved[case["key"]] = result
                save()
                done += 1
                if done % 20 == 0 or done == len(cases):
                    print(f"  judged {done}/{len(cases)}", flush=True)

    print(f"\nJudge {args.judge_model}, generator {args.generate_model}, threshold {THRESHOLD}. {metric} (mean score, share at or above the threshold):")
    for which in sets:
        mine = [r for r in saved.values() if r.get("label") == label and r.get("judge") == args.judge_model and r.get("set") == which]
        summary = summarize(mine)
        print(f"  {which:5} {label}: " + (f"mean {summary['mean']:.2f} ({summary['pass']:.2f})  " if summary["cases"] else "") +
              f"cases {summary['cases']}  errors {summary['errors']}")
        by_category: dict[str, list[dict]] = defaultdict(list)
        for r in mine:
            by_category[r["category"]].append(r)
        for category, rows in sorted(by_category.items()):
            part = summarize(rows)
            if part["cases"]:
                print(f"        {category:20} {part['mean']:.2f} ({part['pass']:.2f})  cases {part['cases']} errors {part['errors']}")
    tokens = [r["gen"] for r in saved.values() if r.get("label") == label and r.get("gen")]
    print(f"  generator: {len(tokens)} calls, {sum(g['prompt_tokens'] for g in tokens):,} prompt tokens, "
          f"{sum(g['completion_tokens'] for g in tokens):,} completion tokens, cost ${sum(g['cost'] for g in tokens):.3f} (as OpenRouter reports it)")


if __name__ == "__main__":
    main()
