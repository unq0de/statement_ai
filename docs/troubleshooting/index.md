---
layout: page
title: Troubleshooting
permalink: /troubleshooting/
---

The most likely problems, with their causes and solutions. Start with the logs of the service that has the problem: `docker compose logs <service>`.

## Docker Compose fails to start

Check that Docker is running and that port `8001` is free (with `docker-compose.dev.yml` also `5432`). Then look at the services:

```bash
docker compose ps
docker compose logs migrate
```

`migrate` runs first, and `web`, `worker` and `beat` start only if it succeeds. So its log is the place to look when they stay down.

## `migrate` stops with a `RuntimeError`

A setting is missing or unsafe, and the message in `docker compose logs migrate` names it. A missing `SECRET_KEY`, or the example value, always stops the start. With `DEBUG=0`, all [production checks](../configuration/index.md#production-checks) apply. For local work, set `DEBUG=1`.

Numbers have a minimum. For example, `DATA_RETENTION_DAYS=0` is refused, because it would delete all statements; there is no value for "forever".

## A password or key from `.env` is not accepted

If the value contains a `$`, put it in single quotes: `EMAIL_HOST_PASSWORD='pa$word'`. To see what the containers receive, run `docker compose config`. The output contains all secrets, so do not share it.

## Every request returns 400 "Invalid HTTP_HOST header"

`DEBUG=0`, and the hostname the client used is not in `ALLOWED_HOSTS`. This also happens with `curl http://localhost:8001/health/` on the server. Use the public address, or send its name:

```bash
curl -H "Host: api.example.com" http://localhost:8001/health/
```

## The browser reports a CORS error

With `DEBUG=0`, the address of your website must be in `CORS_ALLOWED_ORIGINS`, exactly as the browser shows it: with `https://`, with the port if there is one, and without a slash at the end. `https://example.com` and `https://www.example.com` are two different addresses. An entry with a slash at the end stops the start of `migrate` with `corsheaders.E014`. If `curl` works and only the browser fails, this is the cause.

## Every request is redirected to HTTPS

That is intended with `DEBUG=0`. Put a reverse proxy with TLS in front, set `NUM_PROXIES` and make the proxy send `X-Forwarded-Proto`. An endless redirect means that this header is missing or `NUM_PROXIES` is `0`.

## The containers cannot write to the media volume

Volumes from older versions belong to root. Follow [Updating from a version with a cron container](../installation/index.md#updating-from-a-version-with-a-cron-container).

## `migrate` stops because of duplicate email addresses

One address may belong to only one active account. Deactivate or change the duplicates, then run `migrate` again.

## Database connection issues

The containers always connect to the local database as host `db` on port `5432`; Compose sets those values itself, so `POSTGRES_HOST` and `POSTGRES_PORT` in `.env` have no effect inside Compose. Check `POSTGRES_DB`, `POSTGRES_USER` and `POSTGRES_PASSWORD`, and look at `docker compose logs db`.

If you changed the database credentials after the `postgres_data` volume had been created, the database keeps the old ones. Either change them back, or remove the volume (this deletes the data).

Outside Docker, the default `POSTGRES_HOST` is `db`, which only exists inside Compose. Set it to `localhost` or your database host.

## The API returns 401

A `401` means the token is missing, expired or revoked. Send `Authorization: Bearer <access_token>`, refresh the token or log in again. For a login that returns `401` with a correct password, there are four common reasons:

- The account has not been confirmed yet. Use the link from the confirmation email, or request a new one.
- The password no longer meets the current policy, and the error message says to reset it.
- The username is an old one that contains `@` and equals the email address of someone else. Log in with your own email address instead.
- The request to `/api/auth/login/2fa/` still carries an old `Authorization` header. Public endpoints must be called without it.

Logging out everywhere, resetting the password, and enabling or disabling 2FA revoke all older tokens on purpose. Log in again afterwards.

## No confirmation or reset email arrives

With `DEBUG=1`, emails are not sent. They are printed to the worker log, `docker compose logs worker`.

In production, check the SMTP settings and that the worker is running. No email is sent for addresses that already have an active account, or for accounts disabled by an administrator. Sending failures are logged but not reported to the client, so the API still answers `201` or `200`. If the link in the email is unusable, check `REGISTRATION_CONFIRMATION_URL` and `PASSWORD_RESET_URL`.

## Upload returns 400

The part must be called `file` or `document`, contain a real PDF, and be at most 10 MB. The exact messages and the order of the checks are on the [Statement endpoints](../api-reference/statements.md) page. Common causes are a file that is not a PDF, a corrupted or empty file, or an unsupported declared content type.

## Upload returns 409

The user already has this file. `statement_id` in the answer names the statement. Statements from before this check existed are only recognized after the [one-time update step](../installation/index.md#recognizing-older-files-as-duplicates).

## Upload returns 429

Either more than 20 uploads in an hour, or `AI_MONTHLY_LIMIT_PER_USER` has been reached. The body tells them apart: the monthly limit includes `limit` and `used`. Both responses have a `Retry-After` header.

## Upload returns 503

The file could not be stored or the job could not be queued. The second case usually means Redis is down or `CELERY_BROKER_URL` is wrong. The statement is kept with status `failed`. Fix the cause and use `POST /api/statements/<id>/retry/`.

## A statement stays `pending`

The job is queued but no worker has picked it up. Check that the `worker` container is running and that it can reach Redis:

```bash
docker compose ps
docker compose logs worker
```

Also check that `CELERY_BROKER_URL` points to the Redis service.

## A statement ends up `failed`

Processing is asynchronous, so failures show up as a `failed` status, not as an error on the upload request. The API shows an [`error_code`](../api-reference/statements.md#check-processing-status). The details are in the worker log:

```bash
docker compose logs worker
```

Typical causes are a missing or invalid `GEMINI_API_KEY` or `MISTRAL_API_KEY`, a PDF that the AI cannot read, or a reply that is not valid JSON. The AI usage record in Django admin shows the exception class in `error_type`, or for Mistral the HTTP status and [error code](https://docs.mistral.ai/resources/error-glossary). For example, `HTTP 401` means a wrong key, `HTTP 402` missing credit, and `HTTP 400, code 1500` a model that the endpoint does not offer. After fixing the cause, use the [retry endpoint](../api-reference/statements.md#process-a-failed-statement-again).

## Statements disappear

The nightly cleanup deletes statements older than `DATA_RETENTION_DAYS`. Older copies of `.env.example` set it to `1`, which deletes statements after one day. Deleted statements can only come back from a backup.

## Statements are missing from a list

The API only returns statements that belong to the authenticated user. Check that you are using the right account and that no `processed` filter hides unfinished statements. Statements that are still processing or have failed have no transactions yet.

## Rate limits seem wrong

Counters live in the Django cache. Without `REDIS_URL` the cache is per process, so limits are not shared. Behind a reverse proxy, a wrong `NUM_PROXIES` makes every client look like the proxy's IP address, and one busy client can lock out all others. See the [Configuration](../configuration/index.md#rate-limits) page.

## Two-factor codes stop working

If `TWO_FACTOR_ENCRYPTION_KEY` was not set, the encryption key was derived from `SECRET_KEY`, and changing `SECRET_KEY` makes enrolled authenticator setups unusable. Recovery codes depend on `RECOVERY_CODE_KEY`, or on `SECRET_KEY` if that is empty. Set both keys explicitly before enrolling users. Authenticator codes also depend on the clock; check that the server and the phone are in sync.

## Cleaning old data manually

```bash
docker compose exec worker python manage.py delete_expired_data
```

## Related pages

- [Installation](../installation/index.md)
- [Deployment](../deployment/index.md)
- [Configuration](../configuration/index.md)
- [Features](../features/index.md)
- [API reference](../api-reference/index.md)
