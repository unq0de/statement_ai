"""Corrections by the user: categories, rules and what survives a new reading."""

import json
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone

from ..extraction import USER_INSTRUCTION
from ..models import AuditEvent, BankStatement, CategoryRule, Transaction
from .test_processing import PASSWORD, ROW, GeminiTestCase

User = get_user_model()
GROCERIES, SHOPPING, EDUCATION = 'Groceries & Food', 'Shopping & Retail', 'Education & Childcare'
P2P = 'Transfers & P2P'


class TransactionTestCase(GeminiTestCase):
    def add(self, statement=None, **values):
        values = {
            'date': '2026-01-31', 'amount': '-12.50', 'payee_payer': 'Shop', 'description': '',
            'transaction_type': 'CARD_PAYMENT', 'category': GROCERIES, **values,
        }
        return Transaction.objects.create(statement=statement or self.statement(), **values)

    def patch(self, transaction, **data):
        return self.client.patch(f'/api/transactions/{transaction.pk}/', data, format='json')

    def categories(self):
        return list(Transaction.objects.order_by('pk').values_list('category', flat=True))


class CategoryTests(TransactionTestCase):
    def test_category_of_one_transaction(self):
        first = self.add()
        self.add()
        response = self.patch(first, category=SHOPPING)

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((response.data['category'], response.data['category_edited']), (SHOPPING, True))
        self.assertEqual(response.data['statement_id'], first.statement_id)
        self.assertEqual(self.categories(), [SHOPPING, GROCERIES])
        self.assertFalse(CategoryRule.objects.exists())
        self.assertTrue(AuditEvent.objects.filter(event_type='transaction.updated').exists())

    def test_invalid_changes(self):
        transaction = self.add(payee_payer='')
        for data in (
            {}, {'category': 'Gifts'}, {'category': None}, {'category': ''}, {'apply_to_payee': True},
            {'amount': '1.00'}, {'category': SHOPPING, 'apply_to_payee': True},
        ):
            with self.subTest(data):
                self.assertEqual(self.patch(transaction, **data).status_code, 400)
        url = f'/api/transactions/{transaction.pk}/'
        self.assertEqual(self.client.put(url, {'category': SHOPPING}, format='json').status_code, 405)
        self.assertEqual(self.client.delete(url).status_code, 405)
        self.assertEqual(self.categories(), [GROCERIES])

    def test_rule_covers_existing_and_future_transactions_of_the_payee(self):
        first = self.add(payee_payer='Shop')
        self.add(payee_payer=' SHOP ')
        self.add(payee_payer='Shopping Center')

        self.assertEqual(self.patch(first, category=SHOPPING, apply_to_payee=True).status_code, 200)

        self.assertEqual(self.categories(), [SHOPPING, SHOPPING, GROCERIES])
        self.assertEqual(
            list(Transaction.objects.order_by('pk').values_list('category_edited', flat=True)),
            [True, False, False],
        )
        statement = self.process({'ai_evaluation': '', 'transactions': [{**ROW, 'payee_payer': 'shop'}, ROW]})
        self.assertEqual(set(statement.transactions.values_list('category', flat=True)), {SHOPPING})

    def test_rule_keeps_exceptions_and_can_be_changed(self):
        exception, first, second = self.add(), self.add(), self.add()
        self.patch(exception, category=EDUCATION)
        self.patch(first, category=SHOPPING, apply_to_payee=True)
        self.assertEqual(self.categories(), [EDUCATION, SHOPPING, SHOPPING])

        self.patch(second, category=GROCERIES, apply_to_payee=True)

        self.assertEqual(self.categories(), [EDUCATION, GROCERIES, GROCERIES])
        self.assertEqual(CategoryRule.objects.get().category, GROCERIES)

    def test_rules_are_listed_and_deleted(self):
        self.patch(self.add(), category=SHOPPING, apply_to_payee=True)
        rule = self.client.get('/api/category-rules/').data['results'][0]
        self.assertEqual((rule['payee'], rule['category']), ('Shop', SHOPPING))

        self.assertEqual(self.client.delete(f"/api/category-rules/{rule['id']}/").status_code, 200)

        self.assertEqual(self.categories(), [SHOPPING])
        statement = self.process({'ai_evaluation': '', 'transactions': [ROW]})
        self.assertEqual(statement.transactions.get().category, GROCERIES)

    def test_data_of_other_users_is_neither_found_nor_changed(self):
        bob = User.objects.create_user('bob', 'bob@example.com', PASSWORD)
        bobs = self.add(BankStatement.objects.create(user=bob, file=self.pdf()))
        rule = CategoryRule.objects.create(user=bob, payee='x', payee_key='x', category=SHOPPING)

        self.assertEqual(self.patch(bobs, category=SHOPPING).status_code, 404)
        self.assertEqual(self.client.delete(f'/api/category-rules/{rule.pk}/').status_code, 404)
        self.assertEqual(self.client.get('/api/category-rules/').data['count'], 0)
        self.patch(self.add(), category=SHOPPING, apply_to_payee=True)
        bobs.refresh_from_db()
        self.assertEqual(bobs.category, GROCERIES)

    def test_own_category_survives_processing_again(self):
        statement = self.process({'ai_evaluation': '', 'transactions': [ROW, ROW, {**ROW, 'payee_payer': 'Cafe'}]})
        cafe = statement.transactions.get(payee_payer='Cafe')
        self.patch(cafe, category=EDUCATION)

        for name in ('Cafe', 'Café Central'):  # Gemini may word it differently.
            with self.subTest(name):
                self.process(
                    {'ai_evaluation': '', 'transactions': [ROW, ROW, {**ROW, 'payee_payer': name}]}, statement
                )
                edited = statement.transactions.get(category_edited=True)
                self.assertEqual(edited.category, EDUCATION)
                self.assertEqual(statement.transactions.count(), 3)


