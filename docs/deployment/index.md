---
layout: page
title: Deployment
permalink: /deployment/
---

This page is for running Statement AI for real users. `docker-compose.yml` already has safe defaults; this page shows what you have to add. All variables are explained under [Configuration](../configuration/index.md).

## First start

You need a server with Docker, a domain name that points to it, an SMTP account and a key for the AI.

**1. Get the code and create the keys**

```bash
git clone https://github.com/unq0de/statement_ai.git
cd statement_ai
cp .env.example .env
chmod 600 .env
```

This prints five random values. Put them into `.env` in place of the lines with the same names:

```bash
python3 - <<'EOF'
import base64, os, secrets
for name in ("SECRET_KEY", "RECOVERY_CODE_KEY", "ACCOUNT_NUMBER_KEY", "POSTGRES_PASSWORD"):
    print(f"{name}={secrets.token_urlsafe(50)}")
print("TWO_FACTOR_ENCRYPTION_KEY=" + base64.urlsafe_b64encode(os.urandom(32)).decode())
EOF
```

**2. Fill in the rest of `.env`**

```dotenv
DEBUG=0
ALLOWED_HOSTS=api.example.com
CORS_ALLOWED_ORIGINS=https://app.example.com
NUM_PROXIES=1

GEMINI_API_KEY=<your key>

EMAIL_HOST=smtp.example.com
EMAIL_HOST_USER=<user>
EMAIL_HOST_PASSWORD='<password>'
DEFAULT_FROM_EMAIL=Statement AI <no-reply@example.com>
PASSWORD_RESET_URL=https://app.example.com/reset-password/
REGISTRATION_CONFIRMATION_URL=https://app.example.com/confirm-email/
```

