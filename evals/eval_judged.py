"""Judged retrieval eval: DeepEval's Contextual Recall and Contextual Precision on the retriever goldens.

For each golden the query is searched in a strategy's collection (top k chunks, best first). A judge LLM then
scores the chunks against the golden's ideal answer:

  contextual recall     can every statement of the ideal answer be attributed to the retrieved chunks
  contextual precision  are the chunks that help answer the question ranked above the ones that do not

WHAT LEAVES THIS MACHINE: for every judged case, the query, the golden's ideal answer and the full text of the k
retrieved chunks go to the judge model's provider (Anthropic for the default `claude-haiku-5-5`, OpenAI for a
`gpt-*` model). Nothing else does.
DeepEval's own telemetry is switched off here, and `deepeval.evaluate()` (which can upload runs to Confident AI)
is not used.

Results are saved after every case in data/eval/judged_results.json, so a stopped run resumes where it stopped and
a finished case is never paid for twice (a case is keyed by judge model, strategy, k and golden id).

Run:  ANTHROPIC_API_KEY=... PYTHONPATH=src uv run python -W ignore -m evals.eval_judged --k 5 [--per-category 5] [--mode vector|bm25|hybrid] [--dry-run]
(--mode bm25 judges the BM25 keyword index's top k instead; --mode hybrid judges the RRF fusion of the vector top --k-vector
and the BM25 top --k-bm25, cut to k. Their cases are saved as "<strategy>-bm25" and "<strategy>-hybrid".)
"""

import argparse
import json
import os
import statistics
import sys
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "YES")  # before deepeval is imported anywhere

from indexer import bm25, hybrid, rerank, store
from indexer.config import (EMBEDDING_MODEL, LOCAL_EMBEDDING_MODEL, RERANK_MODEL, ROOT, RRF_K_BM25, RRF_K_FINAL, RRF_K_VECTOR,
                            RRF_WEIGHT_BM25, RRF_WEIGHT_VECTOR, STRATEGIES)
from indexer.embed import make_embedder

GOLDENS = ROOT / "data" / "goldens" / "retriever_goldens.json"
RESULTS = ROOT / "data" / "eval" / "judged_results.json"
JUDGE_MODEL = os.environ.get("INDEXER_JUDGE_MODEL", "claude-haiku-5-5")
THRESHOLD = 0.7


def pick(goldens: list[dict], per_category: int | None) -> list[dict]:
    """All goldens, or the first `per_category` of each category (a cheap smoke test that still spans the set)."""
    if not per_category:
        return goldens
    seen: dict[str, int] = defaultdict(int)
    chosen = []
    for golden in goldens:
        if seen[golden["category"]] < per_category:
            seen[golden["category"]] += 1
            chosen.append(golden)
    return chosen


def case_key(judge: str, strategy: str, k: int, golden_id: str) -> str:
    return f"{judge}|{strategy}|{k}|{golden_id}"


def hybrid_label(strategy: str, k_vector: int, k_bm25: int, weight_vector: float, weight_bm25: float) -> str:
    """"B-hybrid" is the first setting that was judged (vector 15, BM25 15, plain RRF); any other setting gets its own label,
    so a cached score is never reused for a different setting."""
    if (k_vector, k_bm25, weight_vector, weight_bm25) == (15, 15, 1.0, 1.0):
        return f"{strategy}-hybrid"
    return f"{strategy}-hybrid-{k_vector}-{k_bm25}-w{weight_vector:g}-{weight_bm25:g}"


def mode_label(strategy: str, mode: str, k_vector: int = RRF_K_VECTOR, k_bm25: int = RRF_K_BM25,
               weight_vector: float = RRF_WEIGHT_VECTOR, weight_bm25: float = RRF_WEIGHT_BM25, pool: int = RRF_K_FINAL,
               rerank_model: str = RERANK_MODEL, embedding_model: str = EMBEDDING_MODEL) -> str:
    """The strategy label a judged case is saved and cached under. A reranked case carries its candidate settings and the model name.
    Any embedding model other than the local one (the one every case saved before 2026-12-14 used) adds `-emb-<model>`; BM25 uses
    no embedding. So a score is never reused across models."""
    if mode == "vector":
        label = strategy
    elif mode == "hybrid":
        label = hybrid_label(strategy, k_vector, k_bm25, weight_vector, weight_bm25)
    elif mode == "rerank":
        label = f"{strategy}-rerank-{k_vector}-{k_bm25}-p{pool}-{rerank_model.rsplit('/', 1)[-1]}"
    else:
        return f"{strategy}-{mode}"
    return label if embedding_model == LOCAL_EMBEDDING_MODEL else f"{label}-emb-{embedding_model}"


