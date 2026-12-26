"""The embedding model behind a thin wrapper, so another model can be used by changing one setting.

A name like "all-mpnet-base-v2" runs on this machine (`Embedder`). A name like "cohere:embed-v5.0-pro" or
"openrouter:cohere/embed-5-pro" calls a hosted API (`ApiEmbedder`): only the texts are sent, no url, title or id. `make_embedder` picks the right one.
"""

import logging
import random
import time

import httpx

from indexer.config import EMBEDDING_MODEL, OPENROUTER_PROVIDER

API_EMBEDDERS = {  # provider -> (endpoint, key variable name)
    "cohere": ("https://api.cohere.com/v2/embed", "COHERE_API_KEY"),
    "openrouter": ("https://openrouter.ai/api/v1/embeddings", "OPENROUTER_API_KEY"),
}


class Embedder:
    def __init__(self, name: str = EMBEDDING_MODEL) -> None:
        from sentence_transformers import SentenceTransformer

        logging.getLogger("transformers").setLevel(logging.ERROR)
        self.name = name
        self.model = SentenceTransformer(name)  # runs on this machine; the weights are downloaded once
        self.max_tokens: int = self.model.max_seq_length
        self.dimensions: int = self.model.get_sentence_embedding_dimension()
        self._tokenizer = self.model.tokenizer

    def count_tokens(self, text: str) -> int:
        """Tokens the model sees, special tokens included, so it compares with `max_tokens` exactly."""
        return len(self._tokenizer.encode(text, add_special_tokens=True, truncation=False))

    def encode(self, texts: list[str], progress: bool = False) -> list[list[float]]:
        vectors = self.model.encode(texts, batch_size=32, normalize_embeddings=True, show_progress_bar=progress)
        return vectors.tolist()

    def encode_queries(self, texts: list[str]) -> list[list[float]]:
        return self.encode(texts)  # this model treats a query and a chunk the same way


class TokenCounter:
    """What chunking needs from the local model (`count_tokens`, `max_tokens`), without the model: only its tokenizer file and the
    length limit from its config, so no torch and no 400 MB of weights. Counts are identical to `Embedder.count_tokens` (checked in the
    tests). The tokenizer file carries its own cut-off at 128 tokens; it is switched off, as `truncation=False` does there."""

    def __init__(self, name: str = "all-mpnet-base-v2") -> None:
        import json

        from huggingface_hub import hf_hub_download
        from tokenizers import Tokenizer

        repo = name if "/" in name else f"sentence-transformers/{name}"
        self.name = name
        self._tokenizer = Tokenizer.from_file(hf_hub_download(repo, "tokenizer.json"))
        self._tokenizer.no_truncation()
        self._tokenizer.no_padding()
        with open(hf_hub_download(repo, "sentence_bert_config.json"), encoding="utf-8") as handle:
            self.max_tokens: int = json.load(handle)["max_seq_length"]

    def count_tokens(self, text: str) -> int:
        """Tokens the model sees, special tokens included, so it compares with `max_tokens` exactly."""
        return len(self._tokenizer.encode(text, add_special_tokens=True).ids)


class ProviderRefused(RuntimeError):
    """The provider refused the request itself (HTTP 401, 402 or 403): the key or the credits, not the text. Trying again changes
    nothing until someone fixes it. The message holds the status only."""


class EmbeddingUnavailable(RuntimeError):
    """The provider kept answering 429 or 5xx, or could not be reached, until the retry budget (`retry_budget_s`) was spent."""


