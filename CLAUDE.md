# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Architecture

This is a personal budget tracker split into independently deployed services (plus a one-shot cron job), wired together by `docker-compose.yml` and reverse-proxied by nginx:

- **backend-service** (FastAPI, port 8502) — owns the SQLite database (`data/budget.db`, tables `budget_set` and `budget_tracker`). Exposes REST routes under `/summary`, `/budget`, `/transactions`, `/query`, `/classify`, and also mounts an MCP server at `/mcp` via `fastapi-mcp` (see `app/main.py`). Every FastAPI route that should be callable as an MCP tool must be explicitly listed in the `FastApiMCP(include_operations=[...])` call in `app/main.py`, matching the route's `operation_id`.
- **agent-service** (FastAPI + LangGraph, port 8000) — "Penny", an OpenRouter-backed LangChain agent (`src/agent/graph.py`) that consumes backend-service's tools over MCP (`src/agent/mcp.py`, configured via `mcp_servers.json`/`mcp_servers.local.json`). Conversation state is checkpointed to Postgres (`src/agent/checkpointer.py`, `langgraph-checkpoint-postgres`). All data-mutating tools (`add_transaction`, `update_transaction`, `delete_transaction`, `add_budget`, `delete_budget`) are gated behind `HumanInTheLoopMiddleware` in `src/agent/middleware.py` — read-only tools are not. The system prompt in `graph.py` enforces response formatting (₹ currency, Indian-style digit grouping, HTML tables only, one sentence of prose).
- **frontend-service** — static `app.html` served by nginx.
- **email-ingest-service** — one-shot job (`src/ingest.py`), not a server. Reads HDFC bank and SBI Card alert emails from Gmail (the queries are `GMAIL_QUERIES` in `ingest.py`) over IMAP (stdlib `imaplib`, mailbox opened read-only, app password from `.env`), extracts each one with the local fine-tuned model `bank-extractor` on the `ollama` compose service (one call per email, no agent, no OpenRouter), and POSTs the batch to backend-service's `/email-transactions`. Lives in `docker-compose.yml` under `profiles: ["cron"]`, so `docker compose up` never starts it. On the Pi, host crontab runs `cd ~/budget-tracker && docker compose --profile cron run --rm email-ingest >> email-ingest.log 2>&1` daily at 06:00. It looks back `LOOKBACK_DAYS` (default 2), so re-runs are safe. The model is a Qwen2.5-0.5B fine-tuned in `email-extractor-finetune/`; its GGUF lives in `./ollama/` on the host (gitignored, never in an image, since it was trained on private mail). Only the email text is sent (the system prompt is in the Modelfile) and no `format`/JSON-schema constraint is used (it derails this model); instead the reply is validated against `ExtractedTxn` and checked against the email text (`implausible()`: amount and card digits must appear in it). Rejected or failed emails are logged as errors, not posted, and the job exits 1. `DRY_RUN=1` extracts without POSTing.
- **nginx** — routes `/chat/*` → agent-service, `/summary|budget|transactions|query|classify|mcp|docs|redoc|openapi.json` → backend-service, everything else → frontend-service. `/email-transactions` also goes to backend-service but is **GET-only** (`limit_except GET`). Writes come only from email-ingest, which hits `backend-service:8502` directly on the docker network. See `nginx/nginx.conf` for the exact regex.

`/summary/trend` (monthly spend vs budget for the N months ending at a given month, totalled across categories or filtered to one with `?category=`) and `/summary/averages` (average monthly spend and budget per category, plus a `Total` row; months before tracking began are dropped from the window) feed the frontend's "Trends" tab. Both return plain numbers, not ₹ strings, and are deliberately **not** in `FastApiMCP(include_operations=...)`, because Penny can get the same answers through `run_query`. They are declared before `/summary/{month}/{year}` in `summary.py`.

`email_transactions` table: bank alerts parsed from email, kept separate from `budget_tracker`, the manually curated spend. It is created by `init_db()` in `app/database.py` at startup, because the prod DB volume pre-exists. Columns: `Date` (DD/MM/YY), `Year`/`Month`/`Day`, `Amount` (signed: debit < 0, credit > 0), `Type` (`UPI`/`Credit Card`/`Debit Card`/`Net Banking`/`Other`), `Description`, `Account` (last 4), and `MessageId` (UNIQUE; POST does `INSERT OR IGNORE` on it). Its GET/POST routes are deliberately **not** in `FastApiMCP(include_operations=...)`. Penny can still read the table through `run_query`, and the schema is documented in `query.py`. The frontend's "Bank" tab shows it per month.

