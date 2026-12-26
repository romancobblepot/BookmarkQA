"""Can a similarity threshold tell a reworded question from a different one? (The first step of semantic caching, 2026-12-16.)

data/goldens/semantic_cache_pairs.json holds questions, each with three variants: `trivial` (typos, filler, punctuation) and
`reworded` (other words, same answer) must hit a semantic cache; `different` (near words, another answer) must miss. Each variant is
compared with its question by the cosine similarity of their query embeddings: both from Pro, both from Fast, and one from each (the
service picks one of the two at random for every question). Only the questions are sent out.

Run: PYTHONPATH=src uv run python -m evals.eval_semantic_cache
"""

import json
import statistics

import numpy as np

from indexer.config import EMBEDDING_QUERY_MIX, ROOT
from indexer.embed import make_embedder

PAIRS = ROOT / "data" / "goldens" / "semantic_cache_pairs.json"
RESULTS = ROOT / "data" / "eval" / "semantic_cache_similarity.json"
SHOULD_HIT, MUST_MISS = ("trivial", "reworded"), "different"


def unit(vectors: list[list[float]]) -> np.ndarray:
    matrix = np.asarray(vectors, dtype=np.float64)
    return matrix / np.linalg.norm(matrix, axis=1, keepdims=True)


def at_threshold(scores: dict[str, list[float]], threshold: float) -> dict[str, float]:
    """The share of each kind of variant that would be answered from the cache at this threshold."""
    return {kind: sum(s >= threshold for s in values) / len(values) for kind, values in scores.items()}


def safe_threshold(scores: dict[str, list[float]], allowed: int = 0) -> float:
    """The lowest threshold (to 0.001) at which at most `allowed` different questions would still hit."""
    ranked = sorted(scores[MUST_MISS], reverse=True)
    return float(np.floor(ranked[allowed] * 1000) + 1) / 1000 if allowed < len(ranked) else 0.0


def main() -> None:
    pairs = json.loads(PAIRS.read_text(encoding="utf-8"))
    kinds = ["question", *SHOULD_HIT, MUST_MISS]
    texts = [pair[kind] for kind in kinds for pair in pairs]
    vectors = {}
    for label, (spec, _) in zip(("pro", "fast"), EMBEDDING_QUERY_MIX):
        matrix = unit(make_embedder(spec).encode_queries(texts))
        vectors[label] = {kind: matrix[i * len(pairs):(i + 1) * len(pairs)] for i, kind in enumerate(kinds)}

    results = {}
    for name, asked, stored in (("pro/pro", "pro", "pro"), ("fast/fast", "fast", "fast"), ("pro/fast", "pro", "fast"),
                                ("fast/pro", "fast", "pro")):
        scores = {kind: [float(x) for x in (vectors[asked][kind] * vectors[stored]["question"]).sum(axis=1)]
                  for kind in (*SHOULD_HIT, MUST_MISS)}
        results[name] = scores
        print(f"\nasked/stored {name}")
        for kind, values in scores.items():
            print(f"  {kind:10} min {min(values):.3f} | median {statistics.median(values):.3f} | max {max(values):.3f}")
        for allowed in (0, 1, 2):
            threshold = safe_threshold(scores, allowed)
            share = at_threshold(scores, threshold)
            print(f"  {allowed} wrong hits allowed: threshold {threshold:.3f} -> trivial hit {share['trivial']:.0%}, "
                  f"reworded hit {share['reworded']:.0%}, different hit {share[MUST_MISS]:.0%}")

    print("\nmost similar questions that must miss (pro/pro):")
    for score, pair in sorted(zip(results["pro/pro"][MUST_MISS], pairs), key=lambda item: -item[0])[:6]:
        print(f"  {score:.3f}  {pair['question'][:62]!r} vs {pair[MUST_MISS][:62]!r}")
    RESULTS.parent.mkdir(parents=True, exist_ok=True)
    RESULTS.write_text(json.dumps({"pairs": [p["id"] for p in pairs], "scores": results}, indent=1), encoding="utf-8")
    print(f"\n{len(pairs)} questions; per-pair scores: {RESULTS}")


if __name__ == "__main__":
    main()
