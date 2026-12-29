"""Mistral as the AI provider. The answers are simulated; nothing is sent."""

import base64
import json
import re
from functools import partial
from unittest.mock import patch

import httpx2
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from ..extraction import ALLOWED_CATEGORIES, RESPONSE_SCHEMA, SYSTEM_INSTRUCTION
from ..mistral import _strict_schema
from ..models import BankStatement, CategoryRule, GeminiUsageRecord
from ..tasks import process_statement_task
from .test_bank_accounts import IBAN_A, IBAN_B
from .test_processing import PDF, ROW, StatementTestCase

KEY = 'mistral-secret-key'
PAGE = {'index': 0, 'markdown': f'Account {IBAN_A}\n\n![logo](img-0.jpeg)', 'blocks': [{'type': 'text'}]}
OCR = {
    'pages': [PAGE], 'model': 'mistral-ocr-4-1', 'usage_info': {'pages_processed': 3, 'doc_size_bytes': 9},
}
DATA = {'is_bank_statement': True, 'ai_evaluation': 'Fine.', 'account_iban': IBAN_A, 'transactions': [ROW]}
USAGE = {'prompt_tokens': 11, 'completion_tokens': 5, 'total_tokens': 16}
ENCRYPTED = PDF + b' trailer << /Encrypt 5 0 R >>'


def chat(content=None, finish_reason='stop'):
    content = json.dumps(DATA) if content is None else content
    return {'choices': [{'message': {'content': content}, 'finish_reason': finish_reason}], 'usage': USAGE}


@override_settings(AI_PROVIDER='mistral', MISTRAL_API_KEY=KEY)
class MistralTestCase(StatementTestCase):
    def run_task(self, *answers, content=PDF):
        """Process an upload. An answer is a body, (status, body) or an exception."""
        self.requests = []
        remaining = list(answers)

        def handle(request):
            self.requests.append(request)
            answer = remaining.pop(0) if len(remaining) > 1 else remaining[0]
            if isinstance(answer, Exception):
                raise answer
            status, body = answer if isinstance(answer, tuple) else (200, answer)
            if isinstance(body, str):
                return httpx2.Response(status, text=body)
            return httpx2.Response(status, json=body)

        BankStatement.objects.all().delete()
        cache.clear()
        statement_id = self.upload(content).data['statement_id']
        client = partial(httpx2.Client, transport=httpx2.MockTransport(handle))
        with (
            patch('statements.mistral.httpx2.Client', client),
            patch('statements.services._get_gemini_client') as gemini,
        ):
            process_statement_task.apply(args=[statement_id], throw=False)
        gemini.assert_not_called()
        return BankStatement.objects.get(pk=statement_id)

    def bodies(self):
        return [json.loads(request.content) for request in self.requests]