def build_cases(goldens: list[dict], vectors: list[list[float]] | None, strategy: str, k: int, judge: str, mode: str = "vector",
                k_vector: int = RRF_K_VECTOR, k_bm25: int = RRF_K_BM25,
                weight_vector: float = RRF_WEIGHT_VECTOR, weight_bm25: float = RRF_WEIGHT_BM25,
                pool: int = RRF_K_FINAL, reranker: "rerank.Reranker | None" = None,
                rerank_model: str = RERANK_MODEL) -> list[dict]:
    """The top k chunks per golden from `mode`: "vector" (`vectors` are the embedded queries), "bm25" (the keyword index,
    `vectors` None), "hybrid" (vector top `k_vector` + BM25 top `k_bm25` fused with RRF, then the top k) or "rerank" (the hybrid's
    top `pool` reordered by the cross-encoder `reranker`, then the top k). The cases carry the label from `mode_label`, so they
    sit beside the vector ones in the saved results."""
    label = mode_label(strategy, mode, k_vector, k_bm25, weight_vector, weight_bm25, pool, rerank_model)
    cases = []
    for number, golden in enumerate(goldens):
        if mode == "vector":
            hits = store.search(vectors[number], k, strategy)
        elif mode == "bm25":
            hits = bm25.search(golden["query"], strategy, k)
        elif mode == "hybrid":
            hits = hybrid.search(golden["query"], strategy, k, k_vector, k_bm25, vector=vectors[number],
                                  weight_vector=weight_vector, weight_bm25=weight_bm25)
        else:
            hits = rerank.search(golden["query"], strategy, k, pool, k_vector, k_bm25, vector=vectors[number], reranker=reranker)
        cases.append({"key": case_key(judge, label, k, golden["id"]), "id": golden["id"], "strategy": label, "k": k,
                      "category": golden["category"], "input": golden["query"], "expected": golden["ideal_answer"],
                      "context": [h["text"] for h in hits]})
    return cases


def load_keys_from_env_file() -> None:
    """Fill the two judge keys from `.env` in the project folder when the shell does not have them. Only these two
    names are read, an exported variable always wins, and the values are never printed."""
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        name, _, value = line.strip().partition("=")
        if name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY") and value.strip() and not os.environ.get(name):
            os.environ[name] = value.strip().strip("\"'")


def key_name(judge: str) -> str:
    """The environment variable that must hold the judge provider's key."""
    return "ANTHROPIC_API_KEY" if judge.startswith("claude") else "OPENAI_API_KEY"


def make_judge(judge: str):
    """A model name DeepEval understands. Claude models go through its AnthropicModel (no temperature is sent: the current Anthropic SDK rejects it).
    DeepEval only knows the price of older Claude models, so the cost fields are set to 0: its own cost report is not used."""
    if not judge.startswith("claude"):
        return judge
    from deepeval.models import AnthropicModel

    return AnthropicModel(model=judge, api_key=os.environ.get("ANTHROPIC_API_KEY"),
                          cost_per_input_token=0.0, cost_per_output_token=0.0)


def judge_case(case: dict, judge: str) -> dict:
    """Score one case with both metrics. Runs in a worker thread, so DeepEval is imported here and metrics are per case."""
    from deepeval.metrics import ContextualPrecisionMetric, ContextualRecallMetric
    from deepeval.test_case import LLMTestCase

    test_case = LLMTestCase(input=case["input"], expected_output=case["expected"], retrieval_context=case["context"],
                            actual_output="(generator not evaluated in this run)")
    out = {"id": case["id"], "strategy": case["strategy"], "k": case["k"], "category": case["category"], "judge": judge}
    for name, metric_class in (("recall", ContextualRecallMetric), ("precision", ContextualPrecisionMetric)):
        metric = metric_class(threshold=THRESHOLD, model=make_judge(judge), include_reason=True, async_mode=False)
        metric.measure(test_case)
        out[name] = metric.score
        out[f"{name}_reason"] = metric.reason
    return out


def summarize(results: list[dict]) -> dict:
    """Mean recall and precision, and the share of cases at or above the threshold, for the cases without errors."""
    ok = [r for r in results if "error" not in r]
    if not ok:
        return {"cases": 0, "errors": len(results)}
    return {"cases": len(ok), "errors": len(results) - len(ok),
            "recall": statistics.mean(r["recall"] for r in ok), "precision": statistics.mean(r["precision"] for r in ok),
            "recall_pass": statistics.mean(r["recall"] >= THRESHOLD for r in ok),
            "precision_pass": statistics.mean(r["precision"] >= THRESHOLD for r in ok)}