class OrderTests(TransactionTestCase):
    def test_statement_keeps_the_order_of_its_transactions(self):
        # Enough rows that PostgreSQL has to move a changed one to another place.
        names = [f'Payee {number}' for number in range(200)]
        statement = self.process(
            {'ai_evaluation': '', 'transactions': [{**ROW, 'payee_payer': name} for name in names]}
        )
        self.patch(statement.transactions.get(payee_payer=names[100]), category=SHOPPING)

        data = self.client.get(f'/api/statements/{statement.pk}/').data
        self.assertEqual([row['payee_payer'] for row in data['transactions']], names)


class CategoryExampleTests(TransactionTestCase):
    """Earlier decisions of the user are sent along with the next statement."""

    def rule(self, payee, category, user=None):
        return CategoryRule.objects.create(
            user=user or self.user, payee=payee, payee_key=payee.casefold(), category=category
        )

    def request_texts(self):
        self.process({'ai_evaluation': '', 'transactions': []})
        return [part for part in self.generate.call_args.kwargs['contents'] if isinstance(part, str)]

    def examples(self):
        """The examples in the request as (payee, category)."""
        for text in self.request_texts():
            if text.startswith('{'):
                rows = json.loads(text)['category_examples']
                return [(row['payee'], row['category']) for row in rows]
        return []

    def test_rules_come_first_then_corrections_from_new_to_old(self):
        statement = self.statement()
        self.add(statement, payee_payer='Old', date='2025-01-01', category_edited=True)
        self.add(statement, payee_payer='New', date='2026-01-01', category=EDUCATION, category_edited=True)
        self.add(statement, payee_payer='Chosen by the AI')
        self.add(statement, payee_payer='', category_edited=True)
        self.rule('Bäckerei', SHOPPING)
        self.assertEqual(self.examples(), [('Bäckerei', SHOPPING), ('New', EDUCATION), ('Old', GROCERIES)])

    def test_every_payee_appears_once_with_the_strongest_decision(self):
        self.add(payee_payer=' SHOP ', date='2026-01-03', category=EDUCATION, category_edited=True)
        self.add(payee_payer='Cafe', date='2026-01-02', category=EDUCATION, category_edited=True)
        self.add(payee_payer='CAFE', date='2026-01-01', category=GROCERIES, category_edited=True)
        self.rule('Shop', SHOPPING)
        self.assertEqual(self.examples(), [('Shop', SHOPPING), ('Cafe', EDUCATION)])

    def test_at_most_100(self):
        statement = self.statement()
        for number in range(60):
            self.rule(f'Rule {number}', SHOPPING)
            self.add(statement, payee_payer=f'Single {number}', category_edited=True)
        examples = self.examples()
        self.assertEqual(len(examples), 100)
        self.assertEqual(sum(payee.startswith('Rule') for payee, _ in examples), 60)

    def test_private_persons_are_left_out(self):
        self.rule('Jane Doe', P2P)
        # An older exception must not reveal the name either.
        self.add(payee_payer='Jane Doe', category=SHOPPING, category_edited=True)
        self.add(payee_payer='John Doe', category=P2P, date='2026-01-02', category_edited=True)
        self.add(payee_payer='John Doe', category=SHOPPING, date='2026-01-01', category_edited=True)
        self.assertEqual(self.examples(), [])
        self.assertNotIn('Doe', ''.join(self.request_texts()))

    def test_only_data_of_the_owner(self):
        bob = User.objects.create_user('bob', 'bob@example.com', PASSWORD)
        self.rule('Bobs rule', SHOPPING, user=bob)
        self.add(
            BankStatement.objects.create(user=bob, file=self.pdf()), payee_payer='Bobs shop', category_edited=True
        )
        self.rule('Mine', SHOPPING)
        self.assertEqual(self.examples(), [('Mine', SHOPPING)])

    def test_account_numbers_from_before_they_were_masked_are_not_sent(self):
        self.add(payee_payer='Shop DE89370400440532013000', category_edited=True)
        self.assertEqual(self.examples(), [('Shop …3000', GROCERIES)])

    def test_without_decisions_nothing_is_added(self):
        self.assertEqual(self.request_texts(), [USER_INSTRUCTION])

    def test_rules_win_over_the_ai(self):
        self.rule('Shop', SHOPPING)
        statement = self.process({'ai_evaluation': '', 'transactions': [{**ROW, 'category': EDUCATION}]})
        self.assertEqual(statement.transactions.get().category, SHOPPING)


