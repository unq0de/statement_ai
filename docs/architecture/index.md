---
layout: page
title: Architecture
permalink: /architecture/
---

Statement AI is one Django application with a Celery worker beside it. This page explains the components, the path of a request, the data model and the two main workflows.

## Components

| Component | Role |
| --- | --- |
| `web` | Django and Django REST Framework. Serves `/api/` and `/admin/`, validates input, authenticates JWTs, stores files and rows, and queues processing jobs. |
| `worker` | A Celery worker. It calls the AI, stores the results, sends emails and runs the scheduled jobs. It has two processes, so two statements are processed at the same time. |
| `redis` | Message broker for Celery (database `0`) and Django cache (database `1`). The cache holds rate-limit and failed-login counters. |
| `db` or Supabase | PostgreSQL. Stores users, statements, transactions, usage records, audit events and 2FA data. |
| `beat` | The same image as `web`. Celery beat starts the scheduled jobs: the cleanup every day at 03:00 UTC and the search for stuck statements every ten minutes. The worker runs them. |
| `media_data` volume | Uploaded PDFs under `statements/YYYY/MM/`. Shared by `web` and `worker`. |
| Google Gemini or Mistral | Receives the PDF and examples of the user's categories, and returns structured JSON. `AI_PROVIDER` decides which one; the other never receives anything. |

```text
 API client
     |  HTTP + JSON
     v
 +--------+   rows     +--------------+
 |  web   |----------->|  PostgreSQL  |<-----------+
 +--------+            +--------------+            |
     |  |     PDFs     +--------------+   PDFs     |  results
     |  +------------->| media volume |--------+   |
     |                 +--------------+        v   |
     |  jobs           +--------------+     +--------+  PDF    +-----------+
     +---------------->|    Redis     |---->| worker |-------->| Gemini or |
                       +--------------+     |        |<--------| Mistral   |
                              ^             +--------+  JSON   +-----------+
                              |  scheduled jobs
                          +--------+
                          |  beat  |
                          +--------+
```

