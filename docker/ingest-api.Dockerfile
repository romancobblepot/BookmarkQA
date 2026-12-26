# The ingestion API image (crawler_architecture.md 11.108): POST /upload and POST /bookmarks; it only writes to S3 and SQS.
# Only boto3 is installed (the `ingest-api` group in pyproject.toml).
#
#   docker build -f docker/ingest-api.Dockerfile -t webpage-ingest-api .     (on a Mac, add --platform linux/amd64 for an x86 ECS task)
#
# Settings come from environment variables (the task definition): INDEXER_STAGING_BUCKET, INDEXER_JOBS_QUEUE_URL and the regions.
# No keys: it holds no model or Pinecone key, and no `.env` or data folder goes into the image.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /usr/local/bin/uv

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH=/app/src

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-default-groups --group ingest-api --no-install-project

COPY src ./src

RUN useradd --system --uid 10001 api
USER api

EXPOSE 8767
# Exec form, so SIGTERM from ECS reaches Python. 0.0.0.0 so the load balancer can reach it.
ENTRYPOINT ["python", "-m", "indexer.ingest_service"]
CMD ["--host", "0.0.0.0", "--port", "8767"]
