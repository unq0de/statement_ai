# Pinned by digest for repeatable builds; Dependabot proposes updates.
FROM python:3.13-slim@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.txt

COPY . .

# The key only satisfies the settings during the build and is not stored.
RUN DEBUG=1 SECRET_KEY=build-time-only python manage.py collectstatic --noinput \
    && useradd --uid 1000 --no-create-home --shell /usr/sbin/nologin app \
    && mkdir -p media \
    && chown app:app media

USER app

EXPOSE 8001

CMD ["sh", "-c", "exec gunicorn statement_ai.wsgi:application --bind 0.0.0.0:8001 --workers ${GUNICORN_WORKERS:-3} --threads ${GUNICORN_THREADS:-4} --timeout ${GUNICORN_TIMEOUT:-60} --worker-tmp-dir /dev/shm ${GUNICORN_EXTRA_ARGS:-}"]
