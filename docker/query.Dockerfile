# The query service image (crawler_architecture.md 11.108): POST /query. Hosted embedding, reranking and generation plus Pinecone, all over
# httpx; Redis for the cache. Only httpx, redis, PyJWT and the AWS OpenTelemetry package are installed (the `query` group in pyproject.toml).
#
#   docker build -f docker/query.Dockerfile -t webpage-query .               (on a Mac, add --platform linux/amd64 for an x86 ECS task)
#
# Settings come from environment variables (the task definition): OPENROUTER_API_KEY, PINECONE_API_KEY, REDIS_URL, ...
# No `.env` file and no data folder goes into the image. It holds no S3 or SQS rights (the task role decides that).
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /usr/local/bin/uv

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH=/app/src

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-default-groups --group query --no-install-project

COPY src ./src

RUN useradd --system --uid 10001 api
USER api

EXPOSE 8766
# 0.0.0.0 so the load balancer can reach it.
# The AWS OpenTelemetry launcher starts the service and, when the task definition switches it on, exports one trace per query to X-Ray (spans with
# timings and counts only, never text: indexer.telemetry). It replaces itself with the service, so SIGTERM still reaches Python. Off by default here.
ENV OTEL_TRACES_EXPORTER=none OTEL_METRICS_EXPORTER=none OTEL_LOGS_EXPORTER=none
ENTRYPOINT ["opentelemetry-instrument", "python", "-m", "indexer.service"]
CMD ["--host", "0.0.0.0", "--port", "8766"]
