---
layout: page
title: Development
permalink: /development/
---

This page is for people who want to change the code.

## Environment

Set up `.env` as in [Getting started](../getting-started/index.md), then start with both Compose files:

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
```

The project directory is mounted into the containers and `web` reloads on changes. The Celery worker does not reload by itself. After changing task or service code, restart it:

```bash
docker compose restart worker
```

## Useful commands

```bash
# logs
docker compose logs -f web
docker compose logs -f worker
docker compose logs -f beat

# Django shell and migrations
docker compose exec web python manage.py shell
docker compose exec web python manage.py makemigrations
docker compose exec web python manage.py migrate

# run the retention cleanup now
docker compose exec worker python manage.py delete_expired_data
```

The containers run with user ID 1000. If your own user has a different ID, `makemigrations` cannot write into your folder; run it outside the container.

After adding a migration, either run `migrate` as shown, or run the `up` command from the top of this page again; the `migrate` service applies pending migrations on start.

## Tests

The tests are in `statements/tests/`, one file per topic. `manage.py test` always uses `statement_ai/settings_test.py`, which forces a local PostgreSQL and replaces Redis, the AI and the mail server. So a loaded `.env` cannot point the tests at a hosted database.

```bash
export POSTGRES_HOST=localhost POSTGRES_USER=... POSTGRES_PASSWORD=... POSTGRES_DB=...
python manage.py test
```

These commands need the Python packages from [Running without Docker](../installation/index.md#running-without-docker) and a PostgreSQL user that may create databases. With the development containers, run `docker compose exec web python manage.py test` instead.

While you work on one topic, run only its file, class or test:

```bash
python manage.py test statements.tests.test_transactions
python manage.py test statements.tests.test_transactions.OrderTests
```

The tests cover:

- registration, email confirmation, resend and password policy
- password reset and token revocation
- two-factor setup, login, recovery codes, lockout and global disabling
- login with username or email address
- rate limits and the failed-login cooldown
- API usage tracking and the audit log
- upload validation and queueing, the monthly limit, and AI usage records
- both AI providers with simulated answers, and that the one not chosen is never called
- the processing task
- data isolation between users, bulk deletion, and transaction filtering and sorting
- account takeover, reactivation, token reuse and admin login
- removal of files on every kind of deletion
- malformed AI output, timeouts and stuck jobs
- duplicates, retries and the monthly usage
- corrected categories and what survives processing again
- the category examples sent to the AI, and doubtful categories
- finding changes, error codes, completeness of export and account deletion
- account numbers, own accounts and transfers between them
- requests of one user that run at the same moment
- production settings that must stop the start

## Test PDFs

`tools/generate_test_statement_pdfs.py` writes synthetic statement PDFs to a git-ignored `testdata/` directory, so you can test uploads without real financial documents. `statement_malformed.pdf` is not a PDF and must be refused by the API. `statement_invalid.pdf` is a real PDF without a bank statement: the upload is accepted, and processing should fail with `not_a_statement`.

```bash
python3 tools/generate_test_statement_pdfs.py
```

## Linting

`ruff check .` runs the linter; the rules, including security checks, are in `ruff.toml`. Install it with `pip install ruff`.

## Dependencies

`requirements.in` lists direct dependencies. `requirements.txt` is generated from it with exact versions and hashes. After changing `requirements.in`:

```bash
uv pip compile requirements.in --python-version 3.13 --generate-hashes -o requirements.txt
```

Dependabot proposes weekly updates for Python packages, base images and GitHub Actions.

## Continuous integration

| Workflow | Trigger | What it does |
| --- | --- | --- |
| `tests.yml` | Push to `main`, every pull request, weekly | Tests, linter, missing migrations, `check --deploy`, known vulnerabilities, and an image build that checks for secrets and root. |
| `codacy.yml` | Push and pull request to `main`, plus a weekly schedule | Codacy security scan, uploaded as SARIF. |
| `pages.yml` | Push to `main`, or manually | Builds `docs/` with Jekyll and deploys it to GitHub Pages. |

## Debugging

Logs go to stdout. Failed calls to the AI and processing exceptions are logged with tracebacks by `worker`. For a statement that ends up `failed`, read `docker compose logs worker` and open the AI usage records in the admin, where `error_type` holds the exception class. With `DEBUG=1`, outgoing emails are printed in the `worker` log.

## Code tour

```text
statement_ai/                    Django project
├── settings.py                  All configuration, env parsing, production checks, rate limits
├── settings_test.py             Settings for the test suite
├── urls.py                      /api/, /health/ and, if enabled, /admin/
├── celery.py                    Celery app, reads the CELERY_* settings
└── wsgi.py
statements/                      The application
├── models.py                    Statements, transactions, usage, audit and 2FA models
├── views/                       API views: accounts (login), bank_accounts, own_names, two_factor, statements, transactions, health, errors
├── query_params.py              Checked query parameters
├── urls.py                      Route table for /api/
├── serializers.py               Serializers, login and refresh logic
├── extraction.py                Instructions, answer format and errors for every AI
├── mistral.py                   The two requests to Mistral
├── services.py                  Gemini request, validation and storage of the answer
├── account_numbers.py           IBAN check, keyed hash and masking
├── accounts.py                  Finds or creates the account of a statement
├── categories.py                Corrected categories and rules per payee
├── transfers.py                 Transfers between own accounts
├── tasks.py                     Processing, emails and scheduled jobs
├── signals.py                   File removal, token storage, end of confirmation and of sessions
├── tokens.py                    Email confirmation tokens
├── sessions.py                  Login sessions and the refresh grace period
├── admin_auth.py                Admin login with second factor
├── pagination.py                Page size
├── two_factor.py                TOTP, recovery codes, challenges, token issuing
├── authentication.py            JWT authentication with the auth_version check
├── middleware.py                Request size, usage tracking and rate limiting
├── throttles.py                 Rate limit counters and failure caps
├── exceptions.py                Project-wide DRF exception handler
├── password_validators.py       Special-character validator
├── audit.py                     Audit event helper
├── usage.py                     Lock per user, monthly count, file checksum
├── email_utils.py               Text and HTML email sending
├── admin.py                     Read-only admin for usage and audit data
├── tests/                       Test suite
├── management/commands/
│   ├── delete_expired_data.py   Retention cleanup
│   └── hash_statement_files.py  Checksums for files from older versions
└── migrations/                  Database schema
templates/emails/                Subject, text and HTML templates for confirmation and reset mails
docker/                          Container health check
tools/                           Synthetic test PDF generator
docs/                            This documentation
```

A good order for reading the code: `urls.py`, then the file in `views/` for the endpoint you care about, then `services.py` and `tasks.py` for the processing pipeline, and `middleware.py` for what happens before a view runs.

## Rules for changes

**Changing data of a user.** Open a transaction and call `lock_user()` first. Two requests of the same user then run one after the other, and all code takes its locks in the same order, which prevents deadlocks. If the change can affect transfers between own accounts, call `recalculate_transfers()` before the transaction ends.

**A new endpoint.** Filter by `request.user`, so data of others looks like missing data. Give every error a `code`, and record changes with `record_audit_event()`. If it is expensive or can be abused, add a limit to `API_RATE_LIMITS` and to `endpoint_rules` in `middleware.py`. Describe it in the API reference, in the overview there and in the README.

**A new setting.** Read it in `settings.py` and stop the start if the value is unsafe. Add it to the list in `docker-compose.yml`, otherwise it never reaches the containers, and to [Configuration](../configuration/index.md). Add it to `.env.example` if many people will change it.

**New personal data.** Include it in the export, and make sure that deleting the account deletes it. Tests check both.

**Language.** Code, comments, messages, emails and documentation are in English.

## Working on the documentation

The `docs/` directory is a Jekyll site built by `pages.yml` and published with GitHub Pages. The page title comes from the front matter, so the text starts without a heading. Link to other pages with relative paths to the `.md` file, such as `../configuration/index.md#rate-limits`; they work on GitHub and on the website. The navigation is defined by `header_pages` in `docs/_config.yml`.

Every fact has one home: settings and limits in Configuration, endpoints in the API reference. Link to them instead of repeating them.

## Related pages

- [Architecture](../architecture/index.md)
- [Configuration](../configuration/index.md)
- [Troubleshooting](../troubleshooting/index.md)
