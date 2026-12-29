<div align="center">

# Statement AI

**A REST API that turns bank statement PDFs into categorized transactions, using Google Gemini or Mistral**

<p>
  <img src="https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white" alt="Python 3.13" />
  <img src="https://img.shields.io/badge/Django-5.2%20LTS-092E20?logo=django&logoColor=white" alt="Django 5.2 LTS" />
  <img src="https://img.shields.io/badge/PostgreSQL-15-4169E1?logo=postgresql&logoColor=white" alt="PostgreSQL 15" />
  <img src="https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white" alt="Docker Compose" />
  <img src="https://img.shields.io/badge/License-MIT-green" alt="MIT License" />
</p>

[Quick start](#quick-start) ·
[Features](#features) ·
[API](#api-at-a-glance) ·
[Documentation](#documentation) ·
[Security](docs/security/index.md)

</div>

## Overview

Upload a bank statement as a PDF, in any language. Statement AI has Google Gemini or Mistral read it, checks the answer and stores every transaction as structured data:

```json
{
  "id": 12,
  "date": "2026-10-05",
  "payee_payer": "Supermarket",
  "description": "Weekly groceries",
  "amount": "-65.40",
  "transaction_type": "CARD_PAYMENT",
  "category": "Groceries & Food"
}
```

It is a backend for developers who build budgeting apps, finance dashboards or data pipelines. There is no web interface.

> [!IMPORTANT]
> Every uploaded PDF is sent in full to the AI provider you choose. What it may do with the file depends on your plan and settings there. Read [Third-party data transfer](docs/security/index.md#third-party-data-transfer) before you use real bank statements.

## Features

### Statements

- PDF upload up to 10 MB, with checks of type, content and size
- Background processing with a status you can follow
- Automatic retries after temporary errors, retries on request, and detection of stuck jobs
- Error codes that tell the client why a statement failed and whether another try helps
- The same file is never processed twice
- Clients can ask what changed since their last visit
- List, filter and sort statements, and download the original PDF
- Delete one statement or all of them, including the files

### AI extraction

- Date, counterparty, description, amount, type and category of every transaction
- 15 categories and 8 transaction types
- A summary of up to three sentences for each statement
- Period, balances, currency and bank, and a check that the balances add up
- English results, whatever language the statement uses
- Every row is checked before it is stored, and skipped rows are reported
- Choice between Google Gemini and Mistral with its EU endpoint

### Transactions

- One list across all statements
- Text search, and filters by statement, account, date and category
- Corrected categories, also as a rule for all transactions of a payee
- Doubtful categories are marked, and the AI learns from the corrections of the same user
- Several bank accounts, recognized without storing the account number
- Transfers between own accounts are recognized or suggested, so they do not count as spending
- Sorting by date or amount
- Paging

### Accounts and security

- Registration with email confirmation, and a new link on request
- Login by username or email, with short-lived access tokens and refresh tokens that are replaced at every use
- List of devices, and logout from one or all of them
- Password reset by email, and configurable password rules
- Two-factor authentication with an authenticator app and recovery codes
- Rate limits, and login blocks after repeated failures
- Strict separation of users

### Privacy

- Export of all personal data as JSON
- Deletion of the whole account with all statements and files
- Automatic deletion after a retention period you choose
- Files stored under random names, available only after login

### Operations

- Audit log of security events and data changes
- Usage records for API requests and calls to the AI, including tokens
- Optional monthly upload limit per user
- Optional admin interface that supports two-factor authentication
- Health check, plain-text or HTML emails, daily cleanup
- Included PostgreSQL container or hosted Supabase database
- Refuses to start in production with missing or unsafe settings

**Not included:** creating single transactions, totals or budgets, and reading PDFs without an external AI. The [features page](docs/features/index.md) describes everything in detail.

## Quick start

You need Docker with Docker Compose and a [Gemini API key](https://aistudio.google.com/apikey) or a [Mistral API key](docs/installation/index.md#switching-to-mistral).

**1. Get the code**

```bash
git clone https://github.com/unq0de/statement_ai.git
cd statement_ai
cp .env.example .env
```

**2. Set four values in `.env`**

| Variable | Value |
| --- | --- |
| `SECRET_KEY` | output of `python3 -c "import secrets; print(secrets.token_urlsafe(50))"` |
| `DEBUG` | `1`, for local use only |
| `GEMINI_API_KEY` | your key |
| `POSTGRES_PASSWORD` | any password you choose |

**3. Start it and check it**

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
curl http://localhost:8001/health/
```

The answer `{"status": "ok"}` means it is running.

**Next:**

1. [Create a user and upload your first statement](docs/getting-started/index.md#step-3-create-a-user-and-log-in).
2. [Connect your own app](docs/client-guide/index.md).
3. [Deploy it for real users](docs/deployment/index.md). Do not use this local setup for that.

## How it works

```mermaid
flowchart LR
    client([Client]) -->|HTTP + JSON| web[web<br/>Django API]
    web --> db[(PostgreSQL)]
    web -->|PDF| files[(File volume)]
    web -->|job| redis[(Redis)]
    beat[beat<br/>scheduler] -->|daily cleanup| redis
    redis --> worker[worker<br/>Celery]
    files -->|PDF| worker
    worker <-->|PDF / JSON| ai([Google Gemini or Mistral])
    worker -->|transactions| db
```

The API stores the PDF, queues a job and answers at once. A worker sends the file to the AI, checks each returned row and saves the result. The client asks for the status until the statement is completed.

## API at a glance

All paths start with `/api`. Registration, login, token refresh and password reset are public; everything else needs an access token.

| Area | Endpoints |
| --- | --- |
| [Registration](docs/api-reference/authentication.md#register) | `POST /auth/register/`<br>`POST /auth/register/confirm/`<br>`POST /auth/register/resend-confirmation/` |
| [Login](docs/api-reference/authentication.md#log-in) | `POST /auth/login/`<br>`POST /auth/login/2fa/`<br>`POST /auth/refresh/`<br>`POST /auth/logout/` |
| [Sessions](docs/api-reference/authentication.md#list-sessions) | `GET /auth/sessions/`<br>`DELETE /auth/sessions/<id>/` |
| [Password reset](docs/api-reference/authentication.md#request-a-password-reset) | `POST /auth/password-reset/`<br>`POST /auth/password-reset/confirm/` |
| [Two-factor authentication](docs/api-reference/authentication.md#two-factor-status) | `GET /auth/2fa/`<br>`POST /auth/2fa/setup/`<br>`POST /auth/2fa/enable/`<br>`POST /auth/2fa/disable/`<br>`POST /auth/2fa/recovery-codes/` |
| [Statements](docs/api-reference/statements.md) | `POST /statements/upload/`<br>`GET /statements/`<br>`GET, PATCH, DELETE /statements/<id>/`<br>`GET /statements/<id>/status/`<br>`POST /statements/<id>/retry/`<br>`GET /statements/<id>/file/`<br>`GET /statements/analytics/`<br>`DELETE /statements/delete-all/` |
| [Monthly usage](docs/api-reference/statements.md#monthly-usage) | `GET /usage/` |
| [Transactions](docs/api-reference/transactions.md) | `GET /transactions/`<br>`GET, PATCH /transactions/<id>/` |
| [Category rules](docs/api-reference/transactions.md#category-rules) | `GET /category-rules/`<br>`DELETE /category-rules/<id>/` |
| [Bank accounts](docs/api-reference/accounts.md) | `GET, POST /accounts/`<br>`GET, PATCH, DELETE /accounts/<id>/` |
| [Own names](docs/api-reference/transactions.md#own-names) | `GET, POST /own-names/`<br>`DELETE /own-names/<id>/` |
| [Account and privacy](docs/api-reference/account.md) | `GET /auth/export/`<br>`DELETE /auth/account/` |

`GET /health/` is outside `/api` and needs no login. The [API reference](docs/api-reference/index.md) has requests, responses and errors for every endpoint.

## Documentation

Read it here or on the [documentation website](https://unq0de.github.io/statement_ai/).

| Page | Answers |
| --- | --- |
| [Getting started](docs/getting-started/index.md) | How do I process my first statement? |
| [Features](docs/features/index.md) | What can it do, and what not? |
| [Building a client](docs/client-guide/index.md) | How do I connect my own app or website? |
| [API reference](docs/api-reference/index.md) | How do I call an endpoint? |
| [Configuration](docs/configuration/index.md) | Which settings and limits are there? |
| [Installation](docs/installation/index.md) | How do I choose a database, update, or run it without Docker? |
| [Deployment](docs/deployment/index.md) | How do I run it for real users, back it up and monitor it? |
| [Security and privacy](docs/security/index.md) | How is data protected, and what are the limits? |
| [Architecture](docs/architecture/index.md) | How is it built? |
| [Development](docs/development/index.md) | How do I change the code and run the tests? |
| [Troubleshooting](docs/troubleshooting/index.md) | Why does it not work? |

## Development

With the containers from the quick start running:

```bash
docker compose exec web python manage.py test
```

The tests never contact an AI, Supabase or a mail server. [Development](docs/development/index.md) covers the setup, the linter and a tour of the code.

## License

[MIT](LICENSE). Questions and bug reports are welcome as [GitHub issues](https://github.com/unq0de/statement_ai/issues).
