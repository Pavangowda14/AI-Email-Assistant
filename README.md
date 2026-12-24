# Email Agent

An AI agent with its own email address. Send it a question, attach documents if you
like, and it replies in the same thread with an answer grounded in those documents.
When a question needs current public information, it searches the web and cites its
sources.

## What it does

- Answers emails in the same thread, to everyone on the email
- Reads PDF and plain-text attachments (`.pdf` up to 1 MB, `.txt` / `.md` / `.csv` up to 200 KB)
- Can attach files it writes to the reply (up to 3): PDF, Word (`.docx`), PowerPoint (`.pptx`), Excel (`.xlsx`), CSV, HTML, `.txt` or `.md`
- Understands follow-ups: earlier messages in the thread, and files sent earlier
- Searches the web for current information and lists the sources it used
- Ignores automated mail, limits how many emails it answers, and replies politely
  when something goes wrong

## How it works

```
Email ─▶ AgentMail ─▶ webhook (FastAPI) ─▶ job in Postgres ─▶ queue (Redis)
                                                                   │
Reply ◀─ AgentMail ◀─ compose reply ◀─ AI agent (Gemini) ◀─ worker (Celery)
                                          │
                                          ├─ web search (Tavily)
                                          └─ earlier attachments (AgentMail)
```

1. AgentMail receives the email and calls the webhook.
2. The webhook checks the request, filters out automated mail, saves a job and queues it.
3. A worker fetches the email, its attachments and the thread history, and runs the agent.
4. The agent returns a structured reply; code adds the sources and signature and sends it.

## Tech stack

Python, FastAPI, Celery, Redis, Postgres, SQLAlchemy, Google ADK (Gemini), AgentMail,
Tavily.

## Project layout

```
app/
  main.py        FastAPI entry point
  config.py      settings from .env
  db.py          database engine and sessions
  models.py      the job table
  api/           webhook and health check
  worker/        Celery app, job processing, retries and sweeper
  agent/         the agent, its prompt, tools and output formatting
  services/      AgentMail, attachments, thread history, rate limits
```

## Run locally

Requires Python 3.12+, [uv](https://docs.astral.sh/uv/) and Docker.

```bash
cp .env.example .env    # then fill in the API keys
docker compose up -d    # Postgres and Redis
uv sync
uv run uvicorn app.main:app --reload --reload-dir app                             # web server
uv run celery -A app.worker.celery_app worker --beat --pool=solo --loglevel=info  # worker
```

The webhook must be reachable from the internet: expose port 8000 (for example with
ngrok) and register `https://<your-url>/webhooks/agentmail` in AgentMail for the
`message.received` event.

Check it: `curl http://localhost:8000/health`
