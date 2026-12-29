import base64
import hashlib
import os
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

from celery.schedules import crontab

BASE_DIR = Path(__file__).resolve().parent.parent

TRUE_VALUES = {'1', 'true', 'yes', 'on'}


def env_bool(name, default=False):
    value = os.environ.get(name, '').strip().lower()
    return value in TRUE_VALUES if value else default


def env_list(name):
    return [item.strip() for item in os.environ.get(name, '').split(',') if item.strip()]


# Values published in this repository. Anyone could sign tokens with them.
PUBLIC_PLACEHOLDERS = {
    '',
    'fallback-secret-key',
    'change-me-to-a-long-random-string',
    'your-gemini-api-key',
    'statement_ai_password',
    'Test123!',
}

DEBUG = env_bool('DEBUG')
SECRET_KEY = os.environ.get('SECRET_KEY', '')
if SECRET_KEY in PUBLIC_PLACEHOLDERS:
    raise RuntimeError(
        'SECRET_KEY must be set to a private random value. Generate one with: '
        'python -c "import secrets; print(secrets.token_urlsafe(50))"'
    )
if not DEBUG and len(SECRET_KEY) < 32:
    raise RuntimeError('SECRET_KEY must have at least 32 characters in production.')
# Which AI reads the statements. Files are only ever sent to this one.
AI_PROVIDER = (os.environ.get('AI_PROVIDER') or 'gemini').strip().lower()
if AI_PROVIDER not in {'gemini', 'mistral'}:
    raise RuntimeError('AI_PROVIDER must be "gemini" or "mistral".')
GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY')
GEMINI_MODEL = os.environ.get('GEMINI_MODEL', 'gemini-3.5-flash-lite')
MISTRAL_API_KEY = os.environ.get('MISTRAL_API_KEY')
MISTRAL_MODEL = os.environ.get('MISTRAL_MODEL') or 'mistral-small-latest'
MISTRAL_OCR_MODEL = os.environ.get('MISTRAL_OCR_MODEL') or 'mistral-ocr-latest'
# Only the EU endpoint promises to process the data in the EU. The general one,
# api.mistral.ai, does not commit to a location.
MISTRAL_BASE_URL = (os.environ.get('MISTRAL_BASE_URL') or 'https://api.eu.mistral.ai').rstrip('/')
if not MISTRAL_BASE_URL.startswith('https://'):
    raise RuntimeError('MISTRAL_BASE_URL must start with https://.')
# The GEMINI_ names are from before there were several providers. Mistral needs
# two requests and writes long statements more slowly.
AI_TIMEOUT_SECONDS = int(
    os.environ.get('AI_TIMEOUT_SECONDS')
    or os.environ.get('GEMINI_TIMEOUT_SECONDS')
    or (600 if AI_PROVIDER == 'mistral' else 180)
)
# Statements still 'processing' after this time lost their worker.
STUCK_STATEMENT_MINUTES = 60
if not 1 <= AI_TIMEOUT_SECONDS <= 3000:  # The task itself may take two minutes longer.
    raise RuntimeError('AI_TIMEOUT_SECONDS must be between 1 and 3000.')
REDIS_URL = os.environ.get('REDIS_URL')
CELERY_BROKER_URL = os.environ.get(
    'CELERY_BROKER_URL', 'redis://redis:6379/0'
)
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_TIMEZONE = 'UTC'
CELERY_TASK_IGNORE_RESULT = True
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_BEAT_SCHEDULE = {
    'delete-expired-data': {
        'task': 'statements.tasks.delete_expired_data_task',
        'schedule': crontab(hour=3, minute=0),
    },
    'fail-stuck-statements': {
        'task': 'statements.tasks.fail_stuck_statements_task',
        'schedule': timedelta(minutes=10),
        'options': {'expires': 600},
    },
}
# Keep requests that queue a task from hanging when Redis is unreachable.
CELERY_BROKER_TRANSPORT_OPTIONS = {'socket_connect_timeout': 2, 'socket_timeout': 5}

