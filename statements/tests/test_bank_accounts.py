"""Own accounts: recognized by number, without the number being kept."""

import json
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase

from ..account_numbers import hash_iban, mask_ibans, normalize_iban
from ..models import Account, BankStatement
from .test_processing import PASSWORD, ROW
from .test_transactions import TransactionTestCase

User = get_user_model()
IBAN_A = 'DE89370400440532013000'
IBAN_B = 'GB29NWBK60161331926819'
IBAN_FOREIGN = 'FR1420041010050500013M02606'


class IbanTests(SimpleTestCase):
    def test_only_valid_ibans_are_accepted(self):
        for value in (IBAN_A, 'de89 3704 0044 0532 0130 00', IBAN_B, IBAN_FOREIGN):
            self.assertIsNotNone(normalize_iban(value), value)
        for value in (
            'DE89370400440532013001', 'DE8937040044053201300', 'DE89 **** **** 3000', 'XX89370400440532013000',
            '', None, 5, 'DE٨٩370400440532013000',
        ):
            self.assertIsNone(normalize_iban(value), value)

    def test_ibans_are_masked_in_texts(self):
        for text, expected in (
            (f'To {IBAN_A} thanks', 'To …3000 thanks'),
            ('Rent DE89 3704 0044 0532 0130 00 REWE 12', 'Rent …3000 REWE 12'),
            (f'IBAN{IBAN_A}{IBAN_B}BIC', 'IBAN…3000…6819BIC'),
            (f'{IBAN_A}, {IBAN_B}', '…3000, …6819'),
            ('Invoice DE12 3456, AB12', 'Invoice DE12 3456, AB12'),
            ('', ''),
        ):
            self.assertEqual(mask_ibans(text), expected)

    def test_misread_ibans_are_masked_too(self):
        for text, expected in (
            ('To DE89370400440532013001 thanks', 'To …3001 thanks'),
            ('Rent DE89 3704 0044 0532 0130 01 REWE 12', 'Rent …3001 REWE 12'),
            ('DE89 37040044 0532013001 20260131', '…3001 20260131'),
            ('IBANDE89370400440532013001REWE', 'IBAN…3001REWE'),
            ('DE8937040044053201300, one digit short', '…1300, one digit short'),
            ('DE893704004405320130011 one too many', '…0011 one too many'),
            ('DE89 37O4 0O44 0532 0130 00', '…3000'),
            ('GB29 NWBK 6016 1331 9268 18', '…6818'),
            ('FR14 2004 1010 0505 0001 3M02 607', '…2607'),
            ('NL06ABNA307986837', '…6837'),
            (f'LU20 {IBAN_A}', 'LU20 …3000'),
        ):
            self.assertEqual(mask_ibans(text), expected)

    def test_unusual_separators_do_not_hide_an_iban(self):
        for separator in ('\u00a0', '\u2011', '\u200b', '-', '.', '  ', '\n'):
            text = separator.join(('DE89', '3704', '0044', '0532', '0130', '00'))
            self.assertEqual(mask_ibans(text), '…3000', repr(separator))

    def test_other_references_stay_readable(self):
        for text in (
            'Creditor DE98ZZZ09999999999 1234', 'Creditor NL12ZZZ123456780000', 'Mandate RF18539007547034',
            'Invoice No.1234567890123', 'Invoice No 1234567890123', 'Order AT12 2026-01-31 12345678',
            'BE12 3456 7890 MARKT', 'DE12 REWE SAGT DANKE 1234', 'Card 4111 1111 1111 1111', 'ADE1237040044053201300155',
        ):
            self.assertEqual(mask_ibans(text), text)

    def test_hash_depends_on_key_and_user(self):
        first = hash_iban(1, IBAN_A)
        self.assertNotEqual(first, hash_iban(2, IBAN_A))
        with self.settings(ACCOUNT_NUMBER_KEY='other'):
            self.assertNotEqual(first, hash_iban(1, IBAN_A))


class AccountTestCase(TransactionTestCase):
    def read(self, iban=IBAN_A, rows=(ROW,), statement=None, **values):
        return self.process(
            {'ai_evaluation': '', 'account_iban': iban, 'transactions': list(rows), **values}, statement
        )

    def post_account(self, **data):
        return self.client.post('/api/accounts/', data, format='json')


