"""Security regression tests for uploads, files and AI processing."""

import json
import os
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import httpx2
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import DatabaseError, connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from ..models import AuditEvent, BankStatement, GeminiUsageRecord, Transaction, UserSecuritySettings
from ..services import StatementProcessingError, process_pdf_statement_with_gemini
from ..tasks import fail_stuck_statements_task, process_statement_task

User = get_user_model()
PASSWORD = 'StrongPass123!'
PDF = b'%PDF-1.4 test'
ROW = {
    'date': '2026-01-31',
    'amount': -12.5,
    'payee_payer': 'Shop',
    'description': 'Food',
    'transaction_type': 'CARD_PAYMENT',
    'category': 'Groceries & Food',
}


class StatementTestCase(TestCase):
    def setUp(self):
        cache.clear()
        media = TemporaryDirectory()
        self.addCleanup(media.cleanup)
        self.media_root = Path(media.name)
        overrides = override_settings(MEDIA_ROOT=media.name)
        overrides.enable()
        self.addCleanup(overrides.disable)

        self.user = User.objects.create_user('alice', 'alice@example.com', PASSWORD)
        self.client = APIClient()
        response = self.client.post(
            '/api/auth/login/', {'username': 'alice', 'password': PASSWORD}, format='json'
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")

    def pdf(self, name='Jane Doe DE89370400440532013000.pdf'):
        return SimpleUploadedFile(name, PDF, content_type='application/pdf')

    def statement(self, **kwargs):
        return BankStatement.objects.create(user=self.user, file=self.pdf(), **kwargs)

    def upload(self):
        with patch('statements.views.statements.process_statement_task.delay') as delay:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post('/api/statements/upload/', {'file': self.pdf()})
        self.delay = delay
        return response

    def files(self):
        return [path for path in self.media_root.rglob('*') if path.is_file()]


class FileLifecycleTests(StatementTestCase):
    def test_every_way_of_deleting_removes_the_file(self):
        def account():
            self.client.delete('/api/auth/account/', {'password': PASSWORD}, format='json')

        for name, delete in {
            'single': lambda: self.client.delete(f'/api/statements/{BankStatement.objects.get().pk}/'),
            'bulk': lambda: self.client.delete('/api/statements/delete-all/'),
            'retention': lambda: call_command('delete_expired_data', verbosity=0),
            'account': account,
        }.items():
            with self.subTest(name):
                statement = self.statement()
                BankStatement.objects.update(uploaded_at=timezone.now() - timedelta(days=9999))
                self.assertTrue(os.path.exists(statement.file.path))
                with self.captureOnCommitCallbacks(execute=True):
                    delete()
                self.assertEqual(self.files(), [])
                self.assertFalse(BankStatement.objects.exists())

    def test_deleting_a_user_in_the_admin_removes_the_files(self):
        self.statement()
        with self.captureOnCommitCallbacks(execute=True):
            User.objects.filter(pk=self.user.pk).delete()
        self.assertEqual(self.files(), [])

    def test_failed_upload_leaves_no_file(self):
        with patch('statements.views.statements.record_audit_event', side_effect=DatabaseError):
            response = self.upload()

        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.files(), [])
        self.assertFalse(BankStatement.objects.exists())

    def test_cleanup_removes_old_orphans_only(self):
        kept = self.statement()
        folder = Path(kept.file.path).parent
        old, fresh = folder / 'old.pdf', folder / 'fresh.pdf'
        for path in (old, fresh):
            path.write_bytes(PDF)
        os.utime(old, (0, 0))
        os.utime(kept.file.path, (0, 0))

        call_command('delete_expired_data', verbosity=0)

        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(os.path.exists(kept.file.path))

    def test_one_failing_file_does_not_stop_the_cleanup(self):
        self.statement()
        BankStatement.objects.update(uploaded_at=timezone.now() - timedelta(days=9999))
        with patch('django.core.files.storage.FileSystemStorage.delete', side_effect=PermissionError):
            with self.captureOnCommitCallbacks(execute=True):
                call_command('delete_expired_data', verbosity=0)
        self.assertFalse(BankStatement.objects.exists())

    def test_cleanup_removes_old_unconfirmed_accounts_only(self):
        for name, pending, age in (('old', True, 30), ('new', True, 1), ('disabled', False, 30)):
            user = User.objects.create_user(name, f'{name}@example.com', PASSWORD, is_active=False)
            User.objects.filter(pk=user.pk).update(date_joined=timezone.now() - timedelta(days=age))
            UserSecuritySettings.objects.create(user=user, email_confirmation_pending=pending)

        call_command('delete_expired_data', verbosity=0)

        self.assertEqual(set(User.objects.values_list('username', flat=True)), {'alice', 'new', 'disabled'})

    def test_original_filename_and_path_are_not_kept_or_returned(self):
        statement = BankStatement.objects.get(pk=self.upload().data['statement_id'])

        self.assertNotIn('Jane', statement.file.name)
        for url in ('/api/statements/', f'/api/statements/{statement.pk}/', '/api/auth/export/'):
            self.assertNotIn(statement.file.name, self.client.get(url).content.decode())
        response = self.client.get(f'/api/statements/{statement.pk}/file/')
        self.assertIn(f'statement-{statement.pk}.pdf', response['Content-Disposition'])
        response.close()

    def test_missing_file_is_404(self):
        statement = BankStatement.objects.create(user=self.user, file='statements/gone.pdf')
        self.assertEqual(self.client.get(f'/api/statements/{statement.pk}/file/').status_code, 404)

    def test_media_is_never_served_directly(self):
        name = self.statement().file.name
        from django.urls import Resolver404, resolve

        with self.assertRaises(Resolver404):
            resolve(f'/media/{name}')