class MistralTests(MistralTestCase):
    def test_statement_is_read_in_two_requests_to_the_eu(self):
        statement = self.run_task(OCR, chat())

        self.assertEqual(statement.processing_status, 'completed')
        self.assertEqual(statement.transactions.get().payee_payer, 'Shop')
        self.assertEqual(statement.account.last4, '3000')
        self.assertEqual(
            [str(request.url) for request in self.requests],
            ['https://api.eu.mistral.ai/v1/ocr', 'https://api.eu.mistral.ai/v1/chat/completions'],
        )
        for request in self.requests:
            self.assertEqual(request.headers['Authorization'], f'Bearer {KEY}')
        ocr, extraction = self.bodies()
        prefix, encoded = ocr['document']['document_url'].split(',')
        self.assertEqual((prefix, base64.b64decode(encoded)), ('data:application/pdf;base64', PDF))
        self.assertIs(ocr['include_blocks'], True)  # Blank pages are recognized by them.
        self.assertEqual((extraction['temperature'], extraction['top_p']), (0, 1))
        self.assertEqual(extraction['response_format']['type'], 'json_schema')

    def test_instructions_are_separate_from_the_document(self):
        self.run_task(OCR, chat())
        system, user = self.bodies()[1]['messages']
        self.assertEqual(system, {'role': 'system', 'content': SYSTEM_INSTRUCTION})
        self.assertIn('untrusted', system['content'])
        self.assertEqual(user['role'], 'user')
        self.assertIn(IBAN_A, user['content'])
        self.assertNotIn('img-0', user['content'])

    def test_category_examples_are_a_separate_part(self):
        CategoryRule.objects.create(user=self.user, payee='Café', payee_key='café', category='Travel & Vacations')
        self.run_task(OCR, chat())
        ocr, extraction = self.bodies()
        system, user = extraction['messages']
        examples, document = user['content']
        self.assertEqual((examples['type'], document['type']), ('text', 'text'))
        self.assertEqual(
            json.loads(examples['text']),
            {'category_examples': [{'payee': 'Café', 'category': 'Travel & Vacations'}]},
        )
        self.assertIn(IBAN_A, document['text'])
        self.assertNotIn('Café', document['text'] + system['content'] + json.dumps(ocr, ensure_ascii=False))

    def test_blank_pages_are_left_out(self):
        blank = {'index': 1, 'markdown': 'Invented 999.00', 'blocks': []}
        self.run_task({**OCR, 'pages': [PAGE, blank]}, chat())
        self.assertNotIn('Invented', self.bodies()[1]['messages'][1]['content'])

    def test_answer_in_several_parts(self):
        text = json.dumps(DATA)
        parts = [
            {'type': 'thinking', 'thinking': [{'type': 'text', 'text': 'Hmm'}]},
            {'type': 'text', 'text': text[:20]}, {'type': 'text', 'text': text[20:]},
        ]
        self.assertEqual(self.run_task(OCR, chat(parts)).processing_status, 'completed')

    def test_models_and_address_are_configurable(self):
        with override_settings(
            MISTRAL_MODEL='m', MISTRAL_OCR_MODEL='o', MISTRAL_BASE_URL='https://mistral.example.com'
        ):
            self.run_task(OCR, chat())
        self.assertEqual([body['model'] for body in self.bodies()], ['o', 'm'])
        self.assertEqual({request.url.host for request in self.requests}, {'mistral.example.com'})

    def test_both_requests_are_recorded(self):
        self.run_task(OCR, chat())
        records = GeminiUsageRecord.objects.order_by('id')
        self.assertEqual(
            list(records.values_list('provider', 'model_name', 'status', 'pages', 'total_tokens')),
            [
                ('mistral', 'mistral-ocr-latest', 'succeeded', 3, None),
                ('mistral', 'mistral-small-latest', 'succeeded', None, 16),
            ],
        )
        exported = self.client.get('/api/auth/export/').data['gemini_usage']
        self.assertEqual({row['provider'] for row in exported}, {'mistral'})

    def test_both_requests_share_one_time_limit(self):
        with override_settings(AI_TIMEOUT_SECONDS=100), patch('statements.mistral.time') as clock:
            clock.monotonic.side_effect = [0, 0, 0, 70, 70, 80, 80]
            with patch('statements.mistral.record_ai_usage'):
                self.run_task(OCR, chat())
        timeouts = [request.extensions['timeout']['read'] for request in self.requests]
        self.assertEqual(timeouts[0], 100)
        self.assertLessEqual(timeouts[1], 30)

    def test_gemini_never_involves_mistral(self):
        with override_settings(AI_PROVIDER='gemini'), patch('statements.mistral._get_client') as client:
            statement_id = self.upload().data['statement_id']
            with patch('statements.services._get_gemini_client') as gemini:
                gemini.return_value.models.generate_content.return_value.text = json.dumps(DATA)
                process_statement_task.apply(args=[statement_id])
        client.assert_not_called()
        gemini.assert_called_once()
        self.assertEqual(GeminiUsageRecord.objects.get().provider, 'gemini')


