"""Finding changes, error codes, and completeness of export and deletion."""

import ast
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import Client, SimpleTestCase, override_settings
from django.utils import timezone

from ..models import BankStatement, DeletedStatement, OwnName
from .test_bank_accounts import IBAN_A
from .test_processing import PASSWORD
from .test_transfers import OUT, TransferTestCase

User = get_user_model()


class ChangesTests(TransferTestCase):
    def changes(self, since):
        response = self.client.get('/api/statements/', {'updated_since': since.isoformat()})
        self.assertEqual(response.status_code, 200, response.content)
        return [row['id'] for row in response.data['results']], response.data['deleted_ids']

    def test_changed_and_deleted_statements(self):
        old, changed, deleted, bulk = (self.statement() for _ in range(4))
        long_ago = timezone.now() - timedelta(days=30)
        BankStatement.objects.update(updated_at=long_ago)
        since = timezone.now()
        self.patch(self.add(changed), category='Travel & Vacations')
        self.client.delete(f'/api/statements/{deleted.pk}/')

        self.assertEqual(self.changes(since), ([changed.pk], [deleted.pk]))

        BankStatement.objects.filter(pk=bulk.pk).update(uploaded_at=timezone.now() - timedelta(days=9999))
        call_command('delete_expired_data', verbosity=0)
        self.assertEqual(self.changes(since)[1], [deleted.pk, bulk.pk])
        self.client.delete('/api/statements/delete-all/')
        self.assertEqual(self.changes(since), ([], sorted([old.pk, changed.pk, deleted.pk, bulk.pk])))
        self.assertEqual(self.changes(timezone.now()), ([], []))

    def test_time_for_the_next_request(self):
        before = timezone.now()
        data = self.client.get('/api/statements/').data
        self.assertNotIn('deleted_ids', data)
        self.assertLess(data['synced_at'], before)
        self.assertGreater(data['synced_at'], before - timedelta(minutes=2))
        text = self.client.get('/api/statements/').json()['synced_at']
        self.assertEqual(self.client.get('/api/statements/', {'updated_since': text}).status_code, 200)

    def test_invalid_times(self):
        for value in ('yesterday', '2026-13-01', '0001-01-01T00:00:00+14:00', '\0'):
            with self.subTest(value):
                response = self.client.get('/api/statements/', {'updated_since': value})
                self.assertEqual((response.status_code, response.data['code']), (400, 'invalid_input'))
        response = self.client.get('/api/statements/?updated_since=2020-01-01T00:00:00Z')
        self.assertEqual((response.status_code, response.data['code']), (400, 'updated_since_too_old'))

    def test_deletions_of_other_users_are_not_shown_and_old_ones_forgotten(self):
        bob = User.objects.create_user('bob', 'bob@example.com', PASSWORD)
        BankStatement.objects.create(user=bob, file=self.pdf()).delete()
        self.assertEqual(self.changes(timezone.now() - timedelta(days=1)), ([], []))
        DeletedStatement.objects.update(deleted_at=timezone.now() - timedelta(days=366))
        call_command('delete_expired_data', verbosity=0)
        self.assertFalse(DeletedStatement.objects.exists())

    def test_transactions_by_date(self):
        for day in ('2026-01-31', '2026-02-01', '2026-02-28', '2026-03-01'):
            self.add(date=day)
        for query, count in (
            ('date_from=2026-02-01&date_to=2026-02-28', 2), ('date_from=2026-02-01', 3), ('date_to=2026-01-31', 1),
        ):
            self.assertEqual(self.client.get(f'/api/transactions/?{query}').data['count'], count, query)
        for query in ('date_from=01.02.2026', 'date_to=2026-02-30', 'date_from=%00'):
            self.assertEqual(self.client.get(f'/api/transactions/?{query}').status_code, 400)


