"""Transfers between own accounts: recognized, suggested and decided."""

import random
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from ..account_numbers import hash_iban
from ..models import Account, BankStatement, OwnName, Transaction
from ..transfers import recalculate_transfers
from .test_bank_accounts import IBAN_A, IBAN_B, IBAN_FOREIGN, AccountTestCase
from .test_processing import PASSWORD, ROW

User = get_user_model()
OUT = {**ROW, 'transaction_type': 'TRANSFER_OUT', 'payee_payer': 'Somebody', 'amount': -500, 'date': '2026-01-10'}
IN = {**OUT, 'transaction_type': 'TRANSFER_IN', 'amount': 500}
AUTOMATIC = (True, 'account_number')
NORMAL = (False, None)


class TransferTestCase(AccountTestCase):
    def account_a(self, *rows, **kwargs):
        return self.read(IBAN_A, rows, **kwargs)

    def account_b(self, *rows, **kwargs):
        return self.read(IBAN_B, rows, **kwargs)

    def get(self, item):
        pk = item.transactions.get().pk if isinstance(item, BankStatement) else item
        return self.client.get(f'/api/transactions/{pk}/').data

    def state(self, item):
        data = self.get(item)
        return data['own_transfer'], data['own_transfer_source']

    def change(self, item, **data):
        response = self.client.patch(f"/api/transactions/{self.get(item)['id']}/", data, format='json')
        self.assert_consistent()
        return response

    def assert_matched(self, first, second):
        first, second = self.get(first), self.get(second)
        self.assertEqual(first['matched_transaction_id'], second['id'])
        self.assertEqual(second['matched_transaction_id'], first['id'])
        self.assertEqual(first['suggested_match_ids'] + second['suggested_match_ids'], [])

    def assert_suggested(self, first, second):
        first, second = self.get(first), self.get(second)
        self.assertEqual(first['suggested_match_ids'], [second['id']])
        self.assertEqual(second['suggested_match_ids'], [first['id']])
        self.assertIsNone(first['matched_transaction_id'])

    def assert_consistent(self):
        for row in Transaction.objects.exclude(matched_transaction=None).select_related('matched_transaction'):
            self.assertEqual(row.matched_transaction.matched_transaction_id, row.pk)
            self.assertTrue(row.own_transfer)
            self.assertFalse(row.suggested_matches.exists())


