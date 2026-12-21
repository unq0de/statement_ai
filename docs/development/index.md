---
layout: page
title: Development
permalink: /development/
---

# Development

This page is for people who want to work on the code: the development environment, useful commands, tests, CI and a tour of the repository.

## Environment

Use both Compose files, with `DEBUG=1`:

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
docker compose exec web python manage.py makemigrations  # needs write access for uid 1000
docker compose exec web python manage.py migrate

# run the retention cleanup now
docker compose exec worker python manage.py delete_expired_data
```

After adding a migration, either run `migrate` as shown, or run the `up` command from the top of this page again; the `migrate` service applies pending migrations on start.

## Tests

The tests are in `statements/tests/`, one file per topic. `manage.py test` always uses `statement_ai/settings_test.py`, which forces a local PostgreSQL and replaces Redis, Gemini and the mail server. So a loaded `.env` cannot point the tests at a hosted database.

```bash
export POSTGRES_HOST=localhost POSTGRES_USER=... POSTGRES_PASSWORD=... POSTGRES_DB=...
python manage.py test
```

With the development Compose files: `docker compose exec web python manage.py test`.

The tests cover:

- registration, email confirmation, resend and password policy
- password reset and token revocation
- two-factor setup, login, recovery codes, lockout and global disabling
- rate limits and the failed-login cooldown
- API usage tracking and the audit log
- upload validation and queueing, the monthly limit, and Gemini usage records
- the processing task
- data isolation between users, bulk deletion, and transaction filtering and sorting
- account takeover, reactivation, token reuse and admin login
- removal of files on every kind of deletion
- malformed AI output, timeouts and stuck jobs
- production settings that must stop the start

## Test PDFs

`tools/generate_test_statement_pdfs.py` writes synthetic statement PDFs to a git-ignored `testdata/` directory, so you can test uploads without real financial documents:

```bash
python tools/generate_test_statement_pdfs.py
```

## Linting, formatting and builds

`ruff check .` runs the linter; the rules, including security checks, are in `ruff.toml`.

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

Logs go to stdout. Failed Gemini calls and processing exceptions are logged with tracebacks by `worker`. For a statement stuck in `failed`, read `docker compose logs worker` and open the Gemini usage records in the admin, where `error_type` holds the exception class. With `DEBUG=1`, outgoing emails are printed in the `worker` log.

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
├── views/                       API views: accounts, two_factor, statements, health
├── urls.py                      Route table for /api/
├── serializers.py               Serializers, login and refresh logic
├── services.py                  Gemini request, validation and storage of the answer
├── tasks.py                     Processing, emails and scheduled jobs
├── signals.py                   File removal, token storage, end of confirmation
├── tokens.py                    Email confirmation tokens
├── admin_auth.py                Admin login with second factor
├── pagination.py                Page size
├── two_factor.py                TOTP, recovery codes, challenges, token issuing
├── authentication.py            JWT authentication with the auth_version check
├── middleware.py                Request size, usage tracking and rate limiting
├── throttles.py                 Rate limit counters and failure caps
├── exceptions.py                Project-wide DRF exception handler
├── password_validators.py       Special-character validator
├── audit.py, usage.py           Audit event helper, monthly window helper
├── email_utils.py               Text and HTML email sending
├── admin.py                     Read-only admin for usage and audit data
├── tests/                       Test suite
├── management/commands/
│   └── delete_expired_data.py   Retention cleanup
└── migrations/                  Database schema
templates/emails/                Subject, text and HTML templates for confirmation and reset mails
docker/                          Container health check
tools/                           Synthetic test PDF generator
docs/                            This documentation
```

A good order for reading the code: `urls.py`, then the file in `views/` for the endpoint you care about, then `services.py` and `tasks.py` for the processing pipeline, and `middleware.py` for what happens before a view runs.

## Working on the documentation

The `docs/` directory is a Jekyll site built by `pages.yml` and published with GitHub Pages. Internal links use the `relative_url` filter, and the navigation is defined by `header_pages` in `docs/_config.yml`. Keep the pages in step with the code, especially the API reference and the configuration tables.

## Related pages

- [Architecture]({{ '/architecture/' | relative_url }})
- [Configuration]({{ '/configuration/' | relative_url }})
- [Troubleshooting]({{ '/troubleshooting/' | relative_url }})
