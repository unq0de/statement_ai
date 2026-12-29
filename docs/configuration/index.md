---
layout: page
title: Configuration
permalink: /configuration/
---

This page is the complete reference for settings, limits and fixed values. Other pages link here instead of repeating the numbers.

Settings are environment variables. With Docker Compose you put them in `.env`, and Compose passes them to the `web`, `migrate`, `worker` and `beat` containers. `.env.example` contains the ones you are most likely to change. After changing `.env`, run the `up` command again to apply it.

Put a value that contains `$` in single quotes, for example `EMAIL_HOST_PASSWORD='pa$word'`. Otherwise Compose replaces the part after the `$`.

For switches, `1`, `true`, `yes` and `on` mean on. Any other value means off.

## Core

| Variable | Default | Description |
| --- | --- | --- |
| `SECRET_KEY` | none | Always required. Signs all tokens. Values published in this repository are refused, and with `DEBUG=0` it needs at least 32 characters. |
| `DEBUG` | `0` | `1` is for local development only: every host and CORS origin is allowed, emails go to the worker log, and error pages show internals. |
| `ADMIN_ENABLED` | same as `DEBUG` | Serves the Django admin at `/admin/`. It can reach all data, so switch it on deliberately and enable 2FA for every admin account. |
| `ALLOWED_HOSTS` | empty | Comma-separated hostnames. Required when `DEBUG=0`; `*` is refused. |
| `CORS_ALLOWED_ORIGINS` | empty | Comma-separated addresses of websites that may call the API from a browser, with `https://` and without a path or a slash at the end: `https://app.example.com`. Only read when `DEBUG=0`. Mobile apps and servers do not need it. |
| `NUM_PROXIES` | `0` | Number of trusted reverse proxies in front of the API. At `0` the connection's remote address is used and `X-Forwarded-For` is ignored. Above `0`, `X-Forwarded-For` and `X-Forwarded-Proto` are trusted, so the proxy must set both itself. |
| `SECURE_SSL_REDIRECT` | on when `DEBUG=0` | Redirects HTTP to HTTPS, except `/health/`. |
| `SECURE_HSTS_SECONDS` | one year when `DEBUG=0` | Browsers then refuse plain HTTP for this host. |

## AI

| Variable | Default | Description |
| --- | --- | --- |
| `AI_PROVIDER` | `gemini` | Which AI reads the statements: `gemini` (Google) or `mistral`. Applies to the whole server. There is no automatic change to the other one. |
| `AI_TIMEOUT_SECONDS` | `180`, with Mistral `600` | Gives up on a statement after this time, at most `3000`. Long statements take longer: raise it if they fail with `timeout`. Formerly `GEMINI_TIMEOUT_SECONDS`, which still works. |
| `AI_MONTHLY_LIMIT_PER_USER` | `0` | Statements per user and calendar month (UTC). `0` means no limit. Deleting statements does not reset the count; statements that fail are not counted. Formerly `GEMINI_MONTHLY_LIMIT_PER_USER`, which still works. |

### Gemini