class UploadLimitTests(StatementTestCase):
    @override_settings(GEMINI_MONTHLY_LIMIT_PER_USER=1)
    def test_deleting_statements_does_not_reset_the_monthly_limit(self):
        self.assertEqual(self.upload().status_code, 202)
        self.client.delete('/api/statements/delete-all/')
        self.assertEqual(self.upload().status_code, 429)

    @override_settings(GEMINI_MONTHLY_LIMIT_PER_USER=1)
    def test_upload_that_could_not_be_queued_is_not_counted(self):
        with patch('statements.views.statements.process_statement_task.delay', side_effect=OSError):
            response = self.client.post('/api/statements/upload/', {'file': self.pdf()})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.upload().status_code, 202)

    def test_oversized_requests_are_rejected_before_parsing(self):
        for path, size in (('/api/auth/login/', 2 * 1024**2), ('/api/statements/upload/', 12 * 1024**2)):
            with self.subTest(path=path):
                response = self.client.generic(
                    'POST', path, b'{}', content_type='application/json', CONTENT_LENGTH=str(size)
                )
                self.assertEqual(response.status_code, 413)


class GeminiTestCase(StatementTestCase):
    def process(self, payload, statement=None):
        statement = statement or self.statement()
        text = payload if isinstance(payload, str) else json.dumps(payload)
        with patch('statements.services._get_gemini_client') as get_client:
            self.generate = get_client.return_value.models.generate_content
            self.generate.return_value = SimpleNamespace(text=text, usage_metadata=None)
            process_pdf_statement_with_gemini(statement)
        statement.refresh_from_db()
        return statement


class GeminiOutputTests(GeminiTestCase):
    def test_one_bad_row_never_costs_the_whole_statement(self):
        for name, change in {
            'german date': {'date': '31.01.2026'},
            'impossible date': {'date': '2026-02-30'},
            'nan': {'amount': float('nan')},
            'infinity': {'amount': float('inf')},
            'too large': {'amount': 1e15},
            'boolean amount': {'amount': True},
            'unknown type': {'transaction_type': 'GIFT'},
            'list type': {'transaction_type': ['INCOME']},
        }.items():
            with self.subTest(name):
                statement = self.process({'ai_evaluation': 'ok', 'transactions': [ROW, {**ROW, **change}]})
                self.assertEqual(statement.transactions.count(), 1)
                self.assertEqual(statement.skipped_transactions, 1)

        statement = self.process({'ai_evaluation': 'ok', 'transactions': [ROW, 'x', None, []]})
        self.assertEqual((statement.transactions.count(), statement.skipped_transactions), (1, 3))

    def test_harmless_defects_are_repaired(self):
        for name, change, field, expected in (
            ('null payee', {'payee_payer': None}, 'payee_payer', ''),
            ('null description', {'description': None}, 'description', ''),
            ('long payee', {'payee_payer': 'x' * 300}, 'payee_payer', 'x' * 255),
            ('nul byte', {'description': 'a\0b'}, 'description', 'ab'),
            ('list category', {'category': ['a']}, 'category', 'Miscellaneous & Other'),
        ):
            with self.subTest(name):
                statement = self.process({'ai_evaluation': 'ok', 'transactions': [{**ROW, **change}]})
                self.assertEqual(getattr(statement.transactions.get(), field), expected)

    def test_amounts_are_exact(self):
        statement = self.process(
            '{"ai_evaluation": "", "transactions": [' + json.dumps(ROW).replace('-12.5', '-9999999999.99') + ']}'
        )
        self.assertEqual(statement.transactions.get().amount, Decimal('-9999999999.99'))

    def test_unusable_answers_fail_cleanly(self):
        for payload in ('not json', '[]', '{"transactions": 5}', '', '{"ai_evaluation": "x"}'):
            with self.subTest(payload), self.assertRaises(StatementProcessingError):
                self.process(payload)

    def test_skipped_rows_are_reported_to_the_user(self):
        statement = self.process({'ai_evaluation': 'ok', 'transactions': [ROW, {}]})
        for url in (f'/api/statements/{statement.pk}/', f'/api/statements/{statement.pk}/status/'):
            self.assertEqual(self.client.get(url).data['skipped_transactions'], 1)

    def test_evaluation_text_is_limited(self):
        statement = self.process({'ai_evaluation': 'x' * 50_000, 'transactions': []})
        self.assertLessEqual(len(statement.ai_evaluation), 2000)

    def test_statement_content_is_not_logged(self):
        with self.assertLogs('statements.services', 'WARNING') as logs:
            self.process({'transactions': [{**ROW, 'amount': 'SECRET-IBAN', 'date': 'SECRET-DATE'}], 'ai_evaluation': ''})
        self.assertNotIn('SECRET', ''.join(logs.output))

    def test_instructions_are_separate_from_the_document(self):
        self.process({'ai_evaluation': '', 'transactions': []})
        config = self.generate.call_args.kwargs['config']
        self.assertIn('untrusted', config.system_instruction)
        self.assertEqual(config.response_mime_type, 'application/json')


