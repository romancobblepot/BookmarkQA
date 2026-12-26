# BookmarkQA

Ask questions about your own bookmarks. A browser extension or web app sends the bookmark list to an API, workers fetch and index the pages, and a chat answers only from those pages, with sources.

- **Design:** `crawler_architecture.md` (the crawler in sections 1 to 10, the hosted system condensed in section 11).
- **Code:** `crawler/` (fetching), `src/indexer/` (indexing, search, answers, chat, limits), `webapp/`, `extension/`, `deploy/` and `docker/` (AWS Fargate, ARM64), `evals/` with question sets in `data/goldens*`.
- **Tests:** `export PYTHONPATH=src:tests && uv sync && uv run pytest -q`; `cd webapp && npm test`; `cd extension && npm test`. CI runs the same on every push (`.github/workflows/tests.yml`).
- **Deploy:** a button-started workflow (`.github/workflows/deploy.yml`, steps in `docs/cd_console_steps.md`). It uses fixed AWS names (account, role and service names) that you replace with your own.
- **Keys:** none are stored here. API keys are read from a local `.env` or the cloud secret store.

Values that identify a person (tenant ids, home paths) were replaced with placeholders. The check scripts in `deploy/checks/` refuse to run against any tenant but the test tenant you set in them.