class RecognitionTests(TransferTestCase):
    def test_printed_iban_makes_both_sides_a_transfer(self):
        for name, own_iban in (('both numbers', IBAN_A), ('one number', None)):
            with self.subTest(name):
                BankStatement.objects.all().delete()
                Account.objects.all().delete()
                a = self.account_a({**OUT, 'counterparty_iban': IBAN_B})
                self.assertEqual(self.state(a), NORMAL)  # Account B is not known yet.
                b = self.account_b({**IN, 'counterparty_iban': own_iban})
                self.assertEqual((self.state(a), self.state(b)), (AUTOMATIC, AUTOMATIC))
                self.assert_matched(a, b)

    def test_order_of_the_uploads_does_not_matter(self):
        b = self.account_b(IN)
        a = self.account_a({**OUT, 'counterparty_iban': IBAN_B})
        self.assertEqual(self.state(b), AUTOMATIC)
        self.assert_matched(a, b)

    def test_recognized_without_the_statement_of_the_other_account(self):
        a = self.account_a({**OUT, 'counterparty_iban': IBAN_B})
        account = self.post_account(name='Savings', iban=IBAN_B).data

        self.assertEqual(self.state(a), AUTOMATIC)
        self.assertIsNone(self.get(a)['matched_transaction_id'])

        self.client.delete(f"/api/accounts/{account['id']}/")
        self.assertEqual(self.state(a), NORMAL)

    def test_number_of_the_own_statement_is_no_counterparty(self):
        self.assertEqual(self.state(self.account_a({**OUT, 'counterparty_iban': IBAN_A})), NORMAL)

    def test_same_amounts_are_only_suggested(self):
        a = self.account_a({**OUT, 'amount': -50, 'payee_payer': 'Friend', 'counterparty_iban': IBAN_FOREIGN})
        b = self.account_b({**IN, 'amount': 50, 'payee_payer': 'Friend'})

        self.assertEqual((self.state(a), self.state(b)), (NORMAL, NORMAL))
        self.assert_suggested(a, b)

    def test_suggested_across_months_and_at_most_three_days_apart(self):
        a = self.account_a({**OUT, 'date': '2026-01-31'})
        self.assert_suggested(a, self.account_b({**IN, 'date': '2026-02-02'}))
        for day, count in (('2026-01-28', 1), ('2026-02-03', 1), ('2026-01-27', 0), ('2026-02-04', 0)):
            with self.subTest(day):
                BankStatement.objects.exclude(pk=a.pk).delete()
                self.account_b({**IN, 'date': day})
                self.assertEqual(len(self.get(a)['suggested_match_ids']), count)

    def test_never_suggested(self):
        for name, change in (
            ('card', {'transaction_type': 'CARD_PAYMENT'}),
            ('cash', {'transaction_type': 'ATM_WITHDRAWAL'}),
            ('fee', {'transaction_type': 'FEE_CHARGE'}),
            ('same sign', {'amount': 500}),
            ('other amount', {'amount': -500.01}),
        ):
            with self.subTest(name):
                BankStatement.objects.all().delete()
                a, b = self.account_a({**OUT, **change}), self.account_b(IN)
                self.assertEqual(self.get(a)['suggested_match_ids'] + self.get(b)['suggested_match_ids'], [])
        with self.subTest('same account'):
            BankStatement.objects.all().delete()
            self.account_a(OUT, IN)
            self.assertEqual(self.client.get('/api/transactions/?transfer_suggested=true').data['count'], 0)
        with self.subTest('unknown account'):
            BankStatement.objects.all().delete()
            self.read(None, [OUT])
            self.account_b(IN)
            self.assertEqual(self.client.get('/api/transactions/?transfer_suggested=true').data['count'], 0)

    def test_confirmed_own_name(self):
        row = {**OUT, 'payee_payer': 'Alice  EXAMPLE'}
        a, b = self.account_a(row), self.account_b({**IN, 'payee_payer': 'Alice Example'})
        self.assert_suggested(a, b)

        name = self.client.post('/api/own-names/', {'name': 'alice example'}, format='json')
        self.assertEqual(name.status_code, 201)
        self.assertEqual(self.state(a), (True, 'confirmed_name'))
        self.assert_matched(a, b)
        again = self.client.post('/api/own-names/', {'name': 'ALICE example'}, format='json')
        self.assertEqual((again.status_code, again.data['code']), (409, 'duplicate_name'))
        self.assertEqual(self.client.get('/api/own-names/').data['results'][0]['name'], 'alice example')

        self.assertEqual(self.client.delete(f"/api/own-names/{name.data['id']}/").status_code, 200)
        self.assertEqual(self.state(a), NORMAL)
        self.assert_suggested(a, b)

    def test_printed_iban_counts_more_than_the_name(self):
        OwnName.objects.create(user=self.user, name='Somebody', name_key='somebody')
        self.post_account(name='B', iban=IBAN_B)
        self.assertEqual(self.state(self.account_a({**OUT, 'counterparty_iban': IBAN_B})), AUTOMATIC)

    def test_several_equal_transfers_belong_to_one_pair_each(self):
        row = {**OUT, 'counterparty_iban': IBAN_B}
        self.account_a(row, row, {**row, 'date': '2026-01-11'})
        self.account_b(IN, IN, {**IN, 'date': '2026-01-11'})

        self.assert_consistent()
        self.assertEqual(Transaction.objects.exclude(matched_transaction=None).count(), 6)

    def test_ambiguous_income_is_not_swallowed(self):
        a = self.account_a({**OUT, 'counterparty_iban': IBAN_B})
        b = self.account_b(IN, {**IN, 'payee_payer': 'Friend'})

        self.assertEqual(self.state(a), AUTOMATIC)
        self.assertFalse(b.transactions.filter(own_transfer=True).exists())
        self.assertEqual(len(self.get(a)['suggested_match_ids']), 2)

    def test_partner_with_its_own_number_is_preferred(self):
        a = self.account_a({**OUT, 'counterparty_iban': IBAN_B, 'date': '2026-01-09'})
        b = self.account_b({**IN, 'date': '2026-01-09'}, {**IN, 'counterparty_iban': IBAN_A})
        partner = b.transactions.get(counterparty_hash__isnull=False)
        self.assert_matched(a, partner.pk)
        self.assertEqual(b.transactions.filter(own_transfer=True).count(), 1)

    def test_named_account_rules_out_other_accounts(self):
        self.post_account(name='C', iban=IBAN_FOREIGN)
        a = self.account_a({**OUT, 'counterparty_iban': IBAN_FOREIGN})
        b = self.account_b(IN)
        self.assertEqual((self.state(a), self.state(b)), (AUTOMATIC, NORMAL))
        self.assertEqual(self.get(b)['suggested_match_ids'], [])

    def test_changed_account_of_a_statement(self):
        a, b = self.account_a(OUT), self.read(None, [IN])
        self.assertEqual(self.get(a)['suggested_match_ids'], [])
        account = self.post_account(name='B').data['id']
        self.client.patch(f'/api/statements/{b.pk}/', {'account_id': account}, format='json')
        self.assert_suggested(a, b)

    def test_deleting_statements(self):
        def one(b):
            self.client.delete(f'/api/statements/{b.pk}/')

        def retention(b):
            BankStatement.objects.filter(pk=b.pk).update(uploaded_at=timezone.now() - timedelta(days=9999))
            call_command('delete_expired_data', verbosity=0)

        for delete in (one, retention):
            for number in (IBAN_B, None):
                with self.subTest(delete=delete.__name__, number=number):
                    BankStatement.objects.all().delete()
                    self.post_account(name='B', iban=IBAN_B)
                    a, b = self.account_a({**OUT, 'counterparty_iban': number}), self.account_b(IN)
                    a.refresh_from_db()
                    before = a.updated_at
                    delete(b)
                    a.refresh_from_db()
                    data = self.get(a)
                    self.assertEqual(data['own_transfer'], number is not None)
                    self.assertEqual((data['matched_transaction_id'], data['suggested_match_ids']), (None, []))
                    self.assertGreater(a.updated_at, before)

    def test_accounts_and_names_of_other_users_are_ignored(self):
        bob = User.objects.create_user('bob', 'bob@example.com', PASSWORD)
        account = Account.objects.create(user=bob, name='x', number_hash=hash_iban(bob.pk, IBAN_B))
        OwnName.objects.create(user=bob, name='Somebody', name_key='somebody')
        statement = BankStatement.objects.create(user=bob, file=self.pdf(), account=account)
        bobs = self.add(statement, amount='500.00', date='2026-01-10', transaction_type='TRANSFER_IN')

        a = self.account_a({**OUT, 'counterparty_iban': IBAN_B})

        self.assertEqual((self.state(a), self.get(a)['suggested_match_ids']), (NORMAL, []))
        for path in (f'/api/transactions/{bobs.pk}/', f'/api/own-names/{OwnName.objects.get().pk}/'):
            self.assertEqual(self.client.delete(path).status_code, 404 if 'own' in path else 405)
        self.assertEqual(self.change(a, matched_transaction_id=bobs.pk).status_code, 404)
        self.assertEqual(self.client.get('/api/own-names/').data['count'], 0)