`api.example.com` is this API, `app.example.com` is [your own client](../client-guide/index.md). Single quotes protect a `$` in a password. For Mistral, see [Switching to Mistral](../installation/index.md#switching-to-mistral); for a hosted database, [Supabase](../installation/index.md#supabase).

**3. Start it**

```bash
docker compose up -d --build
docker compose ps
```

`web`, `worker`, `beat`, `redis` and `db` should be running, and `web` becomes `healthy`. `migrate` has finished and is not listed. If something is missing, `docker compose logs migrate` usually names the setting that is wrong.

**4. Set up the [reverse proxy](#reverse-proxy) and check the result from outside**

```bash
curl https://api.example.com/health/
```

The answer is `{"status": "ok"}`. Then register a real account, confirm it with the link from the email and upload a [test PDF](../development/index.md#test-pdfs). This checks the email, the queue, the worker and the AI together.

**5. Go through the checklist**

## Checklist

**Settings**

- [ ] `DEBUG=0`. The application then refuses to start until every [required setting](../configuration/index.md#production-checks) is present.
- [ ] `SECRET_KEY`, `TWO_FACTOR_ENCRYPTION_KEY` and `RECOVERY_CODE_KEY` are three different random values, stored in a safe place. With separate keys you can [replace](#replace-a-key) `SECRET_KEY` after an incident without breaking 2FA.
- [ ] `ACCOUNT_NUMBER_KEY` is a fourth random value and is backed up. It must never change.
- [ ] `ALLOWED_HOSTS` and `CORS_ALLOWED_ORIGINS` name your real domains.
- [ ] `DATA_RETENTION_DAYS` is set on purpose. It decides how long statements are kept.
- [ ] `.env` is readable only by the user who starts the containers.

**Network**

- [ ] A reverse proxy with TLS stands in front, see [below](#reverse-proxy).
- [ ] `docker-compose.dev.yml` is **not** used. It mounts the source code and opens the PostgreSQL port.
- [ ] The [admin](#admin) stays off, or every admin account uses 2FA and the proxy restricts `/admin/`.

**Data**

- [ ] The database, the PDFs and `.env` are [backed up](#backup-and-restore), and you have tested a restore. Backups keep deleted statements, so give them an end date too.
- [ ] With Supabase, the Data API is [closed](../security/index.md#supabase) and `SUPABASE_DB_SSLROOTCERT` is set.
- [ ] You are allowed to send your users' statements to the AI provider you chose, see [Third-party data transfer](../security/index.md#third-party-data-transfer).

**Operation**

- [ ] `worker` and `beat` are [monitored](#monitoring) as well as `web`. Without the worker, no email is sent and uploads stay `pending`. Without `beat`, nothing is deleted when its retention period ends.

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

**Caddy** does all of this by default and gets the certificate by itself. The whole `Caddyfile`:

```text
api.example.com {
    reverse_proxy 127.0.0.1:8001
}
```

**nginx** needs a certificate, for example from Let's Encrypt, and this configuration:

```nginx
server {
    listen 80;
    server_name api.example.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl;
    server_name api.example.com;
    ssl_certificate     /etc/letsencrypt/live/api.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/api.example.com/privkey.pem;

    client_max_body_size 11m;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Proto $scheme;

    location / {
        proxy_pass http://127.0.0.1:8001;
    }

    # Only matters with ADMIN_ENABLED=1. Replace 203.0.113.10 with your own address.
    location /admin/ {
        allow 203.0.113.10;
        deny all;
        proxy_pass http://127.0.0.1:8001;
    }
}
```

Use `NUM_PROXIES=1` with both. If a CDN or another proxy stands in front of yours, these examples are not enough: `X-Forwarded-For` must then still name the real client, and `NUM_PROXIES` changes.

If the proxy runs in a container, connect both through a Docker network instead of the published port.

## Admin

The admin shows usage records and the audit log, and can reach all data. The API works without it. To use it:

1. Create the account:

   ```bash
   docker compose exec web python manage.py createsuperuser
   ```

2. [Log in](../api-reference/authentication.md#log-in) to the **API** with it, then [set up](../api-reference/authentication.md#start-2fa-setup) and [enable](../api-reference/authentication.md#enable-2fa) 2FA. The admin itself has no page for this.
3. Restrict `/admin/` in the proxy, as in the nginx example.
4. Set `ADMIN_ENABLED=1` in `.env` and run `docker compose up -d`.

Then open `https://api.example.com/admin/`. The login needs the username, not the email address, and a code from the authenticator app.

## Backup and restore

Three things belong together: the database, the PDFs and `.env`. Without the keys from `.env`, a restored database cannot recognize bank accounts or check two-factor codes. Keep `.env` in a different place than the other two.

**Back up**, the database first:

```bash
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -Fc "$POSTGRES_DB"' > database.dump
docker compose exec -T worker tar -C /app/media -cf - . > media.tar
```

Both files contain bank data in readable form. Encrypt them before they leave the server.

**Restore** on the same server, or on a new one with the same code and `.env`. This replaces the current data:

```bash
docker compose stop web worker beat
docker compose up -d --wait db
docker compose exec -T db sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists' < database.dump
docker compose run --rm -T --no-deps worker tar -C /app/media -xf - < media.tar
docker compose up -d
```

Statements that users deleted after the backup come back; delete them again. Redis needs no backup, because it only holds the queue and counters. If the queue is lost, waiting statements are marked as `failed` after a day, and users can start them again.

With Supabase, the commands for `db` do not apply. Check which backups your Supabase plan includes, and back up the PDFs as above.

## Monitoring

| Check | Command | Expected |
| --- | --- | --- |
| API, database and cache | `curl -f https://api.example.com/health/` | `{"status": "ok"}` |
| All services | `docker compose ps` | five services running, four with Supabase |
| Worker | `docker compose exec worker celery -A statement_ai inspect ping` | `pong` |
| Waiting jobs | `docker compose exec redis redis-cli llen celery` | near `0`, and not growing |
| Memory of Redis | `docker compose exec redis redis-cli info memory` | `used_memory` well below 256 MB |
| Daily cleanup | `docker compose logs --since 24h worker` | `delete_expired_data_task` has succeeded |

`/health/` does not notice a stopped worker, so check it separately. With the admin enabled, failed calls to the AI are listed in the AI usage records.

## Replace a key

Change the value in `.env`, then run `docker compose up -d`.

| Key | What happens |
| --- | --- |
| `SECRET_KEY` | Everyone has to log in again, and links in emails that are still open stop working. If one of the next two is empty, that part of 2FA stops working too. |
| `TWO_FACTOR_ENCRYPTION_KEY` | Put the new key in front of the old one: `new,old`. The old one must stay, because 2FA setups made with it are not encrypted again. |
| `RECOVERY_CODE_KEY` | Existing recovery codes stop working. Users can [create new ones](../api-reference/authentication.md#replace-recovery-codes). |
| `ACCOUNT_NUMBER_KEY` | Never replace it. Known bank accounts would no longer be recognized. |
| `GEMINI_API_KEY`, `MISTRAL_API_KEY` | Nothing for users. Revoke the old one at the provider afterwards. |
| `POSTGRES_PASSWORD` | Change it in the database first, see below. |

`.env` sets the database password only when the volume is new. For an existing one, open the database and type `\password`:

```bash
docker compose exec db sh -c 'psql -U "$POSTGRES_USER" "$POSTGRES_DB"'
```

## Scaling

- **More API requests:** raise `GUNICORN_WORKERS`, or run several `web` containers, each with its own published port.
- **More statements at the same time:** raise `--concurrency` of the worker in `docker-compose.yml`, or run several `worker` containers. Every running job holds one request to the AI.
- **Costs:** `AI_MONTHLY_LIMIT_PER_USER` limits the uploads per user.
- **Several hosts:** all containers need the same Redis, the same database and shared storage for the PDFs.
- **Database:** a managed database is safer than the local container, because its data does not depend on one host.

## Related pages

- [Installation](../installation/index.md)
- [Building a client](../client-guide/index.md)
- [Configuration](../configuration/index.md)
- [Security](../security/index.md)
- [Troubleshooting](../troubleshooting/index.md)
