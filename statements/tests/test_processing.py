"""Security regression tests for uploads, files and AI processing."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

import httpx2
from celery.exceptions import SoftTimeLimitExceeded
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import DatabaseError, connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from google.genai import errors as genai_errors
from rest_framework.test import APIClient

from ..models import (
    AuditEvent,
    BankStatement,
    GeminiUsageRecord,
    MonthlyUploadCount,
    Transaction,
    UserSecuritySettings,
)
from ..services import StatementProcessingError, process_pdf_statement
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

    def upload(self, content=PDF):
        file = SimpleUploadedFile('statement.pdf', content, content_type='application/pdf')
        with patch('statements.views.statements.process_statement_task.delay') as delay:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post('/api/statements/upload/', {'file': file})
        self.delay = delay
        return response

    def retry(self, statement_id):
        with patch('statements.views.statements.process_statement_task.delay') as delay:
            response = self.client.post(f'/api/statements/{statement_id}/retry/')
        self.delay = delay
        return response

    def fail_processing(self, statement_id, error=None):
        error = error or StatementProcessingError('x', 'invalid_ai_answer')
        with patch('statements.tasks.process_pdf_statement', side_effect=error) as call:
            process_statement_task.apply(args=[statement_id], throw=False)
        return call.call_count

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
    @override_settings(AI_MONTHLY_LIMIT_PER_USER=1)
    def test_deleting_statements_does_not_reset_the_monthly_limit(self):
        self.assertEqual(self.upload().status_code, 202)
        self.client.delete('/api/statements/delete-all/')
        self.assertEqual(self.upload().status_code, 429)

    @override_settings(AI_MONTHLY_LIMIT_PER_USER=1)
    def test_upload_that_could_not_be_queued_is_not_counted(self):
        with patch('statements.views.statements.process_statement_task.delay', side_effect=OSError):
            response = self.client.post('/api/statements/upload/', {'file': self.pdf()})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.client.get('/api/usage/').data['used'], 0)
        self.assertEqual(self.retry(response.data['statement_id']).status_code, 202)

    @override_settings(AI_MONTHLY_LIMIT_PER_USER=1)
    def test_failed_statements_are_given_back_once(self):
        statement_id = self.upload().data['statement_id']
        self.assertEqual(self.client.get('/api/usage/').data['remaining'], 0)

        for _ in range(2):  # A job may be delivered twice.
            self.fail_processing(statement_id)
        self.assertEqual(self.client.get('/api/usage/').data['used'], 0)

        # The retry counts again, and blocks further uploads.
        self.assertEqual(self.retry(statement_id).status_code, 202)
        self.assertEqual(self.client.get('/api/usage/').data['used'], 1)
        self.assertEqual(self.upload(PDF + b'2').status_code, 429)

    @override_settings(AI_MONTHLY_LIMIT_PER_USER=1)
    def test_retry_respects_the_monthly_limit(self):
        failed = self.upload().data['statement_id']
        self.fail_processing(failed)
        self.assertEqual(self.upload(PDF + b'2').status_code, 202)

        response = self.retry(failed)

        self.assertEqual(response.status_code, 429)
        self.assertEqual(BankStatement.objects.get(pk=failed).processing_status, 'failed')

    def test_usage_without_and_with_a_limit(self):
        self.upload()
        data = self.client.get('/api/usage/').data
        self.assertEqual((data['limit'], data['used'], data['remaining']), (None, 1, None))
        self.assertGreater(data['resets_at'], timezone.now())
        with override_settings(AI_MONTHLY_LIMIT_PER_USER=3):
            data = self.client.get('/api/usage/').data
        self.assertEqual((data['limit'], data['used'], data['remaining']), (3, 1, 2))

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
            process_pdf_statement(statement)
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

    def test_misread_dates_at_the_end_of_the_calendar(self):
        for day in ('0001-01-01', '9999-12-31'):
            with self.subTest(day):
                rows = [{**ROW, 'date': day, 'amount': amount} for amount in (-5, 5)]
                self.assertEqual(self.process({'ai_evaluation': '', 'transactions': rows}).transactions.count(), 2)

    def test_harmless_defects_are_repaired(self):
        for name, change, field, expected in (
            ('null payee', {'payee_payer': None}, 'payee_payer', ''),
            ('null description', {'description': None}, 'description', ''),
            ('long payee', {'payee_payer': 'x' * 300}, 'payee_payer', 'x' * 255),
            ('nul byte', {'description': 'a\0b'}, 'description', 'ab'),
            ('half an emoji', {'payee_payer': 'a\ud83d'}, 'payee_payer', 'a'),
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


DETAILS = {
    'period_start': '2026-01-01', 'period_end': '2026-01-31', 'opening_balance': 100.1,
    'closing_balance': 75.1, 'currency': 'EUR', 'bank_name': 'Test Bank',
}


class StatementDetailTests(GeminiTestCase):
    def details(self, rows=(ROW, ROW), **changes):
        statement = self.process(
            {'ai_evaluation': '', 'transactions': list(rows), **DETAILS, **changes}
        )
        self.assertTrue(statement.is_processed)
        return self.client.get(f'/api/statements/{statement.pk}/').data

    def test_printed_details_are_stored(self):
        data = self.details()
        self.assertEqual({name: data[name] for name in DETAILS}, {
            **DETAILS, 'opening_balance': '100.10', 'closing_balance': '75.10',
        })
        self.assertIs(data['balance_matches'], True)
        self.assertIn('balance_matches', self.client.get('/api/statements/').data['results'][0])

    def test_missing_transaction_is_noticed(self):
        self.assertIs(self.details(rows=[ROW])['balance_matches'], False)
        self.assertIs(self.details(rows=[ROW, {**ROW, 'date': 'x'}])['balance_matches'], False)

    def test_unusable_values_become_null_without_failing(self):
        for name, value in (
            ('period_start', '01.01.2026'), ('period_end', 5), ('opening_balance', 'much'),
            ('closing_balance', None), ('closing_balance', True), ('opening_balance', 1e15),
            ('currency', '€'), ('currency', 'Euro'), ('bank_name', ''), ('bank_name', ['x']),
        ):
            with self.subTest(name=name, value=value):
                data = self.details(**{name: value})
                self.assertIsNone(data[name])
                if 'balance' in name:
                    self.assertIsNone(data['balance_matches'])
        data = self.details(period_start='2026-02-01')
        self.assertEqual((data['period_start'], data['period_end']), (None, None))
        self.assertEqual(self.details(currency='eur')['currency'], 'EUR')

    def test_answers_without_details_stay_valid(self):
        statement = self.process({'ai_evaluation': '', 'transactions': [ROW]})
        data = self.client.get(f'/api/statements/{statement.pk}/').data
        self.assertTrue(all(data[name] is None for name in [*DETAILS, 'balance_matches']))


class TaskTests(GeminiTestCase):
    def run_task(self, error):
        statement = self.statement()
        with patch('statements.tasks.process_pdf_statement', side_effect=error) as call:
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

        with patch('statements.tasks.process_pdf_statement', side_effect=delete) as call:
            process_statement_task.apply(args=[statement.pk], throw=True)
        self.assertEqual(call.call_count, 1)

    def test_usage_is_recorded_for_a_statement_deleted_during_processing(self):
        statement = self.statement()

        def answer(**kwargs):
            BankStatement.objects.filter(pk=statement.pk).delete()
            return SimpleNamespace(text='{}', usage_metadata=None)

        with patch('statements.services._get_gemini_client') as get_client:
            get_client.return_value.models.generate_content.side_effect = answer
            process_statement_task.apply(args=[statement.pk], throw=True)
        record = GeminiUsageRecord.objects.get()
        connection.check_constraints()  # Otherwise only checked at the end of the transaction.
        self.assertEqual((record.user, record.statement), (self.user, None))

    def test_a_late_failure_does_not_undo_a_completed_statement(self):
        """A lost job is delivered again, so two workers can have the same statement."""
        statement = self.statement()

        def other_worker_is_faster(instance):
            BankStatement.objects.filter(pk=instance.pk).update(processing_status='completed', is_processed=True)
            raise StatementProcessingError('x')

        with patch('statements.tasks.process_pdf_statement', side_effect=other_worker_is_faster):
            process_statement_task.apply(args=[statement.pk], throw=True)
        statement.refresh_from_db()
        self.assertEqual((statement.processing_status, statement.is_processed), ('completed', True))
        self.assertFalse(AuditEvent.objects.filter(event_type='statement.processing.failed').exists())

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
        self.assertEqual(stuck.error_code, 'timeout')
        self.assertTrue(AuditEvent.objects.filter(event_type='statement.processing.timed_out').exists())

    def test_retry_of_an_old_statement_is_not_stuck(self):
        statement = self.statement(processing_status='failed')
        BankStatement.objects.update(uploaded_at=timezone.now() - timedelta(days=30))
        self.assertEqual(self.retry(statement.pk).status_code, 202)
        fail_stuck_statements_task()
        statement.refresh_from_db()
        self.assertEqual(statement.processing_status, 'pending')
        BankStatement.objects.update(queued_at=timezone.now() - timedelta(days=2))
        fail_stuck_statements_task()
        statement.refresh_from_db()
        self.assertEqual(statement.processing_status, 'failed')

    def test_hanging_requests_are_bounded(self):
        from django.conf import settings

        from ..services import _get_gemini_client

        with patch('statements.services.google_genai.Client') as client:
            _get_gemini_client()
        timeout = client.call_args.kwargs['http_options'].timeout / 1000
        self.assertLess(timeout, process_statement_task.soft_time_limit)
        self.assertLess(process_statement_task.soft_time_limit, process_statement_task.time_limit)
        self.assertLess(settings.STUCK_STATEMENT_MINUTES * 60, 24 * 3600)


class ErrorCodeTests(GeminiTestCase):
    def test_every_failure_has_a_code(self):
        def api_error(kind, code):
            return kind(code, {'error': {'message': 'm', 'status': 's'}})

        for error, code in (
            (httpx2.ReadTimeout('slow'), 'timeout'),
            (TimeoutError(), 'timeout'),
            (SoftTimeLimitExceeded(), 'timeout'),
            (api_error(genai_errors.ServerError, 504), 'timeout'),
            (httpx2.ConnectError('x'), 'ai_unavailable'),
            (api_error(genai_errors.ServerError, 503), 'ai_unavailable'),
            (api_error(genai_errors.ClientError, 429), 'ai_unavailable'),
            (api_error(genai_errors.ClientError, 400), 'ai_unavailable'),
            (KeyError('x'), 'internal_error'),
        ):
            with self.subTest(repr(error)):
                self.assertEqual(self.failure_code(side_effect=error), code)
        for text, code in (
            ('{"is_bank_statement": false, "ai_evaluation": "", "transactions": []}', 'not_a_statement'),
            ('{"is_bank_statement": false}', 'not_a_statement'),
            ('nonsense', 'invalid_ai_answer'),
        ):
            with self.subTest(text):
                answer = SimpleNamespace(text=text, usage_metadata=None)
                self.assertEqual(self.failure_code(return_value=answer), code)

    def failure_code(self, content=PDF, **behaviour):
        BankStatement.objects.all().delete()
        statement_id = self.upload(content).data['statement_id']
        cache.clear()
        with patch('statements.services._get_gemini_client') as get_client:
            get_client.return_value.models.generate_content.configure_mock(**behaviour)
            process_statement_task.apply(args=[statement_id], throw=False)
        data = self.client.get(f'/api/statements/{statement_id}/status/').data
        self.assertEqual(data['processing_status'], 'failed')
        self.assertTrue(data['error'])
        self.assertEqual(self.client.get('/api/statements/').data['results'][0]['error_code'], data['error_code'])
        return data['error_code']

    def test_refused_encrypted_file_is_password_protected(self):
        error = genai_errors.ClientError(400, {'error': {'message': 'The document has no pages.'}})
        code = self.failure_code(PDF + b' trailer << /Encrypt 5 0 R >>', side_effect=error)
        self.assertEqual(code, 'password_protected')

    def test_encryption_without_a_password_is_no_problem(self):
        statement_id = self.upload(PDF + b' trailer << /Encrypt 5 0 R >>').data['statement_id']
        statement = self.process({'ai_evaluation': '', 'transactions': [ROW]}, BankStatement.objects.get(pk=statement_id))
        self.assertEqual(statement.transactions.count(), 1)


class DuplicateTests(StatementTestCase):
    def test_same_file_is_neither_stored_nor_processed_nor_counted_again(self):
        first = self.upload()
        second = self.upload()

        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.data['code'], 'duplicate_statement')
        self.assertEqual(second.data['statement_id'], first.data['statement_id'])
        self.delay.assert_not_called()
        self.assertEqual(self.client.get('/api/usage/').data['used'], 1)
        self.assertEqual(len(self.files()), 1)

    @override_settings(AI_MONTHLY_LIMIT_PER_USER=1)
    def test_duplicate_is_reported_even_when_the_limit_is_reached(self):
        self.upload()
        self.assertEqual(self.upload().status_code, 409)

    def test_deleted_file_can_be_uploaded_again(self):
        self.client.delete(f"/api/statements/{self.upload().data['statement_id']}/")
        self.assertEqual(self.upload().status_code, 202)

    def test_other_users_do_not_notice(self):
        self.upload()
        other = User.objects.create_user('bob', 'bob@example.com', PASSWORD)
        self.client.force_authenticate(other)
        self.assertEqual(self.upload().status_code, 202)

    def test_checksums_are_added_to_existing_files(self):
        failed = self.statement(processing_status='failed')
        kept = self.statement(processing_status='completed')
        copy = self.statement(processing_status='completed')
        gone = BankStatement.objects.create(user=self.user, file='statements/gone.pdf')

        for _ in range(2):
            call_command('hash_statement_files', stdout=StringIO())

        for statement in (failed, copy, gone):
            statement.refresh_from_db()
            self.assertIsNone(statement.file_sha256)
        self.assertEqual(self.upload().data['statement_id'], kept.pk)


class ParallelUploadTests(TransactionTestCase):
    def test_same_file_at_the_same_time(self):
        media = TemporaryDirectory()
        self.addCleanup(media.cleanup)
        user = User.objects.create_user('alice', 'alice@example.com', PASSWORD)
        barrier = Barrier(4)

        def upload(_):
            client = APIClient()
            client.force_authenticate(user)
            barrier.wait()
            try:
                file = SimpleUploadedFile('a.pdf', PDF, content_type='application/pdf')
                return client.post('/api/statements/upload/', {'file': file}).status_code
            finally:
                connection.close()

        cache.clear()
        with (
            override_settings(MEDIA_ROOT=media.name),
            patch('statements.views.statements.process_statement_task.delay') as delay,
            ThreadPoolExecutor(4) as pool,
        ):
            codes = sorted(pool.map(upload, range(4)))

        self.assertEqual(codes, [202, 409, 409, 409])
        self.assertEqual(delay.call_count, 1)
        self.assertEqual(BankStatement.objects.count(), 1)
        self.assertEqual(MonthlyUploadCount.objects.get().count, 1)


class RetryTests(StatementTestCase):
    def test_failed_statement_can_be_processed_again_three_times(self):
        statement_id = self.upload().data['statement_id']
        for _ in range(3):
            self.fail_processing(statement_id)
            response = self.retry(statement_id)
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.data['processing_status'], 'pending')
            self.delay.assert_called_once_with(statement_id)
        self.fail_processing(statement_id)

        response = self.retry(statement_id)
        self.assertEqual((response.status_code, response.data['code']), (409, 'retry_limit_reached'))

    def test_only_failed_statements(self):
        for status in ('pending', 'processing', 'completed'):
            statement = self.statement(processing_status=status)
            response = self.retry(statement.pk)
            self.assertEqual((response.status_code, response.data['code']), (409, 'statement_not_failed'))

    def test_retry_that_could_not_be_queued_is_not_used_up(self):
        statement = self.statement(processing_status='failed')
        with patch('statements.views.statements.process_statement_task.delay', side_effect=OSError):
            self.assertEqual(self.client.post(f'/api/statements/{statement.pk}/retry/').status_code, 503)
        statement.refresh_from_db()
        self.assertEqual((statement.retry_count, statement.processing_status), (0, 'failed'))

    def test_statements_of_other_users_are_not_found(self):
        other = User.objects.create_user('bob', 'bob@example.com', PASSWORD)
        statement = BankStatement.objects.create(user=other, file=self.pdf(), processing_status='failed')
        self.assertEqual(self.retry(statement.pk).status_code, 404)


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