# GDPR: max. number of days a bank statement (incl. PDF + transactions) is
# retained before it becomes eligible for deletion by the
# `delete_expired_data` management command.
DATA_RETENTION_DAYS = int(os.environ.get('DATA_RETENTION_DAYS') or 365)
# How long clients can ask which statements were deleted. Only IDs are kept.
DELETED_STATEMENT_RETENTION_DAYS = 365
# Registrations that were never confirmed are deleted after this many days.
UNCONFIRMED_ACCOUNT_RETENTION_DAYS = int(
    os.environ.get('UNCONFIRMED_ACCOUNT_RETENTION_DAYS') or 7
)
API_USAGE_TRACKING_ENABLED = env_bool('API_USAGE_TRACKING_ENABLED', True)
API_USAGE_RETENTION_DAYS = int(os.environ.get('API_USAGE_RETENTION_DAYS', '90'))
AUDIT_LOG_RETENTION_DAYS = int(os.environ.get('AUDIT_LOG_RETENTION_DAYS', '365'))
AI_MONTHLY_LIMIT_PER_USER = int(
    os.environ.get('AI_MONTHLY_LIMIT_PER_USER')
    or os.environ.get('GEMINI_MONTHLY_LIMIT_PER_USER')
    or 0
)
# The admin has full access to every account. Outside of development it is only
# reachable when it is switched on deliberately.
ADMIN_ENABLED = env_bool('ADMIN_ENABLED', DEBUG)
TWO_FACTOR_ENABLED = env_bool('TWO_FACTOR_ENABLED', True)
TWO_FACTOR_ISSUER = os.environ.get('TWO_FACTOR_ISSUER', 'Statement AI')
# Comma-separated. The first key encrypts, all keys decrypt, so a new key can be
# put in front while old secrets stay readable.
TWO_FACTOR_ENCRYPTION_KEYS = env_list('TWO_FACTOR_ENCRYPTION_KEY') or [
    base64.urlsafe_b64encode(
        hashlib.sha256(f'{SECRET_KEY}:statement-ai-two-factor'.encode()).digest()
    ).decode()
]
# Changing this key invalidates all existing recovery codes.
RECOVERY_CODE_KEY = os.environ.get('RECOVERY_CODE_KEY') or SECRET_KEY
# Recognizes accounts by their number without storing it. Changing this key makes
# all known accounts unrecognizable, so production needs one of its own that
# does not change together with SECRET_KEY.
ACCOUNT_NUMBER_KEY = os.environ.get('ACCOUNT_NUMBER_KEY', '')
if not DEBUG and (len(ACCOUNT_NUMBER_KEY) < 32 or ACCOUNT_NUMBER_KEY == SECRET_KEY):
    raise RuntimeError(
        'ACCOUNT_NUMBER_KEY must be set in production to a random value of its own '
        'with at least 32 characters. Never change it later.'
    )
ACCOUNT_NUMBER_KEY = ACCOUNT_NUMBER_KEY or f'{SECRET_KEY}:statement-ai-account-number'
TWO_FACTOR_CHALLENGE_TIMEOUT_SECONDS = int(
    os.environ.get('TWO_FACTOR_CHALLENGE_TIMEOUT_SECONDS', '300')
)
TWO_FACTOR_MAX_CHALLENGE_ATTEMPTS = int(
    os.environ.get('TWO_FACTOR_MAX_CHALLENGE_ATTEMPTS', '5')
)
TWO_FACTOR_RECOVERY_CODE_COUNT = int(
    os.environ.get('TWO_FACTOR_RECOVERY_CODE_COUNT', '10')
)
# 0 does not mean "forever": the next cleanup would delete everything.
if DATA_RETENTION_DAYS < 1:
    raise RuntimeError('DATA_RETENTION_DAYS must be at least 1.')
if UNCONFIRMED_ACCOUNT_RETENTION_DAYS < 1:
    raise RuntimeError('UNCONFIRMED_ACCOUNT_RETENTION_DAYS must be at least 1.')
if API_USAGE_RETENTION_DAYS < 1:
    raise RuntimeError('API_USAGE_RETENTION_DAYS must be at least 1.')
if AUDIT_LOG_RETENTION_DAYS < 1:
    raise RuntimeError('AUDIT_LOG_RETENTION_DAYS must be at least 1.')
if AI_MONTHLY_LIMIT_PER_USER < 0:
    raise RuntimeError('AI_MONTHLY_LIMIT_PER_USER cannot be negative.')
if TWO_FACTOR_CHALLENGE_TIMEOUT_SECONDS < 30:
    raise RuntimeError('TWO_FACTOR_CHALLENGE_TIMEOUT_SECONDS must be at least 30.')