class ErrorCodeTests(TransferTestCase):
    def test_every_kind_of_error_has_a_code(self):
        def code(response):
            return response.status_code, response.json()['code']

        statement = self.statement()
        for response, expected in (
            (self.client.get('/api/statements/999999/'), (404, 'not_found')),
            (self.client.put(f'/api/statements/{statement.pk}/'), (405, 'method_not_allowed')),
            (self.client.post('/api/statements/upload/', {}), (400, 'no_file')),
            (self.client.post('/api/accounts/', {}, format='json'), (400, 'invalid_input')),
            (self.client.post('/api/accounts/', '{', content_type='application/json'), (400, 'parse_error')),
            (self.client.post('/api/accounts/', 'x', content_type='text/plain'), (415, 'unsupported_media_type')),
            (self.client.post('/api/auth/logout/', {'refresh': 'x'}, format='json'), (400, 'invalid_refresh_token')),
            (self.client.get('/api/unknown/'), (404, 'not_found')),
            (self.client.generic('POST', '/api/accounts/', b'', CONTENT_LENGTH='9999999'), (413, 'request_too_large')),
        ):
            self.assertEqual(code(response), expected)

        self.client.credentials()
        self.assertEqual(code(self.client.get('/api/statements/')), (401, 'not_authenticated'))
        wrong = {'username': 'alice', 'password': 'x'}
        self.assertEqual(code(self.client.post('/api/auth/login/', wrong)), (401, 'no_active_account'))
        link = {'uid': 'x', 'token': 'x'}
        self.assertEqual(code(self.client.post('/api/auth/register/confirm/', link)), (400, 'invalid_link'))
        for _ in range(5):
            response = self.client.post('/api/auth/login/', wrong)
        self.assertEqual(code(response), (429, 'rate_limited'))
        self.client.credentials(HTTP_AUTHORIZATION='Bearer x')
        self.assertEqual(code(self.client.get('/api/statements/')), (401, 'token_not_valid'))

    def test_errors_never_repeat_characters_that_cannot_be_sent(self):
        transaction = self.read(IBAN_A, [OUT]).transactions.get()
        response = self.client.patch(
            f'/api/transactions/{transaction.pk}/', '{"category": "\\ud800"}', content_type='application/json'
        )
        self.assertEqual((response.status_code, response.json()['code']), (400, 'invalid_input'))

    def test_a_field_called_code_keeps_its_messages(self):
        response = self.client.post('/api/auth/2fa/enable/', {}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIsInstance(response.data['code'], list)

    def test_server_errors(self):
        self.client.raise_request_exception = False
        with patch('statements.views.statements.AnalyticsView.get', side_effect=RuntimeError):
            response = self.client.get('/api/statements/analytics/')
        self.assertEqual((response.status_code, response.data['code']), (500, 'server_error'))
        with patch('statements.middleware.hit_rate_limit', side_effect=RuntimeError):
            response = Client(raise_request_exception=False).get('/api/statements/')
        self.assertEqual((response.status_code, response.json()['code']), (500, 'server_error'))

    @override_settings(DEBUG=False)
    def test_pages_outside_the_api_are_unchanged(self):
        self.assertIn('text/html', Client().get('/unknown/')['Content-Type'])


class ErrorSourceTests(SimpleTestCase):
    def test_no_error_response_without_a_code(self):
        for path in Path(__file__).parents[1].rglob('*.py'):
            if 'tests' in path.parts:
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Dict):
                    keys = {key.value for key in node.keys if isinstance(key, ast.Constant)}
                    if 'error' in keys:
                        self.assertTrue(keys & {'code', 'error_code'}, f'{path}:{node.lineno}')


class PersonalDataTests(TransferTestCase):
    def fill(self):
        statement = self.read(IBAN_A, [OUT, OUT])
        self.upload()
        first, second = statement.transactions.all()
        self.patch(first, category='Travel & Vacations', apply_to_payee=True)
        self.patch(second, own_transfer=False)
        OwnName.objects.create(user=self.user, name='Alice', name_key='alice')
        self.statement().delete()

    def test_export_contains_all_new_data(self):
        self.fill()
        data = self.client.get('/api/auth/export/').json()
        for name in ('accounts', 'own_names', 'category_rules', 'sessions', 'deleted_statements'):
            self.assertEqual(len(data[name]), 1, name)
        statement = next(row for row in data['statements'] if row['transactions'])
        self.assertTrue({'balance_matches', 'account_id', 'updated_at', 'error_code'} <= statement.keys())
        self.assertTrue({'own_transfer', 'category_edited', 'suggested_match_ids'} <= statement['transactions'][0].keys())

    def test_deleting_the_user_deletes_everything(self):
        self.fill()
        response = self.client.delete('/api/auth/account/', {'password': PASSWORD}, format='json')
        self.assertEqual(response.status_code, 200)
        kept = {
            model.__name__ for model in apps.get_app_config('statements').get_models(include_auto_created=True)
            if model.objects.exists()
        }
        self.assertLessEqual(kept, {'AuditEvent', 'APIUsageRecord', 'GeminiUsageRecord'})
