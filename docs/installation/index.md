---
layout: page
title: Installation
permalink: /installation/
---

# Installation and setup

The project is built to run with Docker Compose. This page covers the supported Docker setup, the two database options and how to verify the result. Every environment variable is described on the [Configuration]({{ '/configuration/' | relative_url }}) page. Production topics are on the [Deployment]({{ '/deployment/' | relative_url }}) page.

## Requirements

- Docker and Docker Compose
- A Google Gemini API key
- An SMTP server, only if you run with `DEBUG=0`. In development, emails are printed to the worker log.

Python 3.13 is only needed if you run the project outside Docker; the image already contains it.

## 1. Clone the repository

```bash
git clone https://github.com/unq0de/statement_ai.git
cd statement_ai
```

## 2. Create the environment file

```bash
cp .env.example .env
```

Restrict access to the file, because it contains all secrets: `chmod 600 .env`. For local development set:

```dotenv
SECRET_KEY=<output of: python3 -c "import secrets; print(secrets.token_urlsafe(50))">
DEBUG=1
GEMINI_API_KEY=<your key>
POSTGRES_PASSWORD=<any password>
```

`.env.example` starts with `DEBUG=0`. In that mode the application only starts when every production setting is present. Never commit `.env`.

## 3. Choose a database

### Local PostgreSQL container (default)

With `DB_ENGINE=local`, Compose runs a `postgres:15-alpine` service named `db`. The containers always connect to it as host `db` on port `5432`; Compose sets those two values itself, so `POSTGRES_HOST` and `POSTGRES_PORT` in `.env` do not affect the containers. Database name, user and password come from `POSTGRES_DB`, `POSTGRES_USER` and `POSTGRES_PASSWORD`.

```dotenv
DB_ENGINE=local
COMPOSE_PROFILES=local-db
POSTGRES_DB=statement_ai_db
POSTGRES_USER=statement_ai_user
POSTGRES_PASSWORD=choose-a-password
```

Data is stored in the `postgres_data` Docker volume.

### Hosted Supabase database

Supabase is hosted PostgreSQL. The project connects to it with the same Django backend, so no code changes are needed. Create a project in the Supabase dashboard, then copy the connection values from **Project Settings → Database**. The pooler hosts usually suit container deployments better; the direct host also works for a single always-on container.

```dotenv
DB_ENGINE=supabase
SUPABASE_DB_HOST=your-host.supabase.com
SUPABASE_DB_PORT=5432
SUPABASE_DB_NAME=postgres
SUPABASE_DB_USER=postgres
SUPABASE_DB_PASSWORD=your-password
SUPABASE_DB_SSLMODE=require
```

Use port `6543` with the transaction pooler. The migrations create the schema automatically; you do not create tables by hand. When `DEBUG=0`, host, user and password are required and the application refuses to start without them.

Remove `COMPOSE_PROFILES=local-db`, so the local PostgreSQL container does not start.

Two more steps protect the data:

1. **Close Supabase's own web API.** Supabase can expose tables in the `public` schema through its Data API, and Django does not set up row-level security. Statement AI does not need that API. Turn it off in the dashboard, or enable row-level security on all tables. The exact steps are on the [Security]({{ '/security/#supabase' | relative_url }}) page.
2. **Verify the server.** Download the database certificate from the dashboard, mount it into the containers and set `SUPABASE_DB_SSLROOTCERT` to its path.

## 4. Start the services

For local development, with live source code and automatic reload:

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
```

For production, without the development file:

```bash
docker compose up -d --build
```

What happens:

1. The image is built from the `Dockerfile`.
2. `redis` and, with the `local-db` profile, `db` start and wait for their health checks.
3. The one-off `migrate` service runs `python manage.py migrate --noinput`.
4. When migrations succeed, `web`, `worker` and `beat` start. If they fail, those three stay down.

Redis serves two purposes. Database `0` is the Celery broker (`CELERY_BROKER_URL`). Database `1` is the Django cache (`REDIS_URL`), which holds rate-limit and failed-login counters.

## 5. Optional admin user

```bash
docker compose exec web python manage.py createsuperuser
```

## 6. Verify the installation

```bash
docker compose ps
curl -i http://localhost:8001/api/statements/
```

`migrate` should be `Exited (0)`, the other services `running`, and the request should return `401 Unauthorized`. The Django admin is at `http://localhost:8001/admin/` if `ADMIN_ENABLED` is on (the default with `DEBUG=1`).

For a fuller check, register a user, confirm the email and upload a statement as described in [Getting started]({{ '/getting-started/' | relative_url }}).

## Email in development and production

Registration confirmation and password reset both send email. With `DEBUG=1` and no `EMAIL_BACKEND` set, Django prints the messages to the worker log, because the worker sends all emails:

```bash
docker compose logs worker | tail -n 40
```

The links in those messages point to `REGISTRATION_CONFIRMATION_URL` and `PASSWORD_RESET_URL`, with `uid` and `token` in the URL fragment. These are pages of your own client application. In development they default to `http://localhost:3000/...` and nothing has to listen there. With `DEBUG=0` you need working SMTP settings and absolute HTTPS URLs for both. Set `EMAIL_USE_HTML_TEMPLATES=1` to send an HTML version in addition to plain text; the templates are in `templates/emails/`.

## Scheduled cleanup

The `beat` service starts the cleanup every day at 03:00 UTC, and the worker runs it. The result is in the worker log. Run it by hand at any time:

```bash
docker compose exec worker python manage.py delete_expired_data
```

Change the schedule in `CELERY_BEAT_SCHEDULE` in `settings.py`. Run exactly one `beat` container. The command's effects are listed under [Security]({{ '/security/#retention-and-erasure' | relative_url }}).

## Updating from a version with the `cron` container

- The containers no longer run as root. Hand existing PDFs over to the new user once: `docker compose run --rm --user root --cap-add CHOWN --cap-add DAC_OVERRIDE --no-deps web chown -R app:app /app/media`
- Remove the old container: `docker compose up -d --build --remove-orphans`
- Add `COMPOSE_PROFILES=local-db` to `.env` if you use the local database.
- Everyone has to log in again only if you change `SECRET_KEY`. Clients must store the new refresh token after every refresh and read list results from `results`.

## Running without Docker

You need Python 3.13, PostgreSQL and Redis (the worker needs a broker):

```bash
pip install --require-hashes -r requirements.txt
export DEBUG=1 SECRET_KEY=local-only GEMINI_API_KEY=your-key
export POSTGRES_HOST=localhost
export CELERY_BROKER_URL=redis://localhost:6379/0
python manage.py migrate
python manage.py runserver 0.0.0.0:8001
celery -A statement_ai worker --loglevel=INFO
```

Run the last command in a second terminal. The default `POSTGRES_HOST` is `db`, the Compose service name, which is why it has to be overridden here.

## Runtime notes

- `web` runs gunicorn on port `8001`, published on `127.0.0.1` only.
- All application containers run as the unprivileged user `app` without Linux capabilities.
- With `docker-compose.dev.yml` the project directory is mounted into the containers and `web` reloads on changes. The worker does not; run `docker compose restart worker` after changing task or service code.
- Uploaded PDFs are stored in the `media_data` volume, mounted at `/app/media`.

## Related pages

- [Getting started]({{ '/getting-started/' | relative_url }})
- [Configuration]({{ '/configuration/' | relative_url }})
- [Deployment]({{ '/deployment/' | relative_url }})
- [Troubleshooting]({{ '/troubleshooting/' | relative_url }})
