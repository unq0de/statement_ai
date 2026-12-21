---
layout: page
title: Deployment
permalink: /deployment/
---

# Deployment

`docker-compose.yml` has safe defaults for production. `docker-compose.dev.yml` adds what is convenient, but unsafe, for local development. This page lists what you still have to provide. Variable names are explained on the [Configuration]({{ '/configuration/' | relative_url }}) page.

## Compose services

| Service | Image and command | Purpose |
| --- | --- | --- |
| `web` | built from the `Dockerfile`, gunicorn serving `statement_ai.wsgi:application` on port `8001` | API and admin, published on `127.0.0.1:8001`. A health check polls `GET /health/` every 30 seconds. |
| `migrate` | same image, `python manage.py migrate --noinput` | One-off. `web`, `worker` and `beat` wait for it to complete successfully. |
| `worker` | same image, `celery -A statement_ai worker --loglevel=INFO --concurrency=2` | Processes statements, sends emails, runs scheduled jobs. |
| `beat` | same image, `celery -A statement_ai beat` | Starts scheduled jobs. Run exactly one. |
| `redis` | `redis:7-alpine` with AOF persistence, a 256 MB limit and `noeviction` | Celery broker and cache. |
| `db` | `postgres:15-alpine` | Local PostgreSQL. Only with `COMPOSE_PROFILES=local-db`. |

Volumes: `postgres_data` for the database, `media_data` for uploaded PDFs (mounted at `/app/media`), and `redis_data`.

All application containers run as an unprivileged user without Linux capabilities. The image contains only the application; `.dockerignore` keeps `.env` and the git history out.

## Local development versus production

| | Local development | Production |
| --- | --- | --- |
| `DEBUG` | `1` | `0` |
| Hosts and CORS | Everything allowed | `ALLOWED_HOSTS` and `CORS_ALLOWED_ORIGINS` required |
| Email | Printed to the worker log | SMTP required, with TLS or SSL |
| Link URLs | Default to `localhost:3000` | Absolute HTTPS URLs required |
| Redis cache | Optional, in-process fallback | `REDIS_URL` required |
| HTTPS | Not enforced | Redirect, HSTS and secure cookies |
| Admin | On | Off unless `ADMIN_ENABLED=1` |
| Secrets | Your own `SECRET_KEY` | Strong `SECRET_KEY`, stable `TWO_FACTOR_ENCRYPTION_KEY` |

With `DEBUG=0` the application refuses to start unless the required settings are present; the list is on the Configuration page under [Production checks]({{ '/configuration/#production-checks' | relative_url }}).

## Before exposing the stack to real users

- **Put a TLS-terminating reverse proxy in front.** `web` runs gunicorn, which is a production WSGI server but should not face the internet directly. Set `NUM_PROXIES` to the exact number of proxies, and make the proxy overwrite `X-Forwarded-For` and `X-Forwarded-Proto`. Otherwise rate limits see the proxy's IP address and requests end in a redirect loop. If your proxy runs in another container, connect both through a Docker network instead of the published port.
- **Never use `docker-compose.dev.yml`.** It mounts the source tree and publishes PostgreSQL.
- **Protect the admin.** Leave it off, or enable 2FA for every admin account and restrict `/admin/` in the proxy.
- **Use separate keys.** Set `TWO_FACTOR_ENCRYPTION_KEY` and `RECOVERY_CODE_KEY`, so `SECRET_KEY` can be changed after an incident.
- **Close Supabase's Data API** if you use Supabase. See [Security]({{ '/security/#supabase' | relative_url }}).
- **Back up your data.** The `postgres_data` volume lives on the Docker host. Use a managed or backed-up database, and back up `media_data` as well. Make sure your web server does not expose the media directory.
- **Set the retention period on purpose.** `DATA_RETENTION_DAYS` decides how long statements survive.
- **Review the Gemini data transfer.** Every uploaded PDF goes to Google. See [Security]({{ '/security/#third-party-data-transfer' | relative_url }}).
- **Keep the worker and beat running.** Without the worker no email is sent and uploads stay `pending`. Without beat nothing is deleted when its retention period ends.

## Hosted database

Setting `DB_ENGINE=supabase` makes the application connect to a hosted Supabase PostgreSQL database instead of the `db` container. The setup is described under [Installation]({{ '/installation/#choose-a-database' | relative_url }}). A managed database, from Supabase or from a cloud provider, is the better choice than the local container for anything beyond development, because its data does not depend on a Docker volume on one host.

## Scaling notes

- The web container starts three gunicorn workers. Raise `GUNICORN_WORKERS` or run more web containers for more concurrent API requests.
- The worker runs two processes. Raise `--concurrency` in `docker-compose.yml`, or run more worker containers, to process more statements in parallel. Each running job holds one Gemini request.
- `GEMINI_MONTHLY_LIMIT_PER_USER` and the upload limit of 5 per hour per user cap how much each account can send to Gemini.
- Rate-limit counters are shared across web processes only through Redis, so keep `REDIS_URL` pointed at a shared instance.

## Related pages

- [Installation]({{ '/installation/' | relative_url }})
- [Configuration]({{ '/configuration/' | relative_url }})
- [Security]({{ '/security/' | relative_url }})
- [Troubleshooting]({{ '/troubleshooting/' | relative_url }})