if TWO_FACTOR_MAX_CHALLENGE_ATTEMPTS < 1:
    raise RuntimeError('TWO_FACTOR_MAX_CHALLENGE_ATTEMPTS must be at least 1.')
if TWO_FACTOR_RECOVERY_CODE_COUNT < 1:
    raise RuntimeError('TWO_FACTOR_RECOVERY_CODE_COUNT must be at least 1.')

if DEBUG:
    ALLOWED_HOSTS = ['*']
    CORS_ALLOW_ALL_ORIGINS = True
else:
    if ((MISTRAL_API_KEY if AI_PROVIDER == 'mistral' else GEMINI_API_KEY) or '') in PUBLIC_PLACEHOLDERS:
        raise RuntimeError(f'{AI_PROVIDER.upper()}_API_KEY must be set in production.')
    ALLOWED_HOSTS = env_list('ALLOWED_HOSTS')
    if not ALLOWED_HOSTS or '*' in ALLOWED_HOSTS:
        raise RuntimeError('ALLOWED_HOSTS must list the public host names in production.')
    CORS_ALLOW_ALL_ORIGINS = False
    CORS_ALLOWED_ORIGINS = env_list('CORS_ALLOWED_ORIGINS')
# Browsers hide this header from websites on another domain unless it is named here.
CORS_EXPOSE_HEADERS = ['Retry-After']

# --------------------------------------------------------------------------
# HTTPS
#
# TLS ends at a reverse proxy. X-Forwarded-Proto is only believed when
# NUM_PROXIES says there is one; otherwise clients could fake it.
# --------------------------------------------------------------------------
NUM_PROXIES = int(os.environ.get('NUM_PROXIES') or 0)
if NUM_PROXIES > 0:
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SECURE_SSL_REDIRECT = env_bool('SECURE_SSL_REDIRECT', not DEBUG)
SECURE_REDIRECT_EXEMPT = [r'^health/$']  # Called over HTTP inside the container.
SECURE_HSTS_SECONDS = int(os.environ.get('SECURE_HSTS_SECONDS') or (0 if DEBUG else 31536000))
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
SESSION_COOKIE_AGE = 8 * 60 * 60  # Only the admin uses sessions.
# Subdomains and browser preload lists affect other sites of the operator, so
# they are left to the reverse proxy.
SILENCED_SYSTEM_CHECKS = ['security.W005', 'security.W021']

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    # Third party apps
    'rest_framework',
    'rest_framework_simplejwt',
    'rest_framework_simplejwt.token_blacklist',
    'corsheaders',
    # Local apps
    'statements',
]

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'statements.middleware.RequestSizeLimitMiddleware',
    'statements.middleware.APIUsageTrackingMiddleware',
    'statements.middleware.APIRateLimitMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'statement_ai.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'statement_ai.wsgi.application'

# --------------------------------------------------------------------------
# Database
#
# Two modes, controlled by DB_ENGINE:
#   - "local"    (default) -> the docker-compose "db" Postgres container
#   - "supabase" -> a hosted Supabase Postgres instance
#
# Both are plain PostgreSQL under the hood, so the same Django models /
# migrations work unchanged either way - only the connection details differ.
# --------------------------------------------------------------------------
DB_ENGINE = os.environ.get('DB_ENGINE', 'local')

if DB_ENGINE == 'supabase':
    # 'require' encrypts but accepts any server. With the certificate from the
    # Supabase dashboard the identity of the server is verified as well.
    SUPABASE_TLS = {'sslmode': os.environ.get('SUPABASE_DB_SSLMODE') or 'require'}
    if os.environ.get('SUPABASE_DB_SSLROOTCERT'):
        SUPABASE_TLS = {
            'sslmode': 'verify-full',
            'sslrootcert': os.environ['SUPABASE_DB_SSLROOTCERT'],
        }
    # Values come from Supabase Dashboard -> Project Settings -> Database
    # -> "Connection parameters" (use the "Session pooler" or "Transaction
    # pooler" host for most deployments; the direct host also works for
    # low-traffic / single-instance setups).
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': os.environ.get('SUPABASE_DB_NAME', 'postgres'),
            'USER': os.environ.get('SUPABASE_DB_USER'),
            'PASSWORD': os.environ.get('SUPABASE_DB_PASSWORD'),
            'HOST': os.environ.get('SUPABASE_DB_HOST'),
            'PORT': os.environ.get('SUPABASE_DB_PORT', '5432'),
            'OPTIONS': SUPABASE_TLS,
            'CONN_MAX_AGE': int(os.environ.get('SUPABASE_DB_CONN_MAX_AGE', '60')),
        }
    }
    if not DEBUG and not all([
        DATABASES['default']['USER'],
        DATABASES['default']['PASSWORD'],
        DATABASES['default']['HOST'],
    ]):
        raise RuntimeError(
            "DB_ENGINE=supabase requires SUPABASE_DB_HOST, SUPABASE_DB_USER "
            "and SUPABASE_DB_PASSWORD to be set."
        )
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': os.environ.get('POSTGRES_DB', 'statement_ai_db'),
            'USER': os.environ.get('POSTGRES_USER', 'statement_ai_user'),
            'PASSWORD': os.environ.get('POSTGRES_PASSWORD', ''),
            'HOST': os.environ.get('POSTGRES_HOST', 'db'),
            'PORT': os.environ.get('POSTGRES_PORT', '5432'),
        }
    }

    if not DEBUG and DATABASES['default']['PASSWORD'] in PUBLIC_PLACEHOLDERS:
        raise RuntimeError('POSTGRES_PASSWORD must be set to a private value in production.')

