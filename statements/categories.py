"""Categories chosen by the user, and rules that repeat the choice.

Everything that changes data of a user must run inside a transaction that holds
`lock_user`. Otherwise a statement that finishes at the same moment could
miss a new rule.
"""

from .account_numbers import mask_ibans
from .models import BankStatement, CategoryRule, Transaction

MAX_EXAMPLES = 100
# Its payees are mostly private persons, whose names the AI does not need.
CATEGORY_WITHOUT_EXAMPLES = 'Transfers & P2P'


def normalize_name(name):
    """Compare names without regard to case and spacing."""
    return ' '.join(name.split()).casefold()[:255]


def load_rules(user_id):
    return dict(CategoryRule.objects.filter(user=user_id).values_list('payee_key', 'category'))


def load_examples(user_id):
    """What the user decided so far, to show the AI how they categorize.

    Rules first, then single corrections, both from new to old.
    """
    rules = CategoryRule.objects.filter(user=user_id).order_by('-created_at', '-pk')
    corrected = (
        Transaction.objects.filter(statement__user=user_id, category_edited=True)
        .exclude(payee_payer='')
        .order_by('-date', '-pk')
    )
    decisions = {}
    for payee, category in [
        *rules.values_list('payee', 'category'), *corrected.values_list('payee_payer', 'category'),
    ]:
        decisions.setdefault(normalize_name(payee), (payee, category))
    # Only now, so an older decision cannot bring back a name that is left out.
    return [
        # Payees stored by old versions can contain a full IBAN.
        {'payee': mask_ibans(payee), 'category': category}
        for payee, category in decisions.values()
        if category != CATEGORY_WITHOUT_EXAMPLES
    ][:MAX_EXAMPLES]


def set_category(transaction, category, apply_to_payee=False):
    transaction.category = category
    transaction.category_edited = True
    transaction.category_unsure = False
    transaction.save(update_fields=['category', 'category_edited', 'category_unsure'])
    changed_statements = {transaction.statement_id}
    if apply_to_payee:
        changed_statements |= _apply_to_payee(transaction)
    BankStatement.objects.filter(pk__in=changed_statements).update()


def _apply_to_payee(transaction):
    """Save the rule and return the IDs of the statements it changed."""
    user_id = transaction.statement.user_id
    key = normalize_name(transaction.payee_payer)
    previous = CategoryRule.objects.filter(user=user_id, payee_key=key).first()
    CategoryRule.objects.update_or_create(
        user_id=user_id,
        payee_key=key,
        defaults={'payee': transaction.payee_payer, 'category': transaction.category},
    )

    transaction_ids, statement_ids = [], set()
    others = Transaction.objects.filter(statement__user=user_id).exclude(
        category=transaction.category, category_unsure=False
    )
    for other in others.only('id', 'statement_id', 'payee_payer', 'category', 'category_edited'):
        if normalize_name(other.payee_payer) != key:
            continue
        # A category that was chosen for one transaction and differs from the
        # previous rule is a deliberate exception.
        if other.category_edited and (previous is None or other.category != previous.category):
            continue
        transaction_ids.append(other.pk)
        statement_ids.add(other.statement_id)
    Transaction.objects.filter(pk__in=transaction_ids).update(
        category=transaction.category, category_unsure=False
    )
    return statement_ids


def carry_over_decisions(old_transactions, new_transactions):
    """Keep what the user decided when a statement is read again.

    The new rows have no connection to the old ones, and the AI may word a name
    differently. So every old row first claims the new one with the same date,
    amount and name; decisions without such a row get one of those left over
    with the same date and amount, which are printed numbers.
    """
    candidates = {}
    for new in new_transactions:
        candidates.setdefault((new.date, new.amount), []).append(new)

    unmatched = []
    # Decided rows first, in case there are fewer identical rows than before.
    for old in sorted(old_transactions, key=lambda row: not row.has_user_decision):
        rows = candidates.get((old.date, old.amount), [])
        key = normalize_name(old.payee_payer)
        new = next((row for row in rows if normalize_name(row.payee_payer) == key), None)
        if new is None:
            unmatched.append(old)
            continue
        rows.remove(new)
        old.copy_user_decisions_to(new)

    for old in unmatched:
        rows = candidates.get((old.date, old.amount), [])
        if old.has_user_decision and rows:
            old.copy_user_decisions_to(rows.pop(0))
