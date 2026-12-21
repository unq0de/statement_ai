from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

User = get_user_model()


class HealthCheckTests(TestCase):
    def test_health_check_returns_ok(self):
        response = self.client.get('/health/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'status': 'ok'})

    def test_health_check_rejects_other_methods(self):
        response = self.client.post('/health/')

        self.assertEqual(response.status_code, 405)

    # AdminEmailHandler.emit renders the error template, which breaks on the
    # local Python 3.14 / Django 4.2 combination, so it is patched out.
    @patch('django.utils.log.AdminEmailHandler.emit')
    @patch('statements.views.health.connection')
    def test_health_check_reports_database_failure(self, db_connection, _mail_emit):
        db_connection.cursor.side_effect = RuntimeError('database down')

        response = self.client.get('/health/')

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {'status': 'error'})

    @patch('django.utils.log.AdminEmailHandler.emit')
    @patch('statements.views.health.cache')
    def test_health_check_reports_cache_failure(self, cache_client, _mail_emit):
        cache_client.set.side_effect = RuntimeError('cache down')

        response = self.client.get('/health/')

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {'status': 'error'})