class CategoryUnsureTests(TransactionTestCase):
    def read(self, statement=None, **changes):
        statement = self.process({'ai_evaluation': '', 'transactions': [{**ROW, **changes}]}, statement)
        return statement.transactions.get()

    def test_doubt_of_the_ai_is_stored_and_returned(self):
        transaction = self.read(category_unsure=True)
        self.assertIs(self.client.get(f'/api/transactions/{transaction.pk}/').data['category_unsure'], True)

    def test_missing_or_invalid_values_count_as_sure(self):
        self.assertIs(self.read().category_unsure, False)
        for value in (False, None, 'true', 1, [True]):
            with self.subTest(value):
                self.assertIs(self.read(category_unsure=value).category_unsure, False)

    def test_a_rule_removes_the_doubt(self):
        CategoryRule.objects.create(user=self.user, payee='Shop', payee_key='shop', category=GROCERIES)
        self.assertIs(self.read(category_unsure=True).category_unsure, False)

    def test_choosing_or_confirming_a_category_removes_the_doubt(self):
        for category in (SHOPPING, GROCERIES):
            with self.subTest(category):
                transaction = self.add(category_unsure=True)
                self.assertIs(self.patch(transaction, category=category).data['category_unsure'], False)

    def test_other_changes_keep_the_doubt(self):
        transaction = self.add(category_unsure=True)
        self.assertIs(self.patch(transaction, own_transfer=False).data['category_unsure'], True)

    def test_a_new_rule_removes_the_doubt_everywhere(self):
        first = self.add()
        same, different = self.add(category_unsure=True), self.add(category=SHOPPING, category_unsure=True)
        other_payee = self.add(payee_payer='Other', category_unsure=True)
        long_ago = timezone.now() - timedelta(days=1)
        BankStatement.objects.update(updated_at=long_ago)

        self.patch(first, category=GROCERIES, apply_to_payee=True)

        for transaction, unsure in ((same, False), (different, False), (other_payee, True)):
            transaction.refresh_from_db()
            self.assertIs(transaction.category_unsure, unsure)
            self.assertEqual(transaction.statement.updated_at == long_ago, unsure)

    def test_a_decision_survives_processing_again(self):
        transaction = self.read(category_unsure=True)
        self.patch(transaction, category=GROCERIES)
        self.assertIs(self.read(transaction.statement, category_unsure=True).category_unsure, False)


class UpdatedAtTests(TransactionTestCase):
    def assert_changes(self, statement, action, expected=True):
        long_ago = timezone.now() - timedelta(days=1)
        BankStatement.objects.filter(pk=statement.pk).update(updated_at=long_ago)
        action()
        changed = BankStatement.objects.get(pk=statement.pk).updated_at > long_ago
        self.assertEqual(changed, expected)

    def test_changes_with_the_statement_and_its_transactions(self):
        first, same_payee, other = self.add(), self.add(), self.add(payee_payer='Other')
        self.assert_changes(first.statement, lambda: self.patch(first, category=SHOPPING))
        self.assert_changes(
            same_payee.statement, lambda: self.patch(first, category=SHOPPING, apply_to_payee=True)
        )
        self.assert_changes(
            other.statement, lambda: self.patch(first, category=EDUCATION, apply_to_payee=True), False
        )
        self.assert_changes(first.statement, lambda: self.fail_processing(first.statement_id))
        self.assert_changes(first.statement, lambda: self.retry(first.statement_id))
        self.assert_changes(
            first.statement, lambda: self.process({'ai_evaluation': '', 'transactions': []}, first.statement)
        )
        self.assert_changes(first.statement, lambda: first.statement.save(update_fields=['ai_evaluation']))
        self.assertIn('updated_at', self.client.get('/api/statements/').data['results'][0])