PASSWORD_MIN_LENGTH = int(os.environ.get('PASSWORD_MIN_LENGTH', '12'))
if PASSWORD_MIN_LENGTH < 1:
    raise RuntimeError('PASSWORD_MIN_LENGTH must be at least 1.')

AUTH_PASSWORD_VALIDATORS = []
if env_bool('PASSWORD_CHECK_USER_ATTRIBUTES', True):
    AUTH_PASSWORD_VALIDATORS.append(
        {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'}
    )
AUTH_PASSWORD_VALIDATORS.append({
    'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    'OPTIONS': {'min_length': PASSWORD_MIN_LENGTH},
})
if env_bool('PASSWORD_CHECK_COMMON', True):
    AUTH_PASSWORD_VALIDATORS.append(
        {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'}
    )
if env_bool('PASSWORD_CHECK_NUMERIC', True):
    AUTH_PASSWORD_VALIDATORS.append(
        {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'}
    )
if env_bool('PASSWORD_CHECK_SPECIAL_CHARACTERS', True):
    AUTH_PASSWORD_VALIDATORS.append(
        {'NAME': 'statements.password_validators.SpecialCharacterValidator'}
    )

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
# Uploaded statements. There is deliberately no MEDIA_URL route: files are only
# available through the authenticated download endpoint.
MEDIA_ROOT = BASE_DIR / 'media'

STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'whitenoise.storage.CompressedStaticFilesStorage'},
}

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'statements.authentication.SecurityVersionJWTAuthentication',
    ),
    'DEFAULT_PERMISSION_CLASSES': (
        'rest_framework.permissions.IsAuthenticated',
    ),
    # Ensures unhandled exceptions (e.g. a refresh token pointing at a
    # since-deleted user) come back as a clean JSON error instead of a
    # raw Django debug page / opaque 500. See statements/exceptions.py.
    'EXCEPTION_HANDLER': 'statements.exceptions.custom_exception_handler',
    'DEFAULT_PAGINATION_CLASS': 'statements.pagination.StandardPagination',
    'NUM_PROXIES': NUM_PROXIES,
}

# Checked against Content-Length before the body is read.
MAX_REQUEST_BYTES = 1024 * 1024
MAX_UPLOAD_REQUEST_BYTES = 11 * 1024 * 1024  # 10 MB file plus form overhead.

API_RATE_LIMITS = {
    'anonymous': {'limit': 60, 'window_seconds': 60},
    'authenticated': {'limit': 120, 'window_seconds': 60},
    'registration': {'limit': 5, 'window_seconds': 60 * 60},
    'registration_confirmation': {'limit': 10, 'window_seconds': 60 * 60},
    'registration_confirmation_email': {'limit': 3, 'window_seconds': 60 * 60},
    'two_factor_management': {'limit': 10, 'window_seconds': 60 * 60},
    'two_factor_login': {'limit': 10, 'window_seconds': 60 * 60},
    'login': {'limit': 10, 'window_seconds': 60},
    'admin_login': {'limit': 10, 'window_seconds': 15 * 60},
    'account_delete': {'limit': 5, 'window_seconds': 60 * 60},
    'data_export': {'limit': 5, 'window_seconds': 60 * 60},
    'password_reset': {'limit': 5, 'window_seconds': 60 * 60},
    'password_reset_email': {'limit': 3, 'window_seconds': 60 * 60},
    'password_reset_confirm': {'limit': 10, 'window_seconds': 60 * 60},
    'upload': {'limit': 20, 'window_seconds': 60 * 60},
}

CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
    }
}

if REDIS_URL:
    CACHES['default'] = {
        'BACKEND': 'django_redis.cache.RedisCache',
        'LOCATION': REDIS_URL,
        'OPTIONS': {
            'CLIENT_CLASS': 'django_redis.client.DefaultClient',
            'SOCKET_CONNECT_TIMEOUT': 2,
            'SOCKET_TIMEOUT': 2,
        },
        'KEY_PREFIX': 'statement_ai',
    }
elif not DEBUG:
    raise RuntimeError('REDIS_URL must be set in production for shared rate limits.')

EMAIL_BACKEND = os.environ.get('EMAIL_BACKEND') or (
    'django.core.mail.backends.console.EmailBackend'
    if DEBUG else 'django.core.mail.backends.smtp.EmailBackend'
)
EMAIL_HOST = os.environ.get('EMAIL_HOST', '')
EMAIL_PORT = int(os.environ.get('EMAIL_PORT') or 587)
EMAIL_HOST_USER = os.environ.get('EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = os.environ.get('EMAIL_HOST_PASSWORD', '')
EMAIL_USE_TLS = env_bool('EMAIL_USE_TLS')
EMAIL_USE_SSL = env_bool('EMAIL_USE_SSL')
EMAIL_TIMEOUT = int(os.environ.get('EMAIL_TIMEOUT') or 10)
EMAIL_USE_HTML_TEMPLATES = env_bool('EMAIL_USE_HTML_TEMPLATES')
DEFAULT_FROM_EMAIL = os.environ.get('DEFAULT_FROM_EMAIL') or 'webmaster@localhost'
PASSWORD_RESET_TIMEOUT = int(os.environ.get('PASSWORD_RESET_TIMEOUT') or 3600)
PASSWORD_RESET_URL = os.environ.get('PASSWORD_RESET_URL') or (
    'http://localhost:3000/reset-password/' if DEBUG else ''
)
REGISTRATION_CONFIRMATION_URL = os.environ.get('REGISTRATION_CONFIRMATION_URL') or (
    'http://localhost:3000/confirm-email/' if DEBUG else ''
)

if EMAIL_USE_TLS and EMAIL_USE_SSL:
    raise RuntimeError('EMAIL_USE_TLS and EMAIL_USE_SSL cannot both be enabled.')

if not DEBUG:
    if not EMAIL_HOST or DEFAULT_FROM_EMAIL == 'webmaster@localhost':
        raise RuntimeError('EMAIL_HOST and DEFAULT_FROM_EMAIL must be set in production.')
    if not EMAIL_USE_TLS and not EMAIL_USE_SSL:
        raise RuntimeError('EMAIL_USE_TLS or EMAIL_USE_SSL must be enabled in production.')
    reset_url = urlsplit(PASSWORD_RESET_URL)
    if reset_url.scheme != 'https' or not reset_url.netloc:
        raise RuntimeError('PASSWORD_RESET_URL must be an absolute HTTPS URL in production.')
    confirmation_url = urlsplit(REGISTRATION_CONFIRMATION_URL)
    if confirmation_url.scheme != 'https' or not confirmation_url.netloc:
        raise RuntimeError(
            'REGISTRATION_CONFIRMATION_URL must be an absolute HTTPS URL in production.'
        )

# Every refresh extends the login by this time.
REFRESH_TOKEN_LIFETIME_DAYS = int(os.environ.get('REFRESH_TOKEN_LIFETIME_DAYS') or 30)
if REFRESH_TOKEN_LIFETIME_DAYS < 1:
    raise RuntimeError('REFRESH_TOKEN_LIFETIME_DAYS must be at least 1.')
# A refresh may be repeated for this long, in case the answer was lost.
REFRESH_TOKEN_GRACE_SECONDS = 60

SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(minutes=15),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=REFRESH_TOKEN_LIFETIME_DAYS),
    # Every refresh returns a new refresh token and invalidates the old one after
    # the grace period. See statements/sessions.py.
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
    'AUTH_HEADER_TYPES': ('Bearer',),
    'CHECK_REVOKE_TOKEN': True,
}