class DecisionTests(TransferTestCase):
    def setUp(self):
        super().setUp()
        self.a, self.b = self.account_a(OUT), self.account_b(IN)

    def recalculate(self):
        with transaction.atomic():
            recalculate_transfers(self.user.pk)

    def test_rejected_suggestion_never_comes_back(self):
        self.assertEqual(self.change(self.a, own_transfer=False).status_code, 200)

        def assert_rejected():
            self.assertEqual(self.state(self.a), (False, 'user'))
            self.assertEqual(self.get(self.a)['suggested_match_ids'], [])
            self.assertEqual(self.get(self.b)['suggested_match_ids'], [])

        assert_rejected()
        self.recalculate()
        assert_rejected()
        self.account_a({**OUT, 'payee_payer': 'Worded differently'}, statement=self.a)
        assert_rejected()
        self.account_b(IN, statement=self.b)
        assert_rejected()

        # Even a printed number does not overrule the user.
        self.account_a({**OUT, 'counterparty_iban': IBAN_B}, statement=self.a)
        assert_rejected()

        self.change(self.a, own_transfer=None)
        self.assertEqual(self.state(self.a), AUTOMATIC)
        self.assert_matched(self.a, self.b)

    def test_confirmed_suggestion(self):
        response = self.change(self.a, matched_transaction_id=self.get(self.b)['id'])

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((self.state(self.a), self.state(self.b)), ((True, 'user'), (True, 'user')))
        self.assert_matched(self.a, self.b)
        self.account_b(IN, statement=self.b)  # Gets a new ID.
        self.assert_matched(self.a, self.b)
        self.assertEqual(self.state(self.b), (True, 'user'))

        self.change(self.b, matched_transaction_id=None)
        self.assertEqual((self.state(self.a), self.state(self.b)), (NORMAL, NORMAL))
        self.assert_suggested(self.a, self.b)

    def test_transfer_without_a_partner(self):
        self.change(self.a, own_transfer=True)
        self.assertEqual(self.state(self.a), (True, 'user'))
        self.assertEqual(self.state(self.b), NORMAL)
        self.assert_suggested(self.a, self.b)

    def test_rejecting_one_side_frees_the_other(self):
        self.change(self.a, matched_transaction_id=self.get(self.b)['id'])
        self.change(self.b, own_transfer=False)
        self.assertEqual((self.state(self.a), self.state(self.b)), (NORMAL, (False, 'user')))
        self.assertIsNone(self.get(self.a)['matched_transaction_id'])

    def test_separate_decisions_survive_the_end_of_an_automatic_pair(self):
        self.change(self.a, own_transfer=True)
        self.change(self.b, own_transfer=True)
        self.assert_matched(self.a, self.b)

        self.change(self.a, own_transfer=False)

        self.assertEqual((self.state(self.a), self.state(self.b)), ((False, 'user'), (True, 'user')))

    def test_deleted_partner_of_a_confirmed_pair(self):
        self.change(self.a, matched_transaction_id=self.get(self.b)['id'])
        self.client.delete(f'/api/statements/{self.b.pk}/')
        self.assertEqual(self.state(self.a), (True, 'user'))
        other = self.account_b(IN)
        self.assert_suggested(self.a, other)

    def test_true_keeps_an_existing_pair(self):
        self.change(self.a, matched_transaction_id=self.get(self.b)['id'])
        self.change(self.a, own_transfer=True)
        self.assert_matched(self.a, self.b)

    def test_confirmed_partner_cannot_be_taken_away(self):
        other = self.account_a(OUT)
        target = self.get(self.b)['id']
        self.change(self.a, matched_transaction_id=target)

        response = self.change(other, matched_transaction_id=target, category='Transfers & P2P')

        self.assertEqual((response.status_code, response.data['code']), (409, 'already_matched'))
        self.assertEqual(self.get(other)['category'], ROW['category'])
        self.assert_matched(self.a, self.b)

    def test_automatic_pair_can_be_corrected(self):
        self.account_a({**OUT, 'counterparty_iban': IBAN_B}, statement=self.a)
        self.assert_matched(self.a, self.b)
        other = self.account_a(OUT)
        self.assertEqual(self.change(other, matched_transaction_id=self.get(self.b)['id']).status_code, 200)
        self.assert_matched(other, self.b)
        self.assertEqual(self.state(self.a), AUTOMATIC)
        self.assertIsNone(self.get(self.a)['matched_transaction_id'])

    def test_invalid_pairs(self):
        same_account = self.account_a(IN)
        same_sign = self.account_b(OUT)
        for body, code in (
            ({'matched_transaction_id': self.get(self.a)['id']}, 400),
            ({'matched_transaction_id': self.get(same_account)['id']}, 400),
            ({'matched_transaction_id': self.get(same_sign)['id']}, 400),
            ({'matched_transaction_id': self.get(self.b)['id'], 'own_transfer': False}, 400),
            ({'matched_transaction_id': self.get(self.b)['id'], 'own_transfer': None}, 400),
            ({'matched_transaction_id': 999_999}, 404),
            ({'matched_transaction_id': 'x'}, 400),
            ({'own_transfer': 'maybe'}, 400),
        ):
            with self.subTest(body):
                self.assertEqual(self.change(self.a, **body).status_code, code)
        self.assertEqual(self.state(self.a), NORMAL)

    def test_filters(self):
        self.change(self.a, own_transfer=True)
        for query, expected in (
            ('own_transfer=true', {self.a}), ('own_transfer=false', {self.b}),
            ('transfer_suggested=true', {self.a, self.b}), ('transfer_suggested=false', set()),
            ('own_transfer=true&transfer_suggested=true', {self.a}),
        ):
            rows = self.client.get(f'/api/transactions/?{query}').data['results']
            self.assertEqual({row['statement_id'] for row in rows}, {item.pk for item in expected}, query)

    def test_updated_at_of_both_statements(self):
        for body in ({'matched_transaction_id': self.get(self.b)['id']}, {'own_transfer': False}):
            BankStatement.objects.update(updated_at=timezone.now() - timedelta(days=1))
            self.change(self.a, **body)
            self.assertFalse(
                BankStatement.objects.filter(updated_at__lt=timezone.now() - timedelta(hours=1)).exists(), body
            )

    def test_unchanged_data_is_not_written(self):
        with CaptureQueriesContext(connection) as queries:
            self.recalculate()
        self.assertFalse([q for q in queries if q['sql'].startswith(('UPDATE', 'INSERT', 'DELETE'))])


