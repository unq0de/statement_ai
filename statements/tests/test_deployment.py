"""Production settings, key rotation and container files."""

import json
import os
import subprocess
import sys
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.conf import settings
from django.test import SimpleTestCase, TestCase, override_settings

from ..two_factor import decrypt_totp_secret, encrypt_totp_secret, hash_recovery_code

PRODUCTION = {
    'DEBUG': '0',
    'SECRET_KEY': 'k' * 60 + '0123456789',
    'ACCOUNT_NUMBER_KEY': 'a' * 40,
    'GEMINI_API_KEY': 'real-looking-key',
    'REDIS_URL': 'redis://redis:6379/1',
    'ALLOWED_HOSTS': 'api.example.com, .example.org',
    'CORS_ALLOWED_ORIGINS': 'https://app.example.com',
    'EMAIL_HOST': 'smtp.example.com',
    'EMAIL_USE_TLS': '1',
    'DEFAULT_FROM_EMAIL': 'no-reply@example.com',
    'PASSWORD_RESET_URL': 'https://app.example.com/reset/',
    'REGISTRATION_CONFIRMATION_URL': 'https://app.example.com/confirm/',
    'POSTGRES_PASSWORD': 'a-real-password',
    'NUM_PROXIES': '1',
}


class ProductionSettingsTests(SimpleTestCase):
    def load(self, names=(), **changes):
        """Import the real settings in a clean process."""
        env = {**PRODUCTION, **changes, 'PATH': os.environ['PATH']}
        code = (
            'import json; from statement_ai import settings as s; '
            f'print(json.dumps({{n: getattr(s, n, None) for n in {list(names)!r}}}))'
        )
        return subprocess.run(  # noqa: S603
            [sys.executable, '-c', code],
            env={key: value for key, value in env.items() if value is not None},
            cwd=settings.BASE_DIR, capture_output=True, text=True, timeout=60,
        )

    def values(self, *names, **changes):
        result = self.load(names, **changes)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_unsafe_values_stop_the_start(self):
        for changes in (
            {'SECRET_KEY': None},
            {'SECRET_KEY': 'change-me-to-a-long-random-string'},
            {'SECRET_KEY': 'too-short'},
            {'SECRET_KEY': 'fallback-secret-key', 'DEBUG': '1'},
            {'SECRET_KEY': None, 'DEBUG': '1'},
            {'GEMINI_API_KEY': 'your-gemini-api-key'},
            {'AI_PROVIDER': 'openai'},
            {'AI_PROVIDER': 'mistral'},  # Its own key is missing.
            {'MISTRAL_BASE_URL': 'http://api.eu.mistral.ai'},
            {'AI_MONTHLY_LIMIT_PER_USER': '-1'},
            {'DATA_RETENTION_DAYS': '0'},  # Would delete every statement.
            {'DATA_RETENTION_DAYS': '-1'},
            {'UNCONFIRMED_ACCOUNT_RETENTION_DAYS': '0'},
            {'ACCOUNT_NUMBER_KEY': None},
            {'ACCOUNT_NUMBER_KEY': 'too-short'},
            {'ACCOUNT_NUMBER_KEY': PRODUCTION['SECRET_KEY']},
            {'ALLOWED_HOSTS': ''},
            {'ALLOWED_HOSTS': '*'},
            {'POSTGRES_PASSWORD': None},
            {'POSTGRES_PASSWORD': 'statement_ai_password'},
            {'POSTGRES_PASSWORD': 'Test123!'},
        ):
            with self.subTest(changes):
                result = self.load(**changes)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('RuntimeError', result.stderr)

    def test_secure_defaults(self):
        values = self.values(
            'SECURE_SSL_REDIRECT', 'SESSION_COOKIE_SECURE', 'CSRF_COOKIE_SECURE', 'SECURE_HSTS_SECONDS',
            'SECURE_PROXY_SSL_HEADER', 'ALLOWED_HOSTS', 'ADMIN_ENABLED', 'CORS_ALLOW_ALL_ORIGINS',
        )
        self.assertTrue(values['SECURE_SSL_REDIRECT'])
        self.assertTrue(values['SESSION_COOKIE_SECURE'] and values['CSRF_COOKIE_SECURE'])
        self.assertGreater(values['SECURE_HSTS_SECONDS'], 0)
        self.assertEqual(values['SECURE_PROXY_SSL_HEADER'], ['HTTP_X_FORWARDED_PROTO', 'https'])
        self.assertEqual(values['ALLOWED_HOSTS'], ['api.example.com', '.example.org'])
        self.assertFalse(values['ADMIN_ENABLED'] or values['CORS_ALLOW_ALL_ORIGINS'])

    def test_only_the_chosen_ai_needs_a_key(self):
        values = self.values(
            'AI_PROVIDER', 'MISTRAL_BASE_URL', AI_PROVIDER='Mistral', MISTRAL_API_KEY='key', GEMINI_API_KEY=None
        )
        self.assertEqual(values, {'AI_PROVIDER': 'mistral', 'MISTRAL_BASE_URL': 'https://api.eu.mistral.ai'})
        self.assertEqual(self.values('AI_PROVIDER', AI_PROVIDER='')['AI_PROVIDER'], 'gemini')

    def test_former_names_of_the_limits_still_work(self):
        names = ('AI_MONTHLY_LIMIT_PER_USER', 'AI_TIMEOUT_SECONDS')
        old = {'GEMINI_MONTHLY_LIMIT_PER_USER': '50', 'GEMINI_TIMEOUT_SECONDS': '90'}
        self.assertEqual(self.values(*names), dict(zip(names, (0, 180), strict=True)))
        self.assertEqual(self.values(*names, **old), dict(zip(names, (50, 90), strict=True)))
        new = {'AI_MONTHLY_LIMIT_PER_USER': '0', 'AI_TIMEOUT_SECONDS': '60'}
        self.assertEqual(self.values(*names, **old, **new), dict(zip(names, (0, 60), strict=True)))

    def test_mistral_gets_more_time(self):
        mistral = {'AI_PROVIDER': 'mistral', 'MISTRAL_API_KEY': 'key'}
        for changes, expected in (
            ({}, 180), (mistral, 600), ({**mistral, 'AI_TIMEOUT_SECONDS': ''}, 600),
            ({**mistral, 'AI_TIMEOUT_SECONDS': '90'}, 90),
        ):
            with self.subTest(changes):
                values = self.values('AI_TIMEOUT_SECONDS', 'STUCK_STATEMENT_MINUTES', **changes)
                self.assertEqual(values['AI_TIMEOUT_SECONDS'], expected)
                self.assertLess(expected + 120, values['STUCK_STATEMENT_MINUTES'] * 60)
        self.assertNotEqual(self.load(AI_TIMEOUT_SECONDS='3500').returncode, 0)
        self.assertNotEqual(self.load(AI_TIMEOUT_SECONDS='-5').returncode, 0)

    def test_forwarded_protocol_is_only_trusted_behind_a_proxy(self):
        self.assertIsNone(self.values('SECURE_PROXY_SSL_HEADER', NUM_PROXIES='0')['SECURE_PROXY_SSL_HEADER'])

    def test_supabase_certificate_enables_full_verification(self):
        supabase = {
            'DB_ENGINE': 'supabase', 'SUPABASE_DB_HOST': 'h', 'SUPABASE_DB_USER': 'u',
            'SUPABASE_DB_PASSWORD': 'p', 'POSTGRES_PASSWORD': None,
        }
        options = self.values('DATABASES', **supabase)['DATABASES']['default']['OPTIONS']
        self.assertEqual(options, {'sslmode': 'require'})
        options = self.values(
            'DATABASES', **supabase, SUPABASE_DB_SSLROOTCERT='/certs/supabase.crt'
        )['DATABASES']['default']['OPTIONS']
        self.assertEqual(options, {'sslmode': 'verify-full', 'sslrootcert': '/certs/supabase.crt'})

    def test_scheduled_tasks_exist(self):
        import statements.tasks as tasks

        for entry in settings.CELERY_BEAT_SCHEDULE.values():
            self.assertTrue(hasattr(tasks, entry['task'].rsplit('.', 1)[1]), entry['task'])


