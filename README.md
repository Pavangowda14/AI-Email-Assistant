# DwellFi Email Agent

An AI agent with its own email address. Email it a question, attach documents if you like,
and it replies in the same thread with an answer grounded in those documents.

Agent address: `pavan-1401@agentmail.to`

## Status

Work in progress. Built step by step:

- [x] Project skeleton: FastAPI, settings, Postgres and Redis via Docker
- [x] AgentMail webhook with signature verification, replying in the same thread
- [x] Google ADK agent (Gemini) with structured replies, guardrails and model fallback
- [x] PDF and plain-text attachments (.pdf up to 1 MB, .txt/.md/.csv up to 200 KB, max 3)
- [x] Job table in Postgres with idempotency, Celery worker, retries and a stuck-job sweeper
- [x] Thread history loaded from AgentMail for each follow-up (no memory in the worker)
- [x] Tools: web search (Tavily) with cited sources, and reading files from earlier emails
- [ ] Docker image, demo

## Project layout

```
app/
  main.py        FastAPI entry point
  config.py      settings from environment / .env
  db.py          SQLAlchemy engine and sessions
  api/           HTTP routes (health, webhooks)
  worker/        Celery app and tasks
  agent/         LLM agent and its tools
  services/      AgentMail client, attachments, thread history
```

## Run locally

Requires Python 3.12, [uv](https://docs.astral.sh/uv/) and Docker.

```bash
cp .env.example .env          # then fill in the values
docker compose up -d          # Postgres (with pgvector) and Redis
uv sync
uv run uvicorn app.main:app --reload --reload-dir app                       # web server
uv run celery -A app.worker.celery_app worker --beat --pool=solo --loglevel=info  # worker
```

Check it: `curl http://localhost:8000/health`
