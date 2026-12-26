# The ingestion worker image (crawler_architecture.md 11.107, 11.108). One image, two start commands: the ECS task definition passes
# `urls` (URL-jobs queue) or `files` (file-jobs queue) as the command; with none given it starts the URL worker.
#
#   docker build -f docker/worker.Dockerfile -t webpage-worker .       (on a Mac, add --platform linux/amd64 for an x86 ECS task)
#   docker run --rm webpage-worker files
#
# Settings come from environment variables (the task definition): INDEXER_JOBS_QUEUE_URL, INDEXER_FILES_QUEUE_URL,
# INDEXER_STAGING_BUCKET, PINECONE_API_KEY, OPENROUTER_API_KEY, REDIS_URL, ... No `.env` file and no data folder goes into the image.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /usr/local/bin/uv

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/browsers \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH=/app:/app/src \
    HF_HOME=/opt/hf

WORKDIR /app

# Only the worker's packages (the `worker` group in pyproject.toml): no torch, chromadb, deepeval or anthropic.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-default-groups --group worker --no-install-project

# The headless browser for pages whose text a script builds (11.196): Playwright's headless Chromium and the system libraries and fonts it needs, installed
# as root into /opt/browsers (readable by the worker user). It runs without its own sandbox (Fargate has no user namespaces) and only behind the address
# guard indexer.browserproxy; see indexer/pagefetch.py. The apt lists are removed again to keep the layer small.
# (libatomic1: Playwright's own Node program needs it, and the slim image lacks it.)
# (xvfb and xserver-common: `--with-deps` pulls in a virtual display the headless shell never uses (no DISPLAY is set); removed because its X server
# packages carried 15 High findings in the ECR scan. Tested in 11.219: browser start, script rendering, guarded fetch and refusals are identical without it.)
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
 && playwright install --with-deps chromium-headless-shell \
 && apt-get purge -y xvfb xserver-common && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

# The two small tokenizer files the chunker needs, fetched now so a starting task makes no download; the worker then runs offline for them.
RUN python -c "from huggingface_hub import hf_hub_download; [hf_hub_download('sentence-transformers/all-mpnet-base-v2', f) for f in ('tokenizer.json', 'sentence_bert_config.json')]"
ENV HF_HUB_OFFLINE=1

COPY crawler ./crawler
COPY src ./src

RUN useradd --system --uid 10001 worker
USER worker

# Exec form, so SIGTERM from ECS reaches Python: the worker finishes its current job, then stops.
ENTRYPOINT ["python", "-m", "indexer.worker"]
CMD ["urls"]