class AccountTests(AccountTestCase):
    def test_transactions_only_keep_the_last_four_characters(self):
        misread = 'DE89 3704 0044 0532 0130 01'
        statement = self.read(rows=(
            {**ROW, 'payee_payer': f'Jane {IBAN_B}', 'description': f'{"x" * 480} {IBAN_A}'},
            {**ROW, 'payee_payer': f'Jane {misread}', 'description': f'Rent {misread} May'},
        ))
        self.assertEqual(
            list(statement.transactions.order_by('id').values_list('payee_payer', 'description')),
            [('Jane …6819', f'{"x" * 480} …3000'), ('Jane …3001', 'Rent …3001 May')],
        )

    def test_accounts_are_created_and_recognized(self):
        first = self.read()
        again = self.read('DE89 3704 0044 0532 0130 00')
        other = self.read(IBAN_B)

        self.assertEqual(first.account.name, 'Account 3000')
        self.assertEqual(first.account.last4, '3000')
        self.assertEqual(again.account, first.account)
        self.assertNotEqual(other.account, first.account)
        for iban in (None, 'DE89 3704 **** 3000', 'DE89370400440532013001'):
            self.assertIsNone(self.read(iban).account)
        self.assertEqual(self.client.get('/api/accounts/').data['count'], 2)

    def test_account_added_by_hand_is_recognized(self):
        response = self.post_account(name='Savings', iban='de89 3704 0044 0532 0130 00')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual((response.data['name'], response.data['last4']), ('Savings', '3000'))
        self.assertNotIn('iban', response.data)
        self.assertEqual(self.read().account_id, response.data['id'])

        duplicate = self.post_account(name='Again', iban=IBAN_A)
        self.assertEqual((duplicate.status_code, duplicate.data['code']), (409, 'duplicate_account'))
        self.assertEqual(duplicate.data['account_id'], response.data['id'])

    def test_accounts_without_number_and_changes(self):
        cash = self.post_account(name='Cash').data
        self.assertIsNone(cash['last4'])
        self.assertEqual(self.post_account(name='Cash 2').status_code, 201)
        url = f"/api/accounts/{cash['id']}/"

        data = self.client.patch(url, {'name': 'Main', 'iban': IBAN_A}, format='json').data
        self.assertEqual((data['name'], data['last4']), ('Main', '3000'))
        self.assertEqual(self.client.patch(url, {'name': 'Main 2'}, format='json').data['last4'], '3000')
        self.assertEqual(self.client.get(url).data['name'], 'Main 2')
        for body in ({'name': ''}, {'iban': 'DE00'}, {'name': None}):
            self.assertEqual(self.client.patch(url, body, format='json').status_code, 400)
        self.assertEqual(self.post_account(iban=IBAN_B).status_code, 400)

    def test_deleting_an_account_keeps_statements_and_transactions(self):
        statement = self.read()
        before = statement.updated_at
        response = self.client.delete(f'/api/accounts/{statement.account_id}/')

        self.assertEqual(response.status_code, 200)
        statement.refresh_from_db()
        self.assertIsNone(statement.account)
        self.assertGreater(statement.updated_at, before)
        self.assertEqual(statement.transactions.count(), 1)

    def test_choice_of_the_user_is_kept(self):
        statement = self.read()
        mine = self.post_account(name='Mine').data['id']
        url = f'/api/statements/{statement.pk}/'
        for account_id in (mine, None):
            response = self.client.patch(url, {'account_id': account_id}, format='json')
            self.assertEqual((response.status_code, response.data['account_id']), (200, account_id))
            self.assertEqual(self.read(statement=statement).account_id, account_id)
        for body in ({}, {'account_id': 'x'}, {'account_id': 0}, {'account_id': 2**70}):
            self.assertEqual(self.client.patch(url, body, format='json').status_code, 400)
        self.assertEqual(self.client.patch(url, {'account_id': 999_999}, format='json').status_code, 404)

    def test_filters(self):
        first, second = self.read(), self.read(IBAN_B)
        for path in ('statements', 'transactions'):
            rows = self.client.get(f'/api/{path}/?account_id={second.account_id}').data['results']
            self.assertEqual([row['account_id'] for row in rows], [second.account_id])
            self.assertEqual(self.client.get(f'/api/{path}/?account_id=x').status_code, 400)
        detail = self.client.get(f'/api/statements/{first.pk}/').data
        self.assertEqual(detail['transactions'][0]['account_id'], first.account_id)

    def test_accounts_of_other_users_are_not_found(self):
        bob = User.objects.create_user('bob', 'bob@example.com', PASSWORD)
        account = Account.objects.create(user=bob, name='x', number_hash=hash_iban(bob.pk, IBAN_A))
        bobs = BankStatement.objects.create(user=bob, file=self.pdf(), account=account)
        mine = self.read()

        self.assertNotEqual(mine.account, account)
        url = f'/api/accounts/{account.pk}/'
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.patch(url, {'name': 'y'}, format='json').status_code, 404)
        self.assertEqual(self.client.delete(url).status_code, 404)
        for statement, target in ((mine, account.pk), (bobs, mine.account_id)):
            response = self.client.patch(
                f'/api/statements/{statement.pk}/', {'account_id': target}, format='json'
            )
            self.assertEqual(response.status_code, 404)
        self.assertEqual(self.client.get(f'/api/transactions/?account_id={account.pk}').data['count'], 0)

    def test_full_ibans_are_neither_stored_nor_logged_nor_returned(self):
        row = {**ROW, 'payee_payer': f'Jane {IBAN_B}', 'description': f'x {IBAN_FOREIGN}'}
        with self.assertLogs(level='DEBUG') as logs:
            # The broken row makes sure that something is logged.
            self.read(rows=[row, {**row, 'date': IBAN_A}], bank_name=f'Bank {IBAN_A}', ai_evaluation=IBAN_A)
            self.post_account(name=f'My {IBAN_B}', iban=IBAN_B)
            self.post_account(name='x', iban=IBAN_B[:-1])
            with patch('statements.services._parse_answer', side_effect=KeyError('x')):
                self.fail_processing(self.statement().pk, KeyError('x'))
        dump = StringIO()
        call_command('dumpdata', 'statements', stdout=dump)
        export = json.dumps(self.client.get('/api/auth/export/').json())
        for text in (dump.getvalue(), export, ''.join(logs.output)):
            for iban in (IBAN_A, IBAN_B, IBAN_FOREIGN):
                self.assertNotIn(iban, text)
                self.assertNotIn(iban[4:-4], text)
        self.assertIn('…3000', dump.getvalue().encode().decode('unicode_escape', 'ignore') + export.encode().decode('unicode_escape'))