class KeyRotationTests(SimpleTestCase):
    def test_totp_secrets_survive_a_key_change(self):
        old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
        with override_settings(TWO_FACTOR_ENCRYPTION_KEYS=[old]):
            encrypted = encrypt_totp_secret('SECRET')
        with override_settings(TWO_FACTOR_ENCRYPTION_KEYS=[new, old]):
            self.assertEqual(decrypt_totp_secret(encrypted), 'SECRET')
            encrypted = encrypt_totp_secret('SECRET')
        with override_settings(TWO_FACTOR_ENCRYPTION_KEYS=[new]):
            self.assertEqual(decrypt_totp_secret(encrypted), 'SECRET')

    def test_recovery_codes_do_not_depend_on_the_django_key(self):
        with override_settings(RECOVERY_CODE_KEY='r'):
            with override_settings(SECRET_KEY='one'):
                first = hash_recovery_code('ABCD')
            with override_settings(SECRET_KEY='two'):
                self.assertEqual(hash_recovery_code('ABCD'), first)


class HealthTests(TestCase):
    def test_health_does_not_name_components(self):
        self.assertEqual(self.client.get('/health/').json(), {'status': 'ok'})
        with patch('statements.views.health.cache.set', side_effect=OSError):
            response = self.client.get('/health/')
        self.assertEqual((response.status_code, response.json()), (503, {'status': 'error'}))

    @override_settings(SECURE_SSL_REDIRECT=True)
    def test_health_works_without_tls_inside_the_container(self):
        self.assertEqual(self.client.get('/health/').status_code, 200)
        self.assertEqual(self.client.get('/api/statements/').status_code, 301)
