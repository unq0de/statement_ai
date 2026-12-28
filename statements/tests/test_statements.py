from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings

from ..models import (
    APIUsageRecord,
    AuditEvent,
    BankStatement,
    GeminiUsageRecord,
    Transaction,
)
from ..services import process_pdf_statement_with_gemini
from ..tasks import process_statement_task
from .base import ApiTestCase

User = get_user_model()


class StatementApiTests(ApiTestCase):
    def test_uploads_are_rate_limited_per_user(self):
        self.authenticate()

        for _ in range(20):
            response = self.client.post(
                '/api/statements/upload/', {}, format='multipart'
            )
            self.assertEqual(response.status_code, 400)

        response = self.client.post(
            '/api/statements/upload/', {}, format='multipart'
        )
        self.assertEqual(response.status_code, 429)
        self.assertIn('Retry-After', response)

    def test_api_usage_records_authenticated_route_without_query_string(self):
        self.authenticate()

        response = self.client.get('/api/statements/?q=private-value')

        self.assertEqual(response.status_code, 200)
        usage = APIUsageRecord.objects.get(
            user=self.user,
            endpoint='api/statements/',
            method='GET',
            status_code=200,
        )
        self.assertGreaterEqual(usage.duration_ms, 0)
        self.assertNotIn('private-value', usage.endpoint)

    @override_settings(API_USAGE_TRACKING_ENABLED=False)
    def test_api_usage_tracking_can_be_disabled(self):
        response = self.client.get('/api/statements/')

        self.assertEqual(response.status_code, 401)
        self.assertFalse(APIUsageRecord.objects.exists())

    def test_upload_rejects_non_pdf_content_even_if_content_type_matches(self):
        self.authenticate()
        fake_pdf = SimpleUploadedFile(
            'fake.pdf',
            b'NOT A REAL PDF CONTENT',
            content_type='application/pdf',
        )

        response = self.client.post(
            '/api/statements/upload/',
            {'file': fake_pdf},
            format='multipart',
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(BankStatement.objects.filter(user=self.user).exists())

    def test_upload_rejects_large_pdf(self):
        self.authenticate()
        payload = b'%PDF-1.4\n' + (b'A' * (10 * 1024 * 1024 + 10))
        fake_pdf = SimpleUploadedFile('large.pdf', payload, content_type='application/pdf')

        response = self.client.post(
            '/api/statements/upload/',
            {'file': fake_pdf},
            format='multipart',
        )

        self.assertEqual(response.status_code, 400)

    @patch('statements.views.statements.process_statement_task.delay')
    def test_upload_queues_statement_and_returns_status_url(self, enqueue_task):
        self.authenticate()

        with TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                fake_pdf = SimpleUploadedFile(
                    'statement.pdf',
                    b'%PDF-1.4\n',
                    content_type='application/pdf',
                )
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.client.post(
                        '/api/statements/upload/',
                        {'file': fake_pdf},
                        format='multipart',
                    )

                self.assertEqual(response.status_code, 202, response.content)
                statement_id = response.data['statement_id']
                enqueue_task.assert_called_once_with(statement_id)
                self.assertEqual(response.data['processing_status'], 'pending')
                self.assertTrue(
                    AuditEvent.objects.filter(
                        event_type='statement.upload.accepted',
                        actor=self.user,
                        target_id=str(statement_id),
                    ).exists()
                )
                self.assertEqual(
                    response.data['status_url'],
                    f'/api/statements/{statement_id}/status/',
                )

                status_response = self.client.get(response.data['status_url'])
                self.assertEqual(status_response.status_code, 200)
                self.assertEqual(
                    status_response.data['processing_status'], 'pending'
                )

    @override_settings(GEMINI_MONTHLY_LIMIT_PER_USER=1)
    @patch('statements.views.statements.process_statement_task.delay')
    def test_monthly_gemini_limit_rejects_excess_statement_uploads(self, enqueue_task):
        self.authenticate()

        with TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                with self.captureOnCommitCallbacks(execute=True):
                    first = self.client.post(
                        '/api/statements/upload/',
                        {
                            'file': SimpleUploadedFile(
                                'first.pdf',
                                b'%PDF-1.4\n',
                                content_type='application/pdf',
                            )
                        },
                        format='multipart',
                    )

                second = self.client.post(
                    '/api/statements/upload/',
                    {
                        'file': SimpleUploadedFile(
                            'second.pdf',
                            b'%PDF-1.4\nsecond',
                            content_type='application/pdf',
                        )
                    },
                    format='multipart',
                )

        self.assertEqual(first.status_code, 202, first.content)
        self.assertEqual(second.status_code, 429, second.content)
        self.assertIn('Retry-After', second)
        self.assertEqual(second.data['used'], 1)
        enqueue_task.assert_called_once_with(first.data['statement_id'])

    @patch('statements.services.types.Part.from_bytes', return_value='pdf part')
    @patch('statements.services._get_gemini_client')
    def test_gemini_usage_records_tokens_and_duration(self, get_client, from_bytes):
        response = SimpleNamespace(
            text='{"ai_evaluation":"Summary","transactions":[]}',
            usage_metadata=SimpleNamespace(
                prompt_token_count=12,
                candidates_token_count=7,
                total_token_count=19,
            ),
        )
        get_client.return_value.models.generate_content.return_value = response

        with TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                statement = BankStatement.objects.create(
                    user=self.user,
                    file=SimpleUploadedFile(
                        'usage.pdf', b'%PDF-1.4\n', content_type='application/pdf'
                    ),
                )
                process_pdf_statement_with_gemini(statement)

        usage = GeminiUsageRecord.objects.get(statement=statement)
        self.assertEqual(usage.user, self.user)
        self.assertEqual(usage.model_name, 'gemini-3.5-flash-lite')
        self.assertEqual(usage.status, 'succeeded')
        self.assertEqual(usage.prompt_tokens, 12)
        self.assertEqual(usage.completion_tokens, 7)
        self.assertEqual(usage.total_tokens, 19)
        self.assertGreaterEqual(usage.duration_ms, 0)
        from_bytes.assert_called_once()

    @override_settings(GEMINI_MODEL='gemini-test-model')
    @patch('statements.services.types.Part.from_bytes', return_value='pdf part')
    @patch('statements.services._get_gemini_client')
    def test_gemini_model_is_configurable(self, get_client, from_bytes):
        response = SimpleNamespace(
            text='{"ai_evaluation":"Summary","transactions":[]}',
            usage_metadata=SimpleNamespace(
                prompt_token_count=1,
                candidates_token_count=1,
                total_token_count=2,
            ),
        )
        get_client.return_value.models.generate_content.return_value = response

        with TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                statement = BankStatement.objects.create(
                    user=self.user,
                    file=SimpleUploadedFile(
                        'model.pdf', b'%PDF-1.4\n', content_type='application/pdf'
                    ),
                )
                process_pdf_statement_with_gemini(statement)

        call_kwargs = get_client.return_value.models.generate_content.call_args
        self.assertEqual(call_kwargs.kwargs['model'], 'gemini-test-model')
        usage = GeminiUsageRecord.objects.get(statement=statement)
        self.assertEqual(usage.model_name, 'gemini-test-model')

    @patch('statements.services.types.Part.from_bytes', return_value='pdf part')
    @patch('statements.services._get_gemini_client')
    def test_failed_gemini_call_is_recorded(self, get_client, from_bytes):
        get_client.return_value.models.generate_content.side_effect = TimeoutError

        with TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                statement = BankStatement.objects.create(
                    user=self.user,
                    file=SimpleUploadedFile(
                        'failed-usage.pdf',
                        b'%PDF-1.4\n',
                        content_type='application/pdf',
                    ),
                )
                with self.assertRaises(TimeoutError):
                    process_pdf_statement_with_gemini(statement)

        usage = GeminiUsageRecord.objects.get(statement=statement)
        self.assertEqual(usage.status, 'failed')
        self.assertEqual(usage.error_type, 'TimeoutError')
        self.assertIsNone(usage.total_tokens)

    @patch('statements.services.types.Part.from_bytes', return_value='pdf part')
    @patch('statements.services._get_gemini_client')
    def test_gemini_response_with_valid_transactions(self, get_client, from_bytes):
        response = SimpleNamespace(
            text='{"ai_evaluation":"Summary","transactions":[{"date":"2024-01-15","amount":50.00,"payee_payer":"Store","description":"Purchase","transaction_type":"CARD_PAYMENT","category":"Shopping & Retail"}]}',
            usage_metadata=SimpleNamespace(
                prompt_token_count=1,
                candidates_token_count=1,
                total_token_count=2,
            ),
        )
        get_client.return_value.models.generate_content.return_value = response

        with TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                statement = BankStatement.objects.create(
                    user=self.user,
                    file=SimpleUploadedFile(
                        'valid.pdf', b'%PDF-1.4\n', content_type='application/pdf'
                    ),
                )
                process_pdf_statement_with_gemini(statement)

        statement.refresh_from_db()
        self.assertTrue(statement.is_processed)
        transactions = Transaction.objects.filter(statement=statement)
        self.assertEqual(transactions.count(), 1)
        tx = transactions.first()
        self.assertEqual(tx.date.isoformat(), '2024-01-15')
        self.assertEqual(float(tx.amount), 50.00)
        self.assertEqual(tx.payee_payer, 'Store')

    @patch('statements.services.types.Part.from_bytes', return_value='pdf part')
    @patch('statements.services._get_gemini_client')
    def test_gemini_response_skips_transactions_with_missing_date(self, get_client, from_bytes):
        response = SimpleNamespace(
            text='{"ai_evaluation":"Summary","transactions":[{"amount":50.00,"payee_payer":"Store","description":"Purchase","transaction_type":"CARD_PAYMENT","category":"Shopping & Retail"},{"date":"2024-01-15","amount":30.00,"payee_payer":"Other","description":"Valid","transaction_type":"CARD_PAYMENT","category":"Groceries & Food"}]}',
            usage_metadata=SimpleNamespace(
                prompt_token_count=1,
                candidates_token_count=1,
                total_token_count=2,
            ),
        )
        get_client.return_value.models.generate_content.return_value = response

        with TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                statement = BankStatement.objects.create(
                    user=self.user,
                    file=SimpleUploadedFile(
                        'missing_date.pdf', b'%PDF-1.4\n', content_type='application/pdf'
                    ),
                )
                process_pdf_statement_with_gemini(statement)

        # Only the transaction with date should be created
        transactions = Transaction.objects.filter(statement=statement)
        self.assertEqual(transactions.count(), 1)
        self.assertEqual(float(transactions.first().amount), 30.00)

    @patch('statements.services.types.Part.from_bytes', return_value='pdf part')
    @patch('statements.services._get_gemini_client')
    def test_gemini_response_skips_transactions_with_missing_amount(self, get_client, from_bytes):
        response = SimpleNamespace(
            text='{"ai_evaluation":"Summary","transactions":[{"date":"2024-01-15","payee_payer":"Store","description":"Purchase","transaction_type":"CARD_PAYMENT","category":"Shopping & Retail"},{"date":"2024-01-16","amount":30.00,"payee_payer":"Other","description":"Valid","transaction_type":"CARD_PAYMENT","category":"Groceries & Food"}]}',
            usage_metadata=SimpleNamespace(
                prompt_token_count=1,
                candidates_token_count=1,
                total_token_count=2,
            ),
        )
        get_client.return_value.models.generate_content.return_value = response

        with TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                statement = BankStatement.objects.create(
                    user=self.user,
                    file=SimpleUploadedFile(
                        'missing_amount.pdf', b'%PDF-1.4\n', content_type='application/pdf'
                    ),
                )
                process_pdf_statement_with_gemini(statement)

        # Only the transaction with amount should be created
        transactions = Transaction.objects.filter(statement=statement)
        self.assertEqual(transactions.count(), 1)
        self.assertEqual(float(transactions.first().amount), 30.00)

    @patch('statements.services.types.Part.from_bytes', return_value='pdf part')
    @patch('statements.services._get_gemini_client')
    def test_gemini_response_skips_transactions_with_invalid_amount(self, get_client, from_bytes):
        response = SimpleNamespace(
            text='{"ai_evaluation":"Summary","transactions":[{"date":"2024-01-15","amount":"not_a_number","payee_payer":"Store","description":"Purchase","transaction_type":"CARD_PAYMENT","category":"Shopping & Retail"},{"date":"2024-01-16","amount":30.00,"payee_payer":"Other","description":"Valid","transaction_type":"CARD_PAYMENT","category":"Groceries & Food"}]}',
            usage_metadata=SimpleNamespace(
                prompt_token_count=1,
                candidates_token_count=1,
                total_token_count=2,
            ),
        )
        get_client.return_value.models.generate_content.return_value = response

        with TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                statement = BankStatement.objects.create(
                    user=self.user,
                    file=SimpleUploadedFile(
                        'invalid_amount.pdf', b'%PDF-1.4\n', content_type='application/pdf'
                    ),
                )
                process_pdf_statement_with_gemini(statement)

        # Only the transaction with valid amount should be created
        transactions = Transaction.objects.filter(statement=statement)
        self.assertEqual(transactions.count(), 1)
        self.assertEqual(float(transactions.first().amount), 30.00)

    @patch('statements.services.types.Part.from_bytes', return_value='pdf part')
    @patch('statements.services._get_gemini_client')
    def test_gemini_response_skips_transactions_with_invalid_type(self, get_client, from_bytes):
        response = SimpleNamespace(
            text='{"ai_evaluation":"Summary","transactions":[{"date":"2024-01-15","amount":50.00,"payee_payer":"Store","description":"Purchase","transaction_type":"INVALID_TYPE","category":"Shopping & Retail"},{"date":"2024-01-16","amount":30.00,"payee_payer":"Other","description":"Valid","transaction_type":"CARD_PAYMENT","category":"Groceries & Food"}]}',
            usage_metadata=SimpleNamespace(
                prompt_token_count=1,
                candidates_token_count=1,
                total_token_count=2,
            ),
        )
        get_client.return_value.models.generate_content.return_value = response

        with TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                statement = BankStatement.objects.create(
                    user=self.user,
                    file=SimpleUploadedFile(
                        'invalid_type.pdf', b'%PDF-1.4\n', content_type='application/pdf'
                    ),
                )
                process_pdf_statement_with_gemini(statement)

        # Only the transaction with valid type should be created
        transactions = Transaction.objects.filter(statement=statement)
        self.assertEqual(transactions.count(), 1)
        self.assertEqual(transactions.first().transaction_type, 'CARD_PAYMENT')


        self.authenticate()
        other_statement = BankStatement.objects.create(
            user=self.other_user,
            file='statements/other/private.pdf',
        )

        response = self.client.get(
            f'/api/statements/{other_statement.pk}/status/'
        )

        self.assertEqual(response.status_code, 404)

    @patch('statements.tasks.process_pdf_statement_with_gemini')
    def test_statement_task_marks_statement_completed(self, process_statement):
        statement = BankStatement.objects.create(
            user=self.user,
            file='statements/user/queued.pdf',
        )

        process_statement_task.apply(args=[statement.pk], throw=True)

        statement.refresh_from_db()
        self.assertEqual(statement.processing_status, 'completed')
        self.assertTrue(statement.is_processed)
        self.assertEqual(statement.processing_error, '')
        process_statement.assert_called_once()
        self.assertTrue(
            AuditEvent.objects.filter(
                event_type='statement.processing.completed',
                actor=self.user,
                target_id=str(statement.pk),
            ).exists()
        )

    def test_audit_log_keeps_account_deletion_event(self):
        self.authenticate()
        deleted_user_id = self.user.pk

        response = self.client.delete(
            '/api/auth/account/',
            {'password': 'StrongPass123!'},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        event = AuditEvent.objects.get(
            event_type='account.deleted',
            target_type='user',
            target_id=str(deleted_user_id),
        )
        self.assertIsNone(event.actor_id)

    def test_user_cannot_access_other_users_statements(self):
        self.authenticate('alice', 'StrongPass123!')
        other_statement = BankStatement.objects.create(
            user=self.other_user,
            file='statements/other/test.pdf',
        )
        response = self.client.delete(f'/api/statements/{other_statement.id}/')
        self.assertEqual(response.status_code, 404)

    def test_bulk_delete_only_removes_current_users_statements(self):
        self.authenticate()
        self.user_statement = BankStatement.objects.create(
            user=self.user,
            file='statements/user/test.pdf',
        )
        BankStatement.objects.create(
            user=self.other_user,
            file='statements/other/test.pdf',
        )

        response = self.client.delete('/api/statements/delete-all/')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(BankStatement.objects.filter(user=self.user).exists())
        self.assertTrue(BankStatement.objects.filter(user=self.other_user).exists())

    def test_transactions_are_scoped_to_owner(self):
        self.authenticate()
        statement = BankStatement.objects.create(
            user=self.user,
            file='statements/user/test.pdf',
        )
        Transaction.objects.create(
            statement=statement,
            date='2024-01-01',
            description='Lunch',
            amount='12.50',
            payee_payer='Cafe',
            transaction_type='CARD_PAYMENT',
            category='Dining Out & Cafes',
        )

        response = self.client.get('/api/transactions/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['results'][0]['description'], 'Lunch')
        self.assertEqual(response.data['count'], 1)

    def test_statement_and_transaction_detail_endpoints_work(self):
        self.authenticate()
        statement = BankStatement.objects.create(
            user=self.user,
            file='statements/user/detail.pdf',
            processing_status='completed',
            is_processed=True,
            ai_evaluation='Healthy budget.',
        )
        transaction = Transaction.objects.create(
            statement=statement,
            date='2024-01-02',
            description='Salary deposit',
            amount='2500.00',
            payee_payer='Employer',
            transaction_type='INCOME',
            category='Salary & Main Income',
        )

        statement_response = self.client.get(f'/api/statements/{statement.id}/')
        self.assertEqual(statement_response.status_code, 200)
        self.assertEqual(statement_response.data['id'], statement.id)
        self.assertEqual(statement_response.data['transactions'][0]['id'], transaction.id)

        transaction_response = self.client.get(f'/api/transactions/{transaction.id}/')
        self.assertEqual(transaction_response.status_code, 200)
        self.assertEqual(transaction_response.data['id'], transaction.id)
        self.assertEqual(transaction_response.data['description'], 'Salary deposit')

    def test_transactions_support_filters_and_sorting(self):
        self.authenticate()
        statement = BankStatement.objects.create(
            user=self.user,
            file='statements/user/filter.pdf',
        )
        Transaction.objects.create(
            statement=statement,
            date='2024-01-01',
            description='Groceries',
            amount='25.00',
            payee_payer='Supermarket',
            transaction_type='CARD_PAYMENT',
            category='Groceries & Food',
        )
        Transaction.objects.create(
            statement=statement,
            date='2024-01-05',
            description='Rental income',
            amount='1500.00',
            payee_payer='Tenant',
            transaction_type='INCOME',
            category='Salary & Main Income',
        )

        response = self.client.get(
            '/api/transactions/?category=Groceries%20%26%20Food&ordering=-date'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['description'], 'Groceries')

    @patch('statements.services.types.Part.from_bytes', return_value='pdf part')
    @patch('statements.services._get_gemini_client')
    def test_gemini_response_replaces_invalid_category_with_default(self, get_client, from_bytes):
        response = SimpleNamespace(
            text='{"ai_evaluation":"Summary","transactions":[{"date":"2024-01-15","amount":50.00,"payee_payer":"Store","description":"Purchase","transaction_type":"CARD_PAYMENT","category":"Invalid Category"}]}',
            usage_metadata=SimpleNamespace(
                prompt_token_count=1,
                candidates_token_count=1,
                total_token_count=2,
            ),
        )
        get_client.return_value.models.generate_content.return_value = response

        with TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                statement = BankStatement.objects.create(
                    user=self.user,
                    file=SimpleUploadedFile(
                        'invalid_category.pdf', b'%PDF-1.4\n', content_type='application/pdf'
                    ),
                )
                process_pdf_statement_with_gemini(statement)

        # Transaction should be created with default category
        transactions = Transaction.objects.filter(statement=statement)
        self.assertEqual(transactions.count(), 1)
        self.assertEqual(transactions.first().category, 'Miscellaneous & Other')