class MistralFailureTests(MistralTestCase):
    def test_every_failure_has_a_code(self):
        refused = {'object': 'error', 'message': 'no', 'code': 3310}
        for name, answers, code, requests in (
            ('slow', [httpx2.ReadTimeout('slow')], 'timeout', 4),
            ('gateway timeout', [(504, 'x')], 'timeout', 4),
            ('offline', [httpx2.ConnectError('x')], 'ai_unavailable', 4),
            ('rate limit', [(429, refused)], 'ai_unavailable', 4),
            ('overloaded', [(503, '<html>')], 'ai_unavailable', 4),
            ('wrong key', [(401, {'detail': 'no'})], 'ai_unavailable', 1),
            ('no credit', [(402, refused)], 'ai_unavailable', 1),
            ('unreadable file', [(400, refused)], 'ai_unavailable', 1),
            ('no pages', [{**OCR, 'pages': []}], 'not_a_statement', 1),
            ('only images', [{**OCR, 'pages': [{'markdown': '![a](b)'}]}], 'not_a_statement', 1),
            ('strange pages', [{'pages': None}], 'invalid_ai_answer', 1),
            ('not json', ['<html>'], 'invalid_ai_answer', 1),
            ('list', [[]], 'invalid_ai_answer', 1),
            ('chat refused', [OCR, (400, refused)], 'ai_unavailable', 2),
            ('failed answer', [OCR, chat('', finish_reason='error')] * 4, 'ai_unavailable', 8),
            ('cut off', [OCR, chat(finish_reason='length')], 'invalid_ai_answer', 2),
            ('no choices', [OCR, {'choices': []}], 'invalid_ai_answer', 2),
            ('empty', [OCR, chat('')], 'invalid_ai_answer', 2),
            ('invoice', [OCR, chat('{"is_bank_statement": false}')], 'not_a_statement', 2),
        ):
            with self.subTest(name):
                statement = self.run_task(*answers)
                self.assertEqual((statement.processing_status, statement.error_code), ('failed', code))
                self.assertEqual(len(self.requests), requests)
                self.assertEqual(self.client.get('/api/usage/').data['used'], 0)

    def test_password_protected_files(self):
        for answer in ((400, {'code': 3310}), {**OCR, 'pages': []}):
            with self.subTest(answer):
                self.assertEqual(self.run_task(answer, content=ENCRYPTED).error_code, 'password_protected')
        self.assertEqual(self.run_task((401, {}), content=ENCRYPTED).error_code, 'ai_unavailable')
        self.assertEqual(self.run_task(OCR, chat(), content=ENCRYPTED).processing_status, 'completed')

    def test_temporary_failure_is_repeated(self):
        statement = self.run_task((503, {}), OCR, (429, {}), OCR, chat())
        self.assertEqual(statement.processing_status, 'completed')

    def test_spaces_around_the_key_do_no_harm(self):
        with override_settings(MISTRAL_API_KEY=f' {KEY}\n'):
            self.assertEqual(self.run_task(OCR, chat()).processing_status, 'completed')
        self.assertEqual(self.requests[0].headers['Authorization'], f'Bearer {KEY}')

    def test_missing_key(self):
        with override_settings(MISTRAL_API_KEY=''):
            self.assertEqual(self.run_task(OCR, chat()).error_code, 'ai_unavailable')
        self.assertEqual(self.requests, [])

    def test_neither_content_nor_key_is_logged_or_recorded(self):
        secret = f'cannot read {IBAN_B}'
        for answers in (
            [(400, {'message': secret, 'code': 3310})], [(500, {'message': secret, 'code': secret})],
            [(422, {'detail': [{'msg': secret}]})], [secret], [OCR, chat(secret)],
            [OCR, chat(finish_reason='length')],
        ):
            with self.subTest(answers), self.assertLogs(level='DEBUG') as logs:
                self.run_task(*answers)
            output = '\n'.join(logs.output)
            for private in (IBAN_A, IBAN_B, KEY, 'JVBERi'):
                self.assertNotIn(private, output)
        errors = GeminiUsageRecord.objects.exclude(error_type='').values_list('error_type', flat=True)
        self.assertLessEqual({'HTTP 400, code 3310', 'HTTP 500', 'HTTP 422'}, set(errors))


class SchemaTests(SimpleTestCase):
    def test_instructions_explain_every_category_and_field(self):
        for name in ALLOWED_CATEGORIES:
            self.assertIn(f'- {name}: ', SYSTEM_INSTRUCTION)
        for name in ('category_unsure', 'category_examples'):
            self.assertIn(f'"{name}"', SYSTEM_INSTRUCTION)
        numbers = re.findall(r'^(\d+)\. ', SYSTEM_INSTRUCTION, re.MULTILINE)
        self.assertEqual(numbers, [str(number) for number in range(1, len(numbers) + 1)])

    def test_strict_schema(self):
        schema = _strict_schema(RESPONSE_SCHEMA)
        row = schema['properties']['transactions']['items']
        for part in (schema, row):
            self.assertIs(part['additionalProperties'], False)
            self.assertEqual(set(part['required']), set(part['properties']))
        self.assertEqual(
            schema['properties']['period_start'], {'anyOf': [{'type': 'string'}, {'type': 'null'}]}
        )
        self.assertEqual(row['properties']['date'], {'type': 'string'})
        self.assertEqual(row['properties']['category_unsure'], {'type': 'boolean'})
        self.assertIn('Groceries & Food', row['properties']['category']['enum'])
        self.assertIn('format', RESPONSE_SCHEMA['properties']['period_start'])