class InvariantTests(TransferTestCase):
    def test_random_data_always_gives_consistent_stable_results(self):
        generator = random.Random(4711)  # noqa: S311
        hashes = [hash_iban(self.user.pk, iban) for iban in (IBAN_A, IBAN_B)]
        accounts = [
            Account.objects.create(user=self.user, name=str(n), number_hash=number)
            for n, number in enumerate([*hashes, None])
        ]
        OwnName.objects.create(user=self.user, name='Alice', name_key='alice')
        statements = [self.statement(account=account) for account in [*accounts, None]]
        for _ in range(15):
            Transaction.objects.all().delete()
            Transaction.objects.bulk_create(
                Transaction(
                    statement=generator.choice(statements),
                    date=date(2026, 1, 1) + timedelta(days=generator.randrange(8)),
                    amount=Decimal(generator.choice([-20, -10, 0, 10, 20])),
                    payee_payer=generator.choice(['Alice', 'Bob', '']),
                    description='',
                    transaction_type=generator.choice(['TRANSFER_IN', 'TRANSFER_OUT', 'CARD_PAYMENT']),
                    counterparty_hash=generator.choice([*hashes, 'foreign', None, None]),
                    **generator.choice([
                        {}, {}, {}, {'own_transfer': True, 'own_transfer_source': 'user'},
                        {'own_transfer': False, 'own_transfer_source': 'user'},
                    ]),
                )
                for _ in range(60)
            )
            decisions = dict(
                Transaction.objects.filter(own_transfer_source='user').values_list('pk', 'own_transfer')
            )
            fields = ('pk', 'own_transfer', 'own_transfer_source', 'matched_transaction', 'suggested_matches')
            results = []
            for _ in range(2):
                with transaction.atomic():
                    recalculate_transfers(self.user.pk)
                results.append(sorted(Transaction.objects.values_list(*fields), key=str))
            self.assertEqual(*results)
            self.assert_consistent()
            for pk, own_transfer in decisions.items():
                row = Transaction.objects.get(pk=pk)
                self.assertEqual((row.own_transfer, row.own_transfer_source), (own_transfer, 'user'))
            for row in Transaction.objects.exclude(suggested_matches=None):
                self.assertNotEqual(row.transaction_type, 'CARD_PAYMENT')