Query flow for the agent: user message → agent-service → MCP tool call → backend-service route → SQLite. `query.py`'s `run_query` tool is the general-purpose escape hatch for cross-month/aggregation questions that the single-month `get_summary`/`get_budget`/`get_transactions` endpoints can't answer; it only permits `SELECT` statements (rejects any non-SELECT first token).

Transaction categorization: `classify.py` lazily loads an `all-MiniLM-L6-v2` embedder plus a pre-trained scikit-learn classifier (`models/classifier.joblib`, `models/label_encoder.joblib`) to predict one of a fixed category set from free-text descriptions. The embedder (`app/embedder.py`) runs the model's int8 ONNX export through `onnxruntime` + `tokenizers`, with no torch or sentence-transformers, to keep the backend image and its memory use small (the prod Pi has 8 GB RAM). It's shared with `classifier-training/` so training and serving embed identically. Model files are downloaded to `models/minilm/` (gitignored) by `python -m app.embedder`, which the Docker build runs. The agent's system prompt instructs it to call `classify_description` automatically when a transaction is added without an explicit category.

Money formats to preserve when touching agent/formatting code: `MonthYear` is always `MM/YY` (e.g. `04/25`); transaction `Date` is `DD/MM/YY`; currency is always ₹ with Indian-style grouping (₹1,23,456.00), never "INR"/"Rs".

## Running services locally

Services always run as containers built locally: `docker compose up --build` (nginx on `:8502`). The root `.env` (template: `.env.example`) is the project's only env file; there are no per-service env files. email-ingest: `docker compose --profile cron run --rm -e DRY_RUN=1 email-ingest` (needs the `bank-extractor` model registered in the `ollama` service, see README).

The single root `.venv` (a conda env) is for the scripts — `db_backup/`, `classifier-training/`, `email-extractor-finetune/` — and the `run-budget-tracker-api` skill's sandboxed runs; there is no per-service virtualenv:

```bash
conda activate /Users/himanshusingh/Developer/budget-tracker/budget_tracker_api/.venv
```

`docker_push.sh <tag>` builds and pushes all service images to Docker Hub (`mariox1105/budget-tracker-{backend,frontend,agent,nginx,email-ingest}`) — this is used for deploying to the Raspberry Pi.

## Data scripts

`db_backup/` holds tooling for pulling the latest prod data snapshot down locally to test against — not a disaster-recovery mechanism for the Pi (it keeps its own Docker volume, unrelated to this repo). All paths resolve relative to the repo root, so scripts can be run from anywhere:

- `backup_to_s3.sh` is a reference copy of the script that runs nightly via cron on the Pi (`~/budget-tracker/budget-api-db-backup.sh`) — it `docker cp`s `budget.db` out of the running `backend-service` container and uploads it to `s3://budget-tracker-backups-358625410597/backups/backup_<timestamp>/budget.db`. Not meant to be run from a dev machine; the two copies aren't symlinked, keep them in sync by hand if you change one.
- `restore_latest_backup.py` pulls the most recent S3 backup and restores it into `backend-service/data/budget.db` (backing up the existing file first) and the `run-budget-tracker-api` skill's sandbox DB if present, then regenerates CSVs into `db_backup/csv_exports/`. Requires `aws login` to have been run locally first.

`classifier-training/` retrains the `classify.py` category model. `train.py` reads `db_backup/csv_exports/budget_tracker.csv` (regenerate it via `restore_latest_backup.py` first) and writes `classifier.joblib`/`label_encoder.joblib` straight into `backend-service/models/` — the directory the backend Docker image copies in, so no manual copying is needed to ship a retrained model. `test.py` sanity-checks predictions locally using the same load/predict path as `classify.py`. Retraining is manual only (no cron); a running backend-service needs a restart/redeploy to pick up a newly trained model, since `classify.py` caches it in-process.