class ApiEmbedder:
    """A hosted embedding API (Cohere). `encode` embeds chunks (input_type search_document), `encode_queries` embeds questions
    (search_query). With `dry_run` nothing is sent: the texts are only counted (`requests`, `texts`, `chars`) and zero vectors returned."""

    batch = 96  # the most texts Cohere takes in one call

    def __init__(self, spec: str, client: httpx.Client | None = None, retries: int = 8, dry_run: bool = False,
                 retry_budget_s: float | None = None) -> None:
        provider, _, model = spec.partition(":")
        if provider not in API_EMBEDDERS or not model:
            raise ValueError(f"unknown embedding API '{spec}' (use cohere:<model> or openrouter:<model>)")
        self.name, self.provider, self.model, self.retries, self.dry_run = spec, provider, model, retries, dry_run
        self.url, self.key_name = API_EMBEDDERS[provider]
        self.client = client or httpx.Client(timeout=120)
        self.retry_budget_s, self._retry_spent = retry_budget_s, 0.0  # with a budget, one `encode` may spend at most that long failing and waiting
        self.dimensions: int | None = None  # known after the first call
        self.requests = self.texts = self.chars = 0

    def _post(self, body: dict) -> dict:
        from indexer.rerank import read_key  # here, not at the top: rerank imports this module

        headers = {"Authorization": f"Bearer {read_key(self.key_name)}", "Content-Type": "application/json"}
        for attempt in range(self.retries + 1):
            started = time.monotonic()
            try:
                response = self.client.post(self.url, json=body, headers=headers)
            except httpx.TransportError as error:  # no connection, no answer in time
                if self.retry_budget_s is None:  # the query service and the evals: as before
                    raise
                wait = min(60, 2 ** attempt * 3)
                spent = self._retry_spent + (time.monotonic() - started) + wait
                if spent > self.retry_budget_s:
                    raise EmbeddingUnavailable(f"{self.provider} embed could not be reached ({type(error).__name__}) after "
                                               f"{int(self._retry_spent + time.monotonic() - started)} s of retries") from error
                self._retry_spent = spent
                time.sleep(wait)
                continue
            if response.status_code in (401, 402, 403):
                raise ProviderRefused(f"{self.provider} refused the request (HTTP {response.status_code})")
            if response.status_code == 429 or response.status_code >= 500:  # rate limit or a server hiccup: wait and try again
                wait = float(response.headers.get("retry-after") or min(60, 2 ** attempt * 3))
                spent = self._retry_spent + (time.monotonic() - started) + wait
                if self.retry_budget_s is not None and spent > self.retry_budget_s:
                    raise EmbeddingUnavailable(f"{self.provider} embed still failing (HTTP {response.status_code}) after "
                                               f"{int(self._retry_spent + time.monotonic() - started)} s of retries")
                self._retry_spent = spent
                time.sleep(wait)
                continue
            if response.status_code >= 400:
                raise RuntimeError(f"{self.provider} embed failed: HTTP {response.status_code} {response.text[:200]}")
            return response.json()
        if self.retry_budget_s is not None:
            raise EmbeddingUnavailable(f"{self.provider} embed still failing after {self.retries} retries")
        raise RuntimeError(f"{self.provider} embed still failing after {self.retries} retries (HTTP {response.status_code})")

    def _embed(self, texts: list[str], input_type: str, progress: bool = False) -> list[list[float]]:
        vectors: list[list[float]] = []
        self._retry_spent = 0.0
        for start in range(0, len(texts), self.batch):
            part = texts[start:start + self.batch]
            self.requests, self.texts, self.chars = self.requests + 1, self.texts + len(part), self.chars + sum(map(len, part))
            if self.dry_run:
                vectors += [[0.0]] * len(part)
                continue
            if self.provider == "openrouter":  # OpenAI-style: "input" in, "data" with one entry per text out
                answer = self._post({"model": self.model, "input": part, "input_type": input_type, "encoding_format": "float",
                                     "provider": OPENROUTER_PROVIDER})
                vectors += [item["embedding"] for item in sorted(answer["data"], key=lambda item: item["index"])]
            else:
                answer = self._post({"model": self.model, "texts": part, "input_type": input_type, "embedding_types": ["float"]})
                vectors += answer["embeddings"]["float"]
            self.dimensions = len(vectors[-1])
            if progress:
                print(f"  embedded {len(vectors)}/{len(texts)}", flush=True)
        return vectors

    def encode(self, texts: list[str], progress: bool = False) -> list[list[float]]:
        return self._embed(texts, "search_document", progress)

    def encode_queries(self, texts: list[str]) -> list[list[float]]:
        return self._embed(texts, "search_query")


class MixedQueryEmbedder:
    """Questions are embedded by one of several models, picked at random with the given weights; chunks are always embedded by the
    first model. Every model must share one vector space (Cohere's Embed 5 Pro and Fast do) and the index must be built with the first.
    `used[i]` counts the questions model i embedded. `seed` makes the picks repeatable."""

    def __init__(self, parts: list[tuple[str, float]], seed: int | None = None, **options) -> None:
        if len(parts) < 2 or any(weight <= 0 for _, weight in parts):
            raise ValueError("a mix needs at least two models with weights above 0")
        self.name = "mix:" + ";".join(f"{spec}*{weight:g}" for spec, weight in parts)
        self.embedders = [make_embedder(spec, **options) for spec, _ in parts]
        self.weights = [weight for _, weight in parts]
        self.random = random.Random(seed)
        self.used = [0] * len(parts)

    @property
    def dimensions(self):
        return self.embedders[0].dimensions

    def encode(self, texts: list[str], progress: bool = False) -> list[list[float]]:
        return self.embedders[0].encode(texts, progress)

    def encode_queries(self, texts: list[str]) -> list[list[float]]:
        picks = self.random.choices(range(len(self.embedders)), weights=self.weights, k=len(texts))
        vectors: list[list[float] | None] = [None] * len(texts)
        for number, embedder in enumerate(self.embedders):
            where = [i for i, pick in enumerate(picks) if pick == number]
            if where:  # one batch per model
                self.used[number] += len(where)
                for i, vector in zip(where, embedder.encode_queries([texts[i] for i in where])):
                    vectors[i] = vector
        return vectors


def make_embedder(name: str = EMBEDDING_MODEL, **options):
    """The local model for a plain name, the hosted API for "provider:model", a `MixedQueryEmbedder` for
    "mix:<spec>*<weight>;<spec>*<weight>" (for example "mix:openrouter:cohere/embed-5-pro*0.7;openrouter:cohere/embed-5-fast*0.3")."""
    if name.startswith("mix:"):
        seed = options.pop("seed", None)
        parts = [(spec.rpartition("*")[0], float(spec.rpartition("*")[2])) for spec in name.removeprefix("mix:").split(";")]
        return MixedQueryEmbedder(parts, seed=seed, **options)
    return ApiEmbedder(name, **options) if name.partition(":")[0] in API_EMBEDDERS else Embedder(name)
