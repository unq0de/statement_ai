---
layout: page
title: Deployment
permalink: /deployment/
---

This page is for running Statement AI for real users. `docker-compose.yml` already has safe defaults; the checklist shows what you have to add. All variables are explained under [Configuration](../configuration/index.md).

## Checklist

**Settings**

- [ ] `DEBUG=0`. The application then refuses to start until every [required setting](../configuration/index.md#production-checks) is present.
- [ ] `SECRET_KEY`, `TWO_FACTOR_ENCRYPTION_KEY` and `RECOVERY_CODE_KEY` are three different random values, stored in a safe place. The second one needs a [special format](../configuration/index.md#authentication-and-passwords). With separate keys you can replace `SECRET_KEY` after an incident without breaking 2FA.
- [ ] `ACCOUNT_NUMBER_KEY` is a fourth random value and is backed up together with the database. It must never change.
- [ ] `ALLOWED_HOSTS` and `CORS_ALLOWED_ORIGINS` name your real domains.
- [ ] `DATA_RETENTION_DAYS` is set on purpose. It decides how long statements are kept.
- [ ] `.env` is readable only by the user who starts the containers.

**Network**

- [ ] A reverse proxy with TLS stands in front, see [below](#reverse-proxy).
- [ ] `docker-compose.dev.yml` is **not** used. It mounts the source code and opens the PostgreSQL port.
- [ ] The admin stays off, or every admin account uses 2FA and the proxy restricts `/admin/`.

**Data**

- [ ] The database and the `media_data` volume are backed up, and you have tested a restore. Backups keep deleted statements, so give them an end date too.
- [ ] With Supabase, the Data API is [closed](../security/index.md#supabase) and `SUPABASE_DB_SSLROOTCERT` is set.
- [ ] You are allowed to send your users' statements to the AI provider you chose, see [Third-party data transfer](../security/index.md#third-party-data-transfer).

**Operation**

- [ ] `worker` and `beat` are monitored as well as `web`. Without the worker, no email is sent and uploads stay `pending`. Without `beat`, nothing is deleted when its retention period ends.

Then start it:

```bash
docker compose up -d --build
```

## Services

| Service | Purpose |
| --- | --- |
| `web` | API and optional admin, on `127.0.0.1:8001`. A health check calls `/health/` every 30 seconds. |
| `migrate` | Updates the database tables once per start. The other services wait for it. |
| `worker` | Processes statements, sends emails and runs scheduled jobs. |
| `beat` | Starts the scheduled jobs. Run exactly one. |
| `redis` | Job queue and rate-limit counters. Limited to 256 MB and never drops data on its own, so monitor its memory. |
| `db` | Local PostgreSQL, only with `COMPOSE_PROFILES=local-db`. |

The volumes are `postgres_data` for the database, `media_data` for the PDFs and `redis_data` for the queue.

The application containers run as an unprivileged user without Linux capabilities. The image contains only the application, without `.env` and git history.

## Reverse proxy

`web` speaks plain HTTP and only accepts connections from its own host. A reverse proxy such as nginx or Caddy on the same host handles TLS. It has to:

- **set** `X-Forwarded-For` and `X-Forwarded-Proto` itself and discard the values sent by clients
- pass on the original `Host` header
- accept request bodies of at least 11 MB

Set `NUM_PROXIES` to the exact number of proxies. If it is too low, all users share one rate limit, and with `0` every request ends in a redirect loop. If it is too high, clients may be able to fake their address.

If the proxy runs in a container, connect both through a Docker network instead of the published port.

## Scaling

- **More API requests:** raise `GUNICORN_WORKERS`, or run several `web` containers, each with its own published port.
- **More statements at the same time:** raise `--concurrency` of the worker in `docker-compose.yml`, or run several `worker` containers. Every running job holds one request to the AI.
- **Costs:** `AI_MONTHLY_LIMIT_PER_USER` limits the uploads per user.
- **Several hosts:** all containers need the same Redis, the same database and shared storage for the PDFs.
- **Database:** a managed database is safer than the local container, because its data does not depend on one host.

## Related pages

- [Installation](../installation/index.md)
- [Configuration](../configuration/index.md)
- [Security](../security/index.md)
- [Troubleshooting](../troubleshooting/index.md)