The Django project is `statement_ai/`, and all application code is in one app, `statements/`. The [code tour](../development/index.md#code-tour) explains the files.

## Request pipeline

Requests pass three custom middlewares before they reach a view:

1. `RequestSizeLimitMiddleware` rejects oversized bodies with `413` before they are read.
2. `APIUsageTrackingMiddleware` stores one `APIUsageRecord` per request under `/api/` unless tracking is disabled or the request was rate-limited.
3. `APIRateLimitMiddleware` applies the global limit and the per-endpoint limit, and answers `429` before any view code runs. It also covers the admin login.

Authentication is `SecurityVersionJWTAuthentication`, an extension of SimpleJWT that also compares the token's `auth_version` with the user's current value and checks that its session still exists. Every view requires authentication by default, and the public endpoints opt out explicitly. A project-wide exception handler in `statements/exceptions.py` shapes error responses; see the [API reference](../api-reference/index.md#errors).

## Data model

| Model | Purpose |
| --- | --- |
| `BankStatement` | One uploaded PDF: owner, file, `uploaded_at`, `file_sha256` (unique per user), `processing_status`, `processing_error`, `error_code`, `retry_count`, `queued_at`, `processing_started_at`, `counted_month`, `is_processed`, `skipped_transactions`, `ai_evaluation`, and what is printed on the statement (period, balances, currency, bank). Deleting a row deletes the file through a signal. |
| `Account` | A bank account of the user: name, last four characters and keyed hash of the IBAN. Statements keep existing without it. |
| `DeletedStatement` | IDs of deleted statements, so clients can remove their copies. |
| `MonthlyUploadCount` | Statements per user and month, without failed ones. Independent of whether the statements still exist. |
| `Transaction` | One extracted transaction, belonging to a statement and deleted with it. |
| `OwnName` | A name the user confirmed as their own. |
| `CategoryRule` | The category a user wants for every transaction with a certain payee. Applied when a statement is stored, and sent to the AI as an example. |
| `APIUsageRecord` | One row per API request: route, method, status code, duration, request size. |
| `GeminiUsageRecord` | One row per call to the AI provider: provider, model, success or failure, tokens or pages, duration, error class. |
| `AuditEvent` | Security and data-change events with actor, target, outcome and details. |
| `UserSecuritySettings` | Per-user email confirmation state, 2FA flag, encrypted TOTP secrets, last used TOTP counter and `auth_version`. |
| `UserSession` | One login on one device: device name, last use and expiry. All its tokens carry its ID and stop working when the row is deleted. |
| `TwoFactorRecoveryCode` | Hashed recovery codes with a used timestamp. |
| `TwoFactorLoginChallenge` | Hashed one-time login challenges with expiry and a failed-attempt counter. |

Migrations are in `statements/migrations/`. Refresh-token revocation uses the tables of SimpleJWT's `token_blacklist` app; the tokens themselves are not stored. Migration `0009` adds a unique index, so one email address can belong to only one active account. Usage records and audit events keep their rows when a user is deleted; the user reference is set to null.

Transfers between own accounts are calculated in `transfers.py`. It always looks at all transactions of the user and starts from scratch, keeping only decisions of the user, so the result does not depend on the order of uploads. It runs in the same database transaction as the change that triggers it, while the user row is locked.

All changes to the data of one user lock that user row first, so they run one after the other. Changes of different users do not wait for each other.

Two details about `Transaction`: `transaction_type` has Django `choices`, but those are not enforced by the database, and `category` is a plain text field (maximum 60 characters, default `Uncategorized`). `services.py` enforces both lists before anything is stored.

## Technology

| Layer | Technology |
| --- | --- |
| Framework | Django 5.2 LTS, Django REST Framework |
| Authentication | `djangorestframework-simplejwt`, `pyotp`, `cryptography` (Fernet) |
| Background jobs | Celery 5 with Redis |
| Cache | `django-redis`, with an in-process fallback in development |
| Database | PostgreSQL 15 through `psycopg2-binary` |
| AI | Google Gemini through the `google-genai` SDK, or the Mistral API through `httpx2` |
| Cross-origin requests | `django-cors-headers` |
| Runtime | Python 3.13, Docker, Docker Compose |

## Main workflows

### Sign up and log in

```text
Client                         API                          Email
  | POST /auth/register/        |                             |
  |---------------------------->| link with uid + token ----->|
  |<-- 201 (account inactive) --|                             |
  | POST /auth/register/confirm/|                             |
  |---------------------------->|                             |
  |<-- 200 (account active) ----|                             |
  | POST /auth/login/           |                             |
  |---------------------------->|                             |
  |<-- access + refresh --------|   (no 2FA)                  |
  |<-- mfa_required + challenge-|   (2FA enabled)             |
  | POST /auth/login/2fa/       |                             |
  |---------------------------->|                             |
  |<-- access + refresh --------|                             |
```

The request and response of every step are in the [authentication reference](../api-reference/authentication.md).

### Statement processing

```text
Client            web                Redis        worker            AI          PostgreSQL
  | POST upload    |                   |             |                 |             |
  |--------------->| validate; create statement (pending) ----------------------->  |
  |                | enqueue (after the DB commit) -->|                 |             |
  |<-- 202 + status_url                |             |                 |             |
  |                |                   |-- deliver ->| status=processing ------->    |
  |                |                   |             |-- PDF + prompt->|             |
  |                |                   |             |<---- JSON ------|             |
  |                |                   |             | replace transactions, save evaluation
  |                |                   |             | status=completed ---------->  |
  | GET status ... |  (repeat until completed or failed)                            |
```

Step by step:

1. **Validation.** The API checks content type, file signature and size, and refuses a file whose SHA-256 the user already has. If `AI_MONTHLY_LIMIT_PER_USER` is set, it checks the monthly counter while holding a row lock on the user, so concurrent uploads cannot slip past the cap.
2. **Storage and queueing.** The file is saved, a `BankStatement` row is created as `pending`, and the Celery task is queued only after the database transaction commits. If queueing fails, the statement is marked `failed` and the client gets a `503`.
3. **Extraction.** The worker sets the status to `processing`, reads the PDF and sends the raw bytes to the AI with a fixed instruction, a JSON schema and, in a separate part, the user's earlier category decisions as examples. There is no local PDF parsing or OCR. Gemini needs one request. Mistral needs two: text recognition turns the PDF into text, and a chat model turns the text into data. If no text is found, the second request is not sent, so the model cannot invent a statement. Each statement has a timeout, and the task has a hard time limit.
4. **Parsing and storage.** The reply is parsed as JSON and each row is validated on its own; unusable rows are skipped and counted. In one database transaction, the statement's existing transactions are replaced and the evaluation is saved. The user's category rules are applied, and corrections of replaced transactions are carried over to the new ones with the same date and amount. The user row is locked meanwhile, so a rule saved at the same moment is not missed.
5. **Completion.** The status becomes `completed`.
6. **Failure.** Temporary errors (timeouts, an overloaded AI, lost connections) trigger up to three retries with exponential backoff and jitter. Any other error, or the last failed retry, sets the status to `failed` with an `error_code` and gives the statement back to the monthly limit. A job for a statement that is already `completed` exits immediately. Every call to the AI, successful or not, is recorded in `GeminiUsageRecord` when tracking is on, so a statement that needed retries has several records.

Jobs are acknowledged late and rejected on worker loss, so a job whose worker dies is redelivered.

## Related pages

- [Features](../features/index.md)
- [Development](../development/index.md)
- [Deployment](../deployment/index.md)
- [Security and privacy](../security/index.md)
