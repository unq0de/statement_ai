<div align="center">

# Statement AI

### A REST API that reads bank statement PDFs with Google Gemini and stores categorized transactions

<p>
  <img src="https://img.shields.io/badge/python-3.13-blue?logo=python&logoColor=white" alt="Python" />
  <img src="https://img.shields.io/badge/django-5.2%20LTS-092E20?logo=django&logoColor=white" alt="Django" />
  <img src="https://img.shields.io/badge/AI-Google%20Gemini-8E75B2?logo=googlegemini&logoColor=white" alt="Gemini" />
  <img src="https://img.shields.io/badge/queue-Celery%20%2B%20Redis-37814A?logo=celery&logoColor=white" alt="Celery and Redis" />
  <img src="https://img.shields.io/badge/database-PostgreSQL%2015-336791?logo=postgresql&logoColor=white" alt="PostgreSQL" />
  <img src="https://img.shields.io/badge/license-MIT-green" alt="License" />
</p>

[Documentation](https://unq0de.github.io/statement_ai/) •
[API reference](docs/api-reference/index.md) •
[Configuration](docs/configuration/index.md) •
[Security](docs/security/index.md) •
[Deployment](docs/deployment/index.md)

</div>

## What it does

You upload a PDF bank statement. A background worker sends it to Google Gemini, which extracts and categorizes every transaction and writes a summary of up to three sentences. You read the result through a REST API.

- Registration with email confirmation, JWT login with revocable tokens, optional two-factor authentication
- PDF upload up to 10 MB, processed in the background with a visible status
- Transactions with search, filters and paging
- PDF download, JSON export, deletion of statements or the whole account
- Automatic deletion after a configurable retention period
- Rate limits, audit log and usage records

It does not parse PDFs locally, does not let you edit transactions, and does not calculate statistics.

> **Your PDFs leave your server.** Every uploaded statement is sent in full to Google. What Google does with it depends on your Gemini plan. Read the [Gemini API terms](https://ai.google.dev/gemini-api/terms) before using real bank statements.

## Quick start (local development)

You need Docker with Docker Compose and a [Gemini API key](https://aistudio.google.com/apikey).

```bash
git clone https://github.com/unq0de/statement_ai.git
cd statement_ai
cp .env.example .env && chmod 600 .env
```

Set these values in `.env`:

| Variable | Value |
| --- | --- |
| `SECRET_KEY` | output of `python3 -c "import secrets; print(secrets.token_urlsafe(50))"` |
| `DEBUG` | `1` (local development only) |
| `GEMINI_API_KEY` | your key |
| `POSTGRES_PASSWORD` | any password you choose |

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
curl -i http://localhost:8001/api/statements/
```

`401 Unauthorized` is the expected answer: the API is running and asks for a login. Continue with [Getting started](docs/getting-started/index.md) to register a user and upload a first statement.

For real users, use `docker-compose.yml` alone with `DEBUG=0` and read [Deployment](docs/deployment/index.md) first.

## How it works

```text
Client ──▶ web (Django, gunicorn) ──▶ PostgreSQL
             │        │
             │        └─▶ media volume (PDFs)
             └─▶ Redis ──▶ worker (Celery) ──▶ Google Gemini
                   ▲
                 beat (daily cleanup, stuck jobs)
```

The [Architecture](docs/architecture/index.md) page explains the components, the data model and the workflows.

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install --require-hashes -r requirements.txt && pip install ruff
export POSTGRES_HOST=localhost POSTGRES_USER=... POSTGRES_PASSWORD=...
python manage.py test
ruff check .
```

The tests need a local PostgreSQL. They never use Supabase, Gemini or a mail server, whatever your environment says. See [Development](docs/development/index.md).

## License

MIT. See [LICENSE](LICENSE). Questions and bug reports: [GitHub issues](https://github.com/unq0de/statement_ai/issues).
