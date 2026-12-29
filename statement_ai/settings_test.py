"""Settings for the test suite. `manage.py test` selects them automatically.

Tests must never reach a hosted database, a real mail server or an AI, no
matter what the surrounding environment (for example a loaded .env) says.
"""

import os

os.environ.update({
    'DEBUG': '1',
    'SECRET_KEY': 'test-only-key-never-used-outside-the-test-suite-0123456789',
    'AI_PROVIDER': 'gemini',
    'GEMINI_API_KEY': 'test-only',
    'MISTRAL_API_KEY': 'test-only',
    'DB_ENGINE': 'local',
})

from .settings import *  # noqa: E402, F403

CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}
CELERY_BROKER_URL = 'memory://'
CELERY_TASK_ALWAYS_EAGER = True

# Real password hashing dominates the runtime and is not under test here.
PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']