| Variable | Default | Description |
| --- | --- | --- |
| `GEMINI_API_KEY` | none | Key from [Google AI Studio](https://aistudio.google.com/apikey). Required with `AI_PROVIDER=gemini` when `DEBUG=0`; without it, processing fails. |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Model that reads the statements. |

### Mistral

| Variable | Default | Description |
| --- | --- | --- |
| `MISTRAL_API_KEY` | none | Key from the [Mistral console](https://console.mistral.ai/). Required with `AI_PROVIDER=mistral` when `DEBUG=0`; without it, processing fails. |
| `MISTRAL_OCR_MODEL` | `mistral-ocr-latest` | Turns the PDF into text. Billed by page. |
| `MISTRAL_MODEL` | `mistral-small-latest` | Turns the text into transactions. Billed by token. |
| `MISTRAL_BASE_URL` | `https://api.eu.mistral.ai` | The EU endpoint, which costs 10% more per token. Read [Third-party data transfer](../security/index.md#third-party-data-transfer) before you use another one. Must start with `https://`. |

See [Switching to Mistral](../installation/index.md#switching-to-mistral).

## Redis and Celery

| Variable | Default | Description |
| --- | --- | --- |
| `REDIS_URL` | none (Compose: `redis://redis:6379/1`) | Django cache, used for rate limits and failed-login counters. Required when `DEBUG=0`. If unset in development, an in-process cache is used. |
| `CELERY_BROKER_URL` | `redis://redis:6379/0` | Celery broker. |

## Web server

The `web` container runs gunicorn. These variables are read by the container start command, not by `statement_ai/settings.py`:

| Variable | Default | Description |
| --- | --- | --- |
| `GUNICORN_WORKERS` | `3` | Number of gunicorn worker processes. |
| `GUNICORN_THREADS` | `4` | Threads per worker process. |
| `GUNICORN_TIMEOUT` | `60` | Worker timeout in seconds. |
| `GUNICORN_EXTRA_ARGS` | empty | Additional gunicorn arguments. |

## Database

| Variable | Default | Description |
| --- | --- | --- |
| `DB_ENGINE` | `local` | `local` uses the Compose `db` container, which also needs `COMPOSE_PROFILES=local-db`. `supabase` uses a hosted Supabase database. |
| `POSTGRES_HOST` | `db` | Used only for `DB_ENGINE=local`. Compose sets `db` for the containers regardless, so this matters only outside Compose. |
| `POSTGRES_PORT` | `5432` | Same rule as `POSTGRES_HOST`. |
| `POSTGRES_DB` | `statement_ai_db` | Database name. Also used to initialize the `db` container. |
| `POSTGRES_USER` | `statement_ai_user` | Database user. |
| `POSTGRES_PASSWORD` | none | Database password. Required when `DEBUG=0`. |
| `SUPABASE_DB_HOST` | none | Required with `DB_ENGINE=supabase` when `DEBUG=0`. |
| `SUPABASE_DB_PORT` | `5432` | `5432` direct, `6543` for the transaction pooler. |
| `SUPABASE_DB_NAME` | `postgres` | Database name. |
| `SUPABASE_DB_USER` | none | Required with `DB_ENGINE=supabase` when `DEBUG=0`. |
| `SUPABASE_DB_PASSWORD` | none | Required with `DB_ENGINE=supabase` when `DEBUG=0`. |
| `SUPABASE_DB_SSLMODE` | `require` | `require` encrypts the connection but does not check who answers. |
| `SUPABASE_DB_SSLROOTCERT` | none | Path, inside the container, of the certificate from the Supabase dashboard. When set, the server is verified (`verify-full`). Recommended for production. |
| `SUPABASE_DB_CONN_MAX_AGE` | `60` | Seconds a database connection is reused. |

## Authentication and passwords

| Variable | Default | Description |
| --- | --- | --- |
| `REFRESH_TOKEN_LIFETIME_DAYS` | `30` | A login ends after this many days without use, at least `1`. Every token refresh extends it. |
| `PASSWORD_MIN_LENGTH` | `12` | Minimum password length, at least `1`. |
| `PASSWORD_CHECK_USER_ATTRIBUTES` | `1` | Reject passwords too similar to the username or email. |
| `PASSWORD_CHECK_COMMON` | `1` | Reject passwords on Django's common-password list. |
| `PASSWORD_CHECK_NUMERIC` | `1` | Reject all-numeric passwords. |
| `PASSWORD_CHECK_SPECIAL_CHARACTERS` | `1` | Require at least one punctuation mark or symbol. |
| `TWO_FACTOR_ENABLED` | `1` | Set to `0` to turn the 2FA feature off. Its endpoints then return `404` and login never issues a challenge. |
| `TWO_FACTOR_ISSUER` | `Statement AI` | Issuer name shown in authenticator apps. |
| `TWO_FACTOR_ENCRYPTION_KEY` | derived from `SECRET_KEY` | Fernet key that encrypts TOTP secrets, or several separated by commas. The first one encrypts, all of them decrypt. |
| `RECOVERY_CODE_KEY` | `SECRET_KEY` | Key for the hashes of recovery codes. Changing it invalidates existing codes. |
| `TWO_FACTOR_CHALLENGE_TIMEOUT_SECONDS` | `300` | Lifetime of a login challenge, minimum `30`. The setup window is twice this value. |
| `TWO_FACTOR_MAX_CHALLENGE_ATTEMPTS` | `5` | Wrong codes allowed per challenge, minimum `1`. |
| `TWO_FACTOR_RECOVERY_CODE_COUNT` | `10` | Recovery codes created per enrollment, minimum `1`. |

Generate a Fernet key with:

```bash
python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
```

If you leave `TWO_FACTOR_ENCRYPTION_KEY` empty, the key is derived from `SECRET_KEY`, and rotating `SECRET_KEY` later makes enrolled authenticator devices unusable. To rotate the Fernet key itself, put the new key in front of the old one: `new,old`.

## Bank accounts

| Variable | Default | Description |
| --- | --- | --- |
| `ACCOUNT_NUMBER_KEY` | derived from `SECRET_KEY` with `DEBUG=1`, otherwise none | Key for the hashes that recognize account numbers. Required when `DEBUG=0`: at least 32 characters and different from `SECRET_KEY`. Never change it, or known accounts are no longer recognized and are created a second time. |

## Email

| Variable | Default | Description |
| --- | --- | --- |
| `EMAIL_BACKEND` | console in development, SMTP otherwise | Overrides the Django email backend. |
| `EMAIL_HOST` | empty | SMTP host. Required when `DEBUG=0`. |
| `EMAIL_PORT` | `587` | SMTP port. |
| `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD` | empty | SMTP credentials. |
| `EMAIL_USE_TLS`, `EMAIL_USE_SSL` | off | Enable exactly one. One is required when `DEBUG=0`; enabling both stops startup. |
| `EMAIL_TIMEOUT` | `10` | Seconds to wait for the SMTP server. |
| `EMAIL_USE_HTML_TEMPLATES` | `0` | `1` sends HTML emails from `templates/emails/` in addition to the plain-text version. |
| `DEFAULT_FROM_EMAIL` | `webmaster@localhost` | Must be changed when `DEBUG=0`. |
| `PASSWORD_RESET_URL` | `http://localhost:3000/reset-password/` in development | Your client page for resetting passwords. `uid` and `token` are added to its URL fragment. Must be an absolute HTTPS URL when `DEBUG=0`. |
| `REGISTRATION_CONFIRMATION_URL` | `http://localhost:3000/confirm-email/` in development | The same, for email confirmation. |
| `PASSWORD_RESET_TIMEOUT` | `3600` | Lifetime of reset and confirmation links in seconds. |

## Retention and usage records

| Variable | Default | Description |
| --- | --- | --- |
| `DATA_RETENTION_DAYS` | `365` | Statements are deleted with their PDFs and transactions this many days after the **upload**, whatever period they cover. Users who want to compare several years need a higher value. At least `1`; there is no value for "forever". |
| `UNCONFIRMED_ACCOUNT_RETENTION_DAYS` | `7` | Accounts whose email was never confirmed are deleted after this time. At least `1`. |
| `API_USAGE_TRACKING_ENABLED` | `1` | Records API and AI usage. Audit events are always recorded. |
| `API_USAGE_RETENTION_DAYS` | `90` | Lifetime of API and AI usage records, at least `1`. |
| `AUDIT_LOG_RETENTION_DAYS` | `365` | Lifetime of audit events, at least `1`. |

## Production checks

With `DEBUG=0`, the application only starts if all of these are true:

- `SECRET_KEY` is private and has at least 32 characters.
- `ALLOWED_HOSTS` names at least one host and does not contain `*`.
- `ACCOUNT_NUMBER_KEY` has at least 32 characters and is not the `SECRET_KEY`.
- `GEMINI_API_KEY` is set, or `MISTRAL_API_KEY` with `AI_PROVIDER=mistral`.
- `REDIS_URL` is set.
- `EMAIL_HOST` is set and `DEFAULT_FROM_EMAIL` is not `webmaster@localhost`.
- `EMAIL_USE_TLS` or `EMAIL_USE_SSL` is enabled.
- `PASSWORD_RESET_URL` and `REGISTRATION_CONFIRMATION_URL` are absolute HTTPS URLs.
- With `DB_ENGINE=local`, `POSTGRES_PASSWORD` is private; with `DB_ENGINE=supabase`, host, user and password are set.

Some values stop the start with `DEBUG=1` as well: a missing or published `SECRET_KEY`, an unknown `AI_PROVIDER`, both kinds of email encryption at once, and numbers below the minimum given in the tables above.

## Rate limits

The limits are constants in the code, not environment variables: request limits in `API_RATE_LIMITS` (`statement_ai/settings.py`), failure limits in `statements/throttles.py`. Exceeding one returns `429 Too Many Requests` with a `Retry-After` header.

| Scope | Limit | Keyed by |
| --- | --- | --- |
| Anonymous requests, all endpoints | 60 per minute | IP address |
| Authenticated requests, all endpoints | 120 per minute | User |
| `POST /api/auth/login/` | 10 per minute | IP address |
| Failed login with the same IP and username | 5 failures, then a 15-minute cooldown | IP address and username. An email address counts as the username of its account. |
| Failed logins for one username from all addresses | 30 per hour | Username, as above |
| `POST /admin/login/` | 10 per 15 minutes | IP address |
| `POST /api/auth/register/` | 5 per hour | IP address |
| Registration confirm and resend | 10 per hour | IP address |
| Confirmation emails, including registration | 3 per hour | Email address |
| `POST /api/auth/password-reset/` | 5 per hour | IP address |
| Password-reset emails | 3 per hour | Email address |
| `POST /api/auth/password-reset/confirm/` | 10 per hour | IP address |
| `POST /api/auth/login/2fa/` | 10 per hour | IP address |
| Wrong 2FA codes at login | 10 per hour | User |
| 2FA setup, enable, disable, recovery codes | 10 per hour | User |
| `DELETE /api/auth/account/` | 5 per hour | User |
| `GET /api/auth/export/` | 5 per hour | User |
| `POST /api/statements/upload/` | 20 per hour | User |

A request counts for a user only if it carries a valid access token; otherwise it counts for the IP address. The counters live in Redis, or in each process separately if `REDIS_URL` is not set. Behind a reverse proxy, set `NUM_PROXIES` correctly, or all clients share the proxy's address.

## Fixed values

These can only be changed in the code:

| Value | Where |
| --- | --- |
| Maximum upload size of 10 MB | `statements/views/statements.py` |
| Maximum request size of 1 MB, 11 MB for uploads | `settings.py` |
| Retries of a failed statement requested by the user: 3 | `statements/views/statements.py` |
| IDs of deleted statements are kept for 365 days | `DELETED_STATEMENT_RETENTION_DAYS` in `settings.py` |
| Page size of 50, at most 200 | `statements/pagination.py` |
| Access token lifetime of 15 minutes | `SIMPLE_JWT` in `settings.py` |
| A token refresh can be repeated for 60 seconds | `REFRESH_TOKEN_GRACE_SECONDS` in `settings.py` |
| Retries after temporary errors: 3, with exponential backoff and jitter | `statements/tasks.py` |
| Statement counted as stuck: 60 minutes in processing, or 1 day in the queue | `settings.py`, `statements/tasks.py` |
| Worker concurrency of 2 | `docker-compose.yml` |
| Cleanup daily at 03:00 UTC, stuck check every 10 minutes | `CELERY_BEAT_SCHEDULE` in `settings.py` |

## Related pages

- [Installation](../installation/index.md)
- [Building a client](../client-guide/index.md)
- [Deployment](../deployment/index.md)
- [Security](../security/index.md)
