---
layout: page
title: Installation
permalink: /installation/
---

This page covers the choices beyond the default setup: the database, a production start, updates and running without Docker. For a first run, follow [Getting started](../getting-started/index.md) instead.

## Requirements

- Docker with Docker Compose 2.20 or newer
- a [Gemini API key](https://aistudio.google.com/apikey) or a Mistral API key
- an SMTP server, only with `DEBUG=0`

## Two ways to start

| | Local development | Production |
| --- | --- | --- |
| Command | `docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build` | `docker compose up -d --build` |
| `DEBUG` | `1` | `0` |
| Source code | mounted from your folder, `web` reloads on changes | fixed in the image |
| PostgreSQL port | open on this computer | closed |

In both cases the API listens on `127.0.0.1:8001`, so only this computer can reach it. Production needs more settings and a reverse proxy; see [Deployment](../deployment/index.md).

On every start, Compose first runs the one-off `migrate` service, which creates or updates the database tables. `web`, `worker` and `beat` start only if it succeeds.

## Choose a database

### Local PostgreSQL

This is the default. Compose runs PostgreSQL 15 in the `db` container and keeps the data in the `postgres_data` volume.

```dotenv
DB_ENGINE=local
COMPOSE_PROFILES=local-db
POSTGRES_PASSWORD=<your password>
```

### Supabase

Create a project, then copy the connection values from the database settings in the Supabase dashboard.

```dotenv
DB_ENGINE=supabase
COMPOSE_PROFILES=
SUPABASE_DB_HOST=<host>
SUPABASE_DB_USER=<user>
SUPABASE_DB_PASSWORD=<password>
```

The empty `COMPOSE_PROFILES` keeps the local database container from starting. For the transaction pooler, also set `SUPABASE_DB_PORT=6543`. The tables are created on the first start.

Then protect the data:

1. **Close Supabase's own web API.** It could expose the tables. The steps are under [Security](../security/index.md#supabase).
2. **Verify the server.** Download the database certificate from the dashboard, mount it into the containers and set `SUPABASE_DB_SSLROOTCERT` to its path there.

## Email

Registration and password reset send email through the `worker`. With `DEBUG=1`, messages are written to its log. With `DEBUG=0`, you need the SMTP settings from [Configuration](../configuration/index.md#email).

The links in the emails lead to two pages of **your own** application, `REGISTRATION_CONFIRMATION_URL` and `PASSWORD_RESET_URL`. Those pages read `uid` and `token` from the URL fragment and send them to the API; [Building a client](../client-guide/index.md#step-2-register-and-confirm-the-email-address) has an example.

The texts are in `templates/emails/`. `EMAIL_USE_HTML_TEMPLATES=1` adds an HTML version.

## Updating

1. Read the notes below that are newer than your version.
2. Make a [backup](../deployment/index.md#backup-and-restore). You need it if you want to go back, because an older version may not work with the updated database.
3. Get the new code and start it. For local development, add the two `-f` options as usual.

   ```bash
   git pull
   docker compose up -d --build
   ```

4. Check that all services are running with `docker compose ps`. The new database tables are created by `migrate`; if it fails, see `docker compose logs migrate`.

### Updating to the version with login by email

- **Retention:** `DATA_RETENTION_DAYS` and `UNCONFIRMED_ACCOUNT_RETENTION_DAYS` must be at least `1`. The application does not start with `0`, which used to delete everything at the next cleanup.
- **Usernames:** new ones cannot contain `@`. Existing ones [keep working](../security/index.md#authentication-and-authorization), with one exception.
- **Clients:** the answer to a login contains `username`. Nothing has to be changed for it.

### Updating to the version with bank accounts

With `DEBUG=0` the application only starts if `ACCOUNT_NUMBER_KEY` is set. Before updating, add it to `.env` and keep it for good:

```bash
python3 -c "import secrets; print('ACCOUNT_NUMBER_KEY=' + secrets.token_urlsafe(50))" >> .env
```

### Recognizing older files as duplicates

The API refuses a file the user has already uploaded. Statements from before this check existed have no checksum yet. Add them once, after the update:

```bash
docker compose exec worker python manage.py hash_statement_files
```

Duplicates that already exist are left as they are. The command can be repeated.

### Updating from a version with a cron container

Older versions used a `cron` container and ran as root. Do this once:

1. If you use the local database, add `COMPOSE_PROFILES=local-db` to `.env`.
2. Build the new image and hand existing PDFs to the new, unprivileged user:

   ```bash
   docker compose build
   docker compose run --rm --user root --cap-add CHOWN --cap-add DAC_OVERRIDE --no-deps web chown -R app:app /app/media
   ```

3. Start with your usual command and add `--remove-orphans`, which removes the old container.
4. Adapt your clients to the API changes below.

| Area | Change |
| --- | --- |
| Lists | `GET /api/statements/` and `GET /api/transactions/` return pages with `count`, `next`, `previous` and `results`. |
| Statement list | No longer contains `transactions`; the detail endpoint does. |
| Statement fields | `file` is gone, use `/api/statements/<id>/file/`. `skipped_transactions` is new. |
| Tokens | Access tokens are valid for 15 minutes instead of 60. `POST /api/auth/refresh/` also returns a new refresh token, and the old one stops working. |
| Logout | `POST /api/auth/logout/` is new. |
| Account deletion | Needs `code` when 2FA is enabled. |
| Export | Also contains `audit_events`, `api_usage` and `gemini_usage`. |
| Removed | `/api/analytics/` (use `/api/statements/analytics/`) and `/media/`. `/health/` returns only `status`. |
| Oversized requests | Answered with `413`. |

## Switching to Mistral

1. Create an account at [Mistral](https://console.mistral.ai/), enable pay-as-you-go and create an API key.
2. In the Admin Panel, open **Privacy** and turn off the toggle under **Anonymous improvement data**. Otherwise Mistral may use your requests to improve its services. Read [Third-party data transfer](../security/index.md#third-party-data-transfer) for the other settings.
3. Set these values in `.env`:

   ```bash
   AI_PROVIDER=mistral
   MISTRAL_API_KEY=<your key>
   ```

4. Check that the EU endpoint offers both models, `mistral-ocr-latest` and `mistral-small-latest`. Mistral does not offer every model in every region.

   ```bash
   curl -s https://api.eu.mistral.ai/v1/models -H "Authorization: Bearer <your key>"
   ```

5. Start with your usual command and add `--build`.

Statements that were already read stay as they are. Statements that are waiting are read by the new provider.

`GEMINI_TIMEOUT_SECONDS` and `GEMINI_MONTHLY_LIMIT_PER_USER` are now called `AI_TIMEOUT_SECONDS` and `AI_MONTHLY_LIMIT_PER_USER`, because they apply to both providers. The former names still work as long as the new ones are not set. If you rename them in `.env`, rebuild the image: an older image does not know the new names and would run without a monthly limit.

## Running without Docker

You need Python 3.13, PostgreSQL and Redis.

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install --require-hashes -r requirements.txt

export DEBUG=1 SECRET_KEY=local-only GEMINI_API_KEY=<your key>
export POSTGRES_HOST=localhost POSTGRES_DB=<name> POSTGRES_USER=<user> POSTGRES_PASSWORD=<password>
export REDIS_URL=redis://localhost:6379/1 CELERY_BROKER_URL=redis://localhost:6379/0

python manage.py migrate
python manage.py runserver 8001
```

Start the worker in a second terminal with the same environment, and `beat` in a third if you want the scheduled jobs:

```bash
celery -A statement_ai worker --loglevel=INFO
celery -A statement_ai beat --loglevel=INFO --schedule=/tmp/celerybeat-schedule
```

The application reads environment variables only. It does not load `.env` by itself.

## Related pages

- [Getting started](../getting-started/index.md)
- [Configuration](../configuration/index.md)
- [Deployment](../deployment/index.md)
- [Troubleshooting](../troubleshooting/index.md)