class TaskTests(GeminiTestCase):
    def run_task(self, error):
        statement = self.statement()
        with patch('statements.tasks.process_pdf_statement_with_gemini', side_effect=error) as call:
            process_statement_task.apply(args=[statement.pk], throw=False)
        statement.refresh_from_db()
        return statement, call.call_count

    def test_permanent_errors_are_not_retried(self):
        statement, calls = self.run_task(StatementProcessingError('x'))
        self.assertEqual((statement.processing_status, calls), ('failed', 1))

    def test_temporary_errors_are_retried_then_failed(self):
        statement, calls = self.run_task(httpx2.ReadTimeout('slow'))
        self.assertEqual((statement.processing_status, calls), ('failed', 4))

    def test_deleted_statement_is_ignored(self):
        self.assertIsNone(process_statement_task.apply(args=[999_999], throw=True).result)

    def test_statement_deleted_during_processing(self):
        statement = self.statement()

        def delete(instance):
            BankStatement.objects.filter(pk=instance.pk).delete()
            raise DatabaseError('row is gone')

        with patch('statements.tasks.process_pdf_statement_with_gemini', side_effect=delete) as call:
            process_statement_task.apply(args=[statement.pk], throw=True)
        self.assertEqual(call.call_count, 1)

    def test_statements_stuck_in_processing_are_failed(self):
        stuck, running = self.statement(), self.statement()
        long_ago = timezone.now() - timedelta(hours=3)
        BankStatement.objects.filter(pk=stuck.pk).update(
            processing_status='processing', processing_started_at=long_ago
        )
        BankStatement.objects.filter(pk=running.pk).update(
            processing_status='processing', processing_started_at=timezone.now()
        )
        fail_stuck_statements_task()
        stuck.refresh_from_db()
        running.refresh_from_db()
        self.assertEqual((stuck.processing_status, running.processing_status), ('failed', 'processing'))
        self.assertTrue(AuditEvent.objects.filter(event_type='statement.processing.timed_out').exists())

    def test_hanging_requests_are_bounded(self):
        from django.conf import settings

        from ..services import _get_gemini_client

        with patch('statements.services.google_genai.Client') as client:
            _get_gemini_client()
        timeout = client.call_args.kwargs['http_options'].timeout / 1000
        self.assertLess(timeout, process_statement_task.soft_time_limit)
        self.assertLess(process_statement_task.soft_time_limit, process_statement_task.time_limit)
        self.assertLess(settings.STUCK_STATEMENT_MINUTES * 60, 24 * 3600)


class ListTests(StatementTestCase):
    def test_lists_are_paged(self):
        statement = self.statement()
        Transaction.objects.bulk_create(
            Transaction(statement=statement, date='2026-01-01', amount=n, description='', transaction_type='INCOME')
            for n in range(60)
        )
        first = self.client.get('/api/transactions/').data
        second = self.client.get('/api/transactions/?page=2').data
        self.assertEqual((first['count'], len(first['results']), len(second['results'])), (60, 50, 10))
        ids = {row['id'] for row in first['results'] + second['results']}
        self.assertEqual(len(ids), 60)
        self.assertEqual(len(self.client.get('/api/transactions/?page_size=9999').data['results']), 60)

    def test_statement_list_uses_constant_queries(self):
        def queries():
            with CaptureQueriesContext(connection) as context:
                self.client.get('/api/statements/')
            return len(context)

        self.statement()
        baseline = queries()
        for _ in range(10):
            self.statement()
        self.assertEqual(queries(), baseline)

    def test_bad_query_values_are_client_errors(self):
        for query in ('statement_id=abc', 'statement_id=99999999999999999999', 'q=%00', 'category=%00'):
            with self.subTest(query):
                self.assertEqual(self.client.get(f'/api/transactions/?{query}').status_code, 400)

    def test_export_contains_usage_and_audit_records(self):
        GeminiUsageRecord.objects.create(
            user=self.user, model_name='m', status='succeeded', duration_ms=1
        )
        self.client.get('/api/statements/')
        data = self.client.get('/api/auth/export/').data
        self.assertEqual(len(data['gemini_usage']), 1)
        self.assertTrue(data['audit_events'])
        self.assertTrue(data['api_usage'])


class ErrorHandlingTests(StatementTestCase):
    def test_internal_lookup_errors_are_not_reported_as_bad_tokens(self):
        self.client.raise_request_exception = False
        with patch('statements.views.statements.AnalyticsView.get', side_effect=BankStatement.DoesNotExist):
            self.assertEqual(self.client.get('/api/statements/analytics/').status_code, 500)