def load_saved() -> dict:
    return json.loads(RESULTS.read_text(encoding="utf-8")) if RESULTS.exists() else {}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--k", type=int, nargs="+", default=[5])
    parser.add_argument("--strategy", nargs="+", default=list(STRATEGIES), choices=list(STRATEGIES))
    parser.add_argument("--per-category", type=int, help="judge only the first N goldens of each category")
    parser.add_argument("--mode", choices=["vector", "bm25", "hybrid", "rerank"], default="vector",
                        help="vector search (default), the BM25 keyword index, both fused with RRF, or the hybrid's top --pool reordered "
                             "by the cross-encoder (cases are labelled <strategy>-<mode>...)")
    parser.add_argument("--pool", type=int, default=RRF_K_FINAL, help="rerank: how many hybrid candidates the cross-encoder reads")
    parser.add_argument("--rerank-model", default=RERANK_MODEL, help="rerank: cohere:<model>, voyage:<model> (hosted API) or a Hugging Face id")
    parser.add_argument("--goldens", type=Path, default=GOLDENS, help="retriever goldens to judge (default: the 180 main goldens; "
                        "the mini set is data/goldens_mini/retriever_goldens.json, its ids m001... keep its cases apart)")
    parser.add_argument("--k-vector", type=int, default=RRF_K_VECTOR, help="hybrid: hits taken from the vector search")
    parser.add_argument("--k-bm25", type=int, default=RRF_K_BM25, help="hybrid: hits taken from BM25")
    parser.add_argument("--weight-vector", type=float, default=RRF_WEIGHT_VECTOR, help="hybrid: weight of the vector ranking in the RRF")
    parser.add_argument("--weight-bm25", type=float, default=RRF_WEIGHT_BM25, help="hybrid: weight of the BM25 ranking in the RRF")
    parser.add_argument("--judge-model", default=JUDGE_MODEL)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--dry-run", action="store_true", help="count what would be sent, call no judge")
    args = parser.parse_args()

    goldens = pick(json.loads(args.goldens.read_text(encoding="utf-8")), args.per_category)
    vectors = make_embedder().encode_queries([g["query"] for g in goldens]) if args.mode != "bm25" else None
    reranker = rerank.make_reranker(args.rerank_model) if args.mode == "rerank" else None
    cases = [c for strategy in args.strategy for k in sorted(args.k)
             for c in build_cases(goldens, vectors, strategy, k, args.judge_model, args.mode, args.k_vector, args.k_bm25,
                                  args.weight_vector, args.weight_bm25, args.pool, reranker, args.rerank_model)]
    saved = load_saved()
    todo = [c for c in cases if c["key"] not in saved or "error" in saved[c["key"]]]
    chars = sum(len(c["input"]) + len(c["expected"]) + sum(len(t) for t in c["context"]) for c in todo)
    print(f"{len(goldens)} goldens, strategies {args.strategy}, k {args.k}: {len(cases)} cases, {len(cases) - len(todo)} already judged, "
          f"{len(todo)} to judge with {args.judge_model}.")
    print(f"Text that would go to the judge: {chars:,} characters (about {chars // 4:,} tokens) per metric pass; each case runs "
          f"2 metrics, and each metric makes several judge calls over this text, so expect a few times this in total.")
    if args.dry_run or not todo:
        return
    load_keys_from_env_file()
    if not os.environ.get(key_name(args.judge_model)):
        sys.exit(f"{key_name(args.judge_model)} is not set, so the judge cannot be called. Nothing was sent.")

    lock = threading.Lock()
    done = 0

    def save() -> None:
        RESULTS.parent.mkdir(parents=True, exist_ok=True)
        RESULTS.write_text(json.dumps(saved, indent=1), encoding="utf-8")

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(judge_case, c, args.judge_model): c for c in todo}
        for future in as_completed(futures):
            case = futures[future]
            try:
                result = future.result()
            except Exception as error:  # a failed call is recorded and retried on the next run, not counted in the means
                result = {"id": case["id"], "strategy": case["strategy"], "k": case["k"], "category": case["category"],
                          "judge": args.judge_model, "error": f"{type(error).__name__}: {error}"[:300]}
            with lock:
                saved[case["key"]] = result
                done += 1
                if done % 10 == 0 or done == len(todo):
                    save()
                    print(f"  judged {done}/{len(todo)}", flush=True)

    print(f"\nJudge {args.judge_model}, threshold {THRESHOLD}. Mean score (share of cases at or above the threshold):")
    for strategy in (mode_label(s, args.mode, args.k_vector, args.k_bm25, args.weight_vector, args.weight_bm25, args.pool, args.rerank_model)
                     for s in args.strategy):
        for k in sorted(args.k):
            rows = [r for r in saved.values() if r["judge"] == args.judge_model and r["strategy"] == strategy and r["k"] == k
                    and r["id"] in {g["id"] for g in goldens}]
            s = summarize(rows)
            if s["cases"]:
                print(f"  {strategy} k={k:<3} recall {s['recall']:.2f} ({s['recall_pass']:.2f})  precision {s['precision']:.2f} "
                      f"({s['precision_pass']:.2f})  cases {s['cases']}  errors {s['errors']}")
    print(f"\nPer-case scores and the judge's reasons: {RESULTS}")


if __name__ == "__main__":
    main()
